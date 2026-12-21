"""Workspace retrieval (`nodes`, `assets`, `templates`, `characters`, `history`, `project`) and Skill loading tools."""

from __future__ import annotations

import contextlib
import heapq
import json
from typing import Any, Literal

from pydantic_ai import RunContext
from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.canvas_ops import _is_template_authorized
from app.agents.character_cards import _RAW_ARK_ASSET_TOKEN_RE, normalize_ark_asset_id
from app.agents.context import (
    _escape_memory_guidance_tags,
    extract_node_pin_colors,
    normalize_pin_color,
    score_search_relevance,
    search_thread_history,
)
from app.agents.deps import AgentDeps
from app.agents.skills import get_skill_card
from app.agents.tools.common import (
    _check_loop_breaker,
    check_mid_turn_probe_write_block,
    emit_step,
)
from app.core.database import release_readonly_tx
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.team import Team
from app.services.library_ops import (
    can_modify_template,
    get_user_team_ids,
    is_asset_owner,
    list_user_asset_folder_names,
    preload_asset_canvases,
    resolve_asset_team_id,
)
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import StorageProvider, is_safe_remote_http_url

_GENERIC_CHARACTER_QUERIES: frozenset[str] = frozenset(
    {
        "角色",
        "角色卡",
        "所有角色",
        "全部角色",
        "所有角色卡",
        "全部角色卡",
        "全部",
        "所有",
        "*",
        "characters",
        "character",
        "all",
    }
)
_GENERIC_ASSET_QUERIES: frozenset[str] = frozenset(
    {
        "素材",
        "素材库",
        "所有素材",
        "全部素材",
        "全部",
        "所有",
        "*",
        "assets",
        "asset",
        "all",
    }
)
_GENERIC_TEMPLATE_QUERIES: frozenset[str] = frozenset(
    {
        "模板",
        "工作流模板",
        "所有模板",
        "全部模板",
        "全部",
        "所有",
        "*",
        "templates",
        "template",
        "all",
    }
)
_GENERIC_SFX_QUERIES: frozenset[str] = frozenset(
    {
        "音效",
        "音效库",
        "内置音效",
        "所有音效",
        "全部音效",
        "全部",
        "所有",
        "*",
        "sfx",
        "all",
    }
)
_UNCATEGORIZED_FOLDER_ALIASES: frozenset[str] = frozenset(
    {"未分类", "uncategorized", "无目录"}
)
_ASSET_MEDIA_TYPE_LABELS: dict[str, str] = {
    "image": "image 图片 图像 照片",
    "video": "video 视频 影片",
    "audio": "audio 音频 声音 配乐 旁白",
    "text": "text 文本 脚本",
}


def _sqlite_json_text_match_clause(column: Any, text: str) -> Any:
    """Match `text` inside SQLite JSON text regardless of `ensure_ascii` escaping."""
    escaped = json.dumps(text, ensure_ascii=True)[1:-1]
    if escaped != text:
        return or_(
            cast(column, String).contains(text),
            cast(column, String).contains(escaped),
        )
    return cast(column, String).contains(text)


def _has_resource_access_fast(
    obj: Canvas | CanvasFolder | None,
    req_uid: str,
    accessible_team_ids: set[str],
) -> bool:
    """O(1) equivalent of `has_canvas_access`/`has_folder_access` using preloaded `accessible_team_ids`."""
    if obj is None or not req_uid:
        return False
    if obj.space_type == "team":
        if obj.team_id:
            return obj.team_id in accessible_team_ids
        return obj.user_id == req_uid
    return obj.user_id == req_uid


def _has_syntactically_matching_media_caption(out: dict[str, Any]) -> bool:
    """Pure in-memory pre-check that `media_caption` is non-empty and matches `url`."""
    if not str(out.get("media_caption") or "").strip():
        return False
    cur_url = str(out.get("url") or "").strip()
    cap_url = str(out.get("media_caption_url") or "").strip()
    if cap_url and cur_url and cap_url != cur_url:
        return False
    return True


async def _is_media_caption_trusted(
    out: dict[str, Any],
    *,
    db: AsyncSession,
    storage: StorageProvider | None,
    requester_user_id: str | None,
    canvas_id: str | None,
    trust_cache: dict[tuple[str, ...], bool] | None = None,
    authorized_canvas_ids: set[str] | None = None,
) -> bool:
    """Validate `media_caption` matches active `url` and its URL passes storage/SSRF authorization.

    Uses optional `trust_cache` keyed by `(prefix, target_id)` and exact URL/key so repeated checks
    within a single workspace search avoid N+1 DB/DNS round-trips.
    """
    if not str(out.get("media_caption") or "").strip():
        return False
    cur_url = str(out.get("url") or "").strip()
    cap_url = str(out.get("media_caption_url") or "").strip()
    if cap_url:
        if cur_url and cap_url != cur_url:
            return False
        check_url = cap_url
    else:
        check_url = cur_url
    if not check_url:
        return True
    if check_url.startswith("data:"):
        return True
    if is_internal_storage_url(check_url, storage=storage):
        obj_key = extract_storage_object_key(check_url, storage=storage)
        if not obj_key:
            return False
        norm_key = normalize_storage_object_key(obj_key)
        if not norm_key:
            return False
        parts = norm_key.split("/")
        prefix = parts[0].lower() if parts else ""
        target_id = parts[1] if len(parts) >= 2 else ""

        if prefix in ("users", "avatars") and len(parts) >= 3 and requester_user_id and target_id == requester_user_id:
            return True
        if prefix == "canvas" and target_id:
            if requester_user_id is None and canvas_id and target_id == canvas_id:
                return True
            if authorized_canvas_ids is not None and target_id in authorized_canvas_ids:
                return True
            if trust_cache is not None and ("prefix", prefix, target_id) in trust_cache:
                if trust_cache[("prefix", prefix, target_id)]:
                    return True

        exact_ck = ("key", norm_key, canvas_id or "")
        if trust_cache is not None and exact_ck in trust_cache:
            return trust_cache[exact_ck]

        ok = await is_storage_object_key_authorized(
            norm_key,
            db=db,
            requester_user_id=requester_user_id,
            canvas_id=canvas_id,
            allow_unauthenticated_same_canvas=(requester_user_id is None),
        )
        if trust_cache is not None:
            trust_cache[exact_ck] = ok
            # Cache positive `canvas/<target_id>` prefix authorization when the canvas itself is accessible
            # (never cache negative prefix, since individual keys may still be shared via Team Library).
            if ok and prefix == "canvas" and target_id and authorized_canvas_ids is not None:
                if requester_user_id:
                    from app.api.deps import has_canvas_access

                    t_cvs = await db.get(Canvas, target_id)
                    if await has_canvas_access(db, t_cvs, requester_user_id):
                        trust_cache[("prefix", prefix, target_id)] = True
        return ok
    if check_url.startswith(("http://", "https://")):
        url_ck = ("http", check_url)
        if trust_cache is not None and url_ck in trust_cache:
            return trust_cache[url_ck]
        ok_http = await is_safe_remote_http_url(check_url)
        if trust_cache is not None:
            trust_cache[url_ck] = ok_http
        return ok_http
    return False


async def _is_project_asset_visible(
    ast: Asset,
    *,
    db: AsyncSession,
    req_uid: str,
    authorized_canvas_ids: set[str],
    accessible_team_ids: set[str],
    canvas_cache: dict[str, Canvas | None] | None = None,
) -> bool:
    """Strict multi-tenant visibility check before surfacing an `asset_id` in `scope='project'`."""
    meta = dict(ast.meta or {})
    if meta.get("deleted_from_library"):
        return False
    owner = str(meta.get("user_id") or "").strip()
    if req_uid and owner == req_uid:
        return True
    if ast.canvas_id and ast.canvas_id in authorized_canvas_ids:
        return True
    if meta.get("space_type") == "team" and bool(meta.get("saved")):
        ast_team_id = str(meta.get("team_id") or "").strip() or None
        if not ast_team_id and ast.canvas_id:
            if canvas_cache is not None and ast.canvas_id in canvas_cache:
                ast_cvs = canvas_cache[ast.canvas_id]
            else:
                ast_cvs = await db.scalar(
                    select(Canvas)
                    .where(Canvas.id == ast.canvas_id)
                    .execution_options(populate_existing=True)
                )
                if canvas_cache is not None:
                    canvas_cache[ast.canvas_id] = ast_cvs
            if ast_cvs is not None and ast_cvs.space_type == "team" and ast_cvs.team_id:
                ast_team_id = ast_cvs.team_id
        if ast_team_id and ast_team_id in accessible_team_ids:
            return True
    return False


async def search_workspace(
    ctx: RunContext[AgentDeps],
    scope: Literal[
        "nodes", "assets", "templates", "characters", "history", "project", "sfx", "styles"
    ],
    query: str = "",
    node_type: str | None = None,
    status: str | None = None,
    in_view: bool = False,
    pin_color: str | None = None,
    folder: str | None = None,
    offset: int = 0,
    category: str | None = None,
) -> str:
    """统一站内检索工具（列举全部时 query 留空）：
    - nodes: 在超大画布中按关键词、类型、状态、钉色(pin_color)或当前视野检索节点/分组，支持 offset 翻页
    - assets: 检索个人与团队素材库（支持 node_type 类型与 folder 目录筛选，
      未分类传 folder="未分类"），返回 asset_id、目录、空间与删除权限
    - templates: 检索可用工作流模板，返回 template_id、空间、节点数、标签与编辑/删除权限
    - characters: 检索当前及跨画布/跨项目角色资产卡，返回 card_id、作用域、别名、外貌与参考图摘要
    - history: 在当前会话的全部原始消息中检索被压缩前的早期细节
    - project: 跨画布检索所属项目（或同空间）其他画布的设定与素材（返回可复用的 asset_id）
    - sfx: 检索内置音效库（支持 query 关键词及 category="transition"|"impact"|"riser"|
      "ui"|"accent"|"ambience" 分类），返回可直接用于 edit_timeline / export_rough_cut 的 sfx://<id>
    - styles: 检索导演/影视/微短剧/番剧漫剧/商业广告/美术流派与海报宣传片等展示体裁知识库
      （支持复合词同时命中媒介+流派、用 '|' 一次查多风格比稿及 category 筛选；可与 load_skill 同轮并行调用）
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    safe_off = max(0, int(offset or 0))
    norm_pin = normalize_pin_color(pin_color)
    norm_folder = (folder or "").strip() or None
    norm_category = (category or "").strip().lower() or None
    reminder = _check_loop_breaker(
        deps,
        "search_workspace",
        {
            "scope": scope,
            "query": query,
            "node_type": node_type,
            "status": status,
            "in_view": in_view,
            "pin_color": norm_pin or None,
            "folder": norm_folder,
            "offset": safe_off,
            **({"category": norm_category} if norm_category else {}),
        },
        is_mutating=False,
    )
    if deps.loop_breaker_triggered and reminder:
        return reminder

    def _with_reminder(body: str) -> str:
        return f"{body}\n\n{reminder}" if reminder else body

    @contextlib.asynccontextmanager
    async def _locked_readonly_workspace_scope():
        async with deps.op_lock:
            try:
                yield
            finally:
                await release_readonly_tx(deps.db)

    async with _locked_readonly_workspace_scope():
        db = deps.db
        q = (query or "").strip().lower()

        if scope == "styles":
            from app.agents.knowledge.catalog import (
                format_style_search_response,
                search_style_cards,
            )
            from app.services.style_library import load_accessible_user_style_cards

            canvas_for_styles = (
                await db.get(Canvas, deps.canvas_id)
                if (db is not None and deps.canvas_id)
                else None
            )
            only_tid_styles = (
                canvas_for_styles.team_id
                if (
                    canvas_for_styles is not None
                    and canvas_for_styles.space_type == "team"
                    and canvas_for_styles.team_id
                )
                else None
            )
            custom_cards = await load_accessible_user_style_cards(
                db,
                deps.requester_user_id,
                only_team_id=only_tid_styles,
            )
            eff_style_cat = norm_category or (norm_folder.lower() if norm_folder else None)
            inferred_kind: Literal["style", "format"] | None = None
            if node_type and node_type.strip().lower() in ("style", "format"):
                inferred_kind = node_type.strip().lower()  # type: ignore[assignment]

            style_res = search_style_cards(
                query=query,
                category=eff_style_cat,
                kind=inferred_kind,
                extra_cards=custom_cards,
            )
            hit_cnt = (
                style_res.total_matches
                if style_res.is_listing_mode
                else len(style_res.full_cards) + len(style_res.summary_cards)
            )
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"查阅风格与媒介知识库「{query or eff_style_cat or '全部'}」命中 {hit_cnt} 项",
                tool_call_id=tc_id,
            )
            eff_settings = getattr(deps.models, "settings", None) if deps.models else None
            body_styles = format_style_search_response(
                style_res,
                query=query,
                category=eff_style_cat,
                offset=safe_off,
                settings=eff_settings,
            )
            return _with_reminder(body_styles)

        if scope == "sfx":
            from app.services.sfx_catalog import SFX_CATEGORIES, SFX_CATEGORY_LABELS, search_sfx

            eff_sfx_cat = norm_category
            if not eff_sfx_cat and norm_folder and norm_folder.lower() in SFX_CATEGORIES:
                eff_sfx_cat = norm_folder.lower()
            elif not eff_sfx_cat and node_type and node_type.strip().lower() in SFX_CATEGORIES:
                eff_sfx_cat = node_type.strip().lower()

            q_sfx = "" if q in _GENERIC_SFX_QUERIES else q
            if not eff_sfx_cat and q_sfx in SFX_CATEGORIES:
                eff_sfx_cat = q_sfx
                q_sfx = ""

            sfx_hits = search_sfx(query=q_sfx, category=eff_sfx_cat, limit=100)
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"检索内置音效库「{query or eff_sfx_cat or '全部'}」命中 {len(sfx_hits)} 项",
                tool_call_id=tc_id,
            )
            if not sfx_hits:
                cat_hint = "/".join(SFX_CATEGORIES)
                return _with_reminder(
                    f"内置音效库未找到与「{query or eff_sfx_cat}」匹配的音效（可用分类：{cat_hint}；"
                    "雨声、脚步、火焰、快门等写实拟音可通过 Seed Audio 1.5 新建音频节点生成）。"
                )
            page_sfx = sfx_hits[safe_off : safe_off + 30]
            if not page_sfx:
                return _with_reminder(
                    f"内置音效库共命中 {len(sfx_hits)} 项（offset={safe_off} 已超出末尾）。"
                )
            sfx_lines = []
            for entry in page_sfx:
                cat_lbl = SFX_CATEGORY_LABELS.get(entry.category, entry.category)
                tags_s = ",".join(entry.tags[:6])
                tags_bit = f" | tags=[{tags_s}]" if tags_s else ""
                sfx_lines.append(
                    f"- {entry.uri} 「{entry.title}」({entry.category}/{cat_lbl}, {entry.duration_sec:.2f}s{tags_bit})"
                )
            end_sfx = safe_off + len(page_sfx)
            return _with_reminder(
                f"内置音效库共命中 {len(sfx_hits)} 项（当前展示 {safe_off}..{end_sfx}，"
                "在 edit_timeline 的 add_sfx / add_transition_sfx 或 "
                "export_rough_cut 的 sfx_items 中传 sfx_id 即可零费用使用）：\n"
                + "\n".join(sfx_lines)
            )

        if scope == "project":
            canvas = await db.scalar(
                select(Canvas)
                .where(Canvas.id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
            if canvas is None:
                return _with_reminder("未找到当前画布。")

            req_uid = str(deps.requester_user_id or "").strip()
            accessible_tids_proj = await get_user_team_ids(db, req_uid) if req_uid else set()
            candidate_canvases: list[Canvas] = []
            seen_cand_ids: set[str] = {deps.canvas_id}

            if canvas.folder_id:
                folder_cands = list(
                    (
                        await db.scalars(
                            select(Canvas)
                            .where(
                                Canvas.folder_id == canvas.folder_id,
                                Canvas.id != deps.canvas_id,
                            )
                            .order_by(Canvas.updated_at.desc())
                            .limit(30)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                for fc in folder_cands:
                    if fc.id not in seen_cand_ids:
                        seen_cand_ids.add(fc.id)
                        candidate_canvases.append(fc)

                if len(candidate_canvases) < 30:
                    if canvas.space_type == "team" and canvas.team_id:
                        fallback_stmt = (
                            select(Canvas)
                            .where(
                                Canvas.team_id == canvas.team_id,
                                Canvas.id != deps.canvas_id,
                            )
                            .order_by(Canvas.updated_at.desc())
                            .limit(30)
                            .execution_options(populate_existing=True)
                        )
                    elif req_uid:
                        fallback_stmt = (
                            select(Canvas)
                            .where(
                                Canvas.user_id == req_uid,
                                Canvas.space_type == "personal",
                                Canvas.id != deps.canvas_id,
                            )
                            .order_by(Canvas.updated_at.desc())
                            .limit(30)
                            .execution_options(populate_existing=True)
                        )
                    else:
                        fallback_stmt = None
                    if fallback_stmt is not None:
                        for sc in (await db.scalars(fallback_stmt)).all():
                            if sc.id not in seen_cand_ids:
                                seen_cand_ids.add(sc.id)
                                candidate_canvases.append(sc)
                                if len(candidate_canvases) >= 30:
                                    break
            elif canvas.space_type == "team" and canvas.team_id:
                candidate_canvases = list(
                    (
                        await db.scalars(
                            select(Canvas)
                            .where(
                                Canvas.team_id == canvas.team_id,
                                Canvas.id != deps.canvas_id,
                            )
                            .order_by(Canvas.updated_at.desc())
                            .limit(30)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
            elif req_uid:
                candidate_canvases = list(
                    (
                        await db.scalars(
                            select(Canvas)
                            .where(
                                Canvas.user_id == req_uid,
                                Canvas.space_type == "personal",
                                Canvas.id != deps.canvas_id,
                            )
                            .order_by(Canvas.updated_at.desc())
                            .limit(30)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )

            authorized_siblings: list[Canvas] = [
                cand_canvas
                for cand_canvas in candidate_canvases
                if _has_resource_access_fast(cand_canvas, req_uid, accessible_tids_proj)
            ]

            if not authorized_siblings:
                await emit_step(
                    deps,
                    tool="search_workspace",
                    summary=f"跨画布项目检索「{query or node_type or '全部'}」命中 0 项",
                    tool_call_id=tc_id,
                )
                return _with_reminder("当前项目或空间下未找到其他可访问的画布。")

            sibling_by_id = {c.id: c for c in authorized_siblings}
            sibling_order = {c.id: idx for idx, c in enumerate(authorized_siblings)}
            sibling_ids = list(sibling_by_id.keys())
            authorized_canvas_ids_proj: set[str] = set(sibling_ids)
            if canvas is not None and _has_resource_access_fast(
                canvas, req_uid, accessible_tids_proj
            ):
                authorized_canvas_ids_proj.add(deps.canvas_id)
            trust_cache_proj: dict[tuple[str, ...], bool] = {}

            sib_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id.in_(sibling_ids))
                        .order_by(CanvasNode.updated_at.desc(), CanvasNode.created_at.desc())
                        .limit(500)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )

            # Pure in-memory pre-ranking (0 DB/DNS trust checks across 500 nodes);
            # verify `_is_media_caption_trusted` ONLY on ranked Top-K candidates and cache once!
            pre_ranked_proj: list[tuple[int, int, int, int, CanvasNode]] = []
            for nd in sib_nodes:
                if is_group_node(nd) and node_type != "group":
                    continue
                if (
                    node_type
                    and nd.node_type != node_type
                    and not (node_type == "group" and is_group_node(nd))
                ):
                    continue
                if status and nd.status != status:
                    continue
                cfg = dict(nd.config or {})
                if norm_pin and norm_pin not in extract_node_pin_colors(cfg):
                    continue
                sib_cvs = sibling_by_id.get(nd.canvas_id)
                if sib_cvs is None:
                    continue
                out = dict(nd.output or {})
                base_score = 1
                with_cap_score = 1
                if q:
                    base_blob = " ".join(
                        [
                            sib_cvs.title or "",
                            nd.title or "",
                            nd.summary or "",
                            str(out.get("text") or "")[:500],
                            str(cfg.get("prompt") or "")[:300],
                        ]
                    )
                    base_score = score_search_relevance(q, base_blob, title_text=nd.title or "")
                    with_cap_score = base_score
                    if _has_syntactically_matching_media_caption(out):
                        cap_blob = f"{base_blob} {str(out.get('media_caption') or '')[:400]}"
                        with_cap_score = score_search_relevance(
                            q, cap_blob, title_text=nd.title or ""
                        )
                    if max(base_score, with_cap_score) <= 0:
                        continue
                same_fld_rank = (
                    0
                    if (canvas.folder_id and sib_cvs.folder_id == canvas.folder_id)
                    else 1
                )
                pre_ranked_proj.append(
                    (
                        same_fld_rank,
                        -max(base_score, with_cap_score),
                        sibling_order.get(nd.canvas_id, 999),
                        base_score,
                        nd,
                    )
                )

            pre_ranked_proj.sort(key=lambda item: (item[0], item[1], item[2]))

            # Verify caption trust ONLY for Top-K candidates that could still enter the requested page,
            # maintaining a bounded min-heap over exact goodness tuples `(-same_fld_rank, eff_score, -sib_ord)`
            # (strict inverse of final sort key `(same_fld_rank, -eff_score, sib_ord)`).
            target_verified_needed = safe_off + 20
            trusted_cap_by_nid: dict[str, str] = {}
            verified_scored_proj: list[tuple[int, int, int, CanvasNode]] = []
            top_k_heap: list[tuple[int, int, int]] = []
            exact_tail_count = 0
            has_unverified_tail = False
            for idx_p, (same_fld_rank, neg_best, sib_ord, base_score, nd) in enumerate(
                pre_ranked_proj
            ):
                best_score = -neg_best
                cand_upper = (-same_fld_rank, best_score, -sib_ord)
                if len(top_k_heap) >= target_verified_needed and top_k_heap[0] >= cand_upper:
                    for _, _, _, rem_base_score, _ in pre_ranked_proj[idx_p:]:
                        if rem_base_score > 0:
                            exact_tail_count += 1
                        else:
                            has_unverified_tail = True
                    break
                if q and best_score > base_score:
                    out = dict(nd.output or {})
                    cap_ok = await _is_media_caption_trusted(
                        out,
                        db=db,
                        storage=deps.storage,
                        requester_user_id=deps.requester_user_id,
                        canvas_id=nd.canvas_id,
                        trust_cache=trust_cache_proj,
                        authorized_canvas_ids=authorized_canvas_ids_proj,
                    )
                    trusted_cap_by_nid[nd.id] = (
                        str(out.get("media_caption") or "").strip() if cap_ok else ""
                    )
                    eff_score = best_score if cap_ok else base_score
                    if eff_score <= 0:
                        continue
                else:
                    eff_score = base_score
                verified_scored_proj.append((same_fld_rank, -eff_score, sib_ord, nd))
                goodness = (-same_fld_rank, eff_score, -sib_ord)
                if len(top_k_heap) < target_verified_needed:
                    heapq.heappush(top_k_heap, goodness)
                elif goodness > top_k_heap[0]:
                    heapq.heapreplace(top_k_heap, goodness)

            verified_scored_proj.sort(key=lambda item: (item[0], item[1], item[2]))
            proj_hits = [item[3] for item in verified_scored_proj]
            total_proj_hits = len(proj_hits) + exact_tail_count
            total_proj_hits_display = (
                f"{total_proj_hits}+" if has_unverified_tail else str(total_proj_hits)
            )

            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"跨画布项目检索「{query or node_type or '全部'}」命中 {total_proj_hits_display} 项",
                tool_call_id=tc_id,
            )
            if not proj_hits:
                return _with_reminder("跨画布项目检索未找到匹配的节点或素材。")

            top_hits = proj_hits[safe_off : safe_off + 20]
            if not top_hits:
                return _with_reminder(
                    f"跨画布项目检索共命中 {total_proj_hits_display} 项（offset={safe_off} 已超出末尾）。"
                )

            sibling_assets = list(
                (
                    await db.scalars(
                        select(Asset)
                        .where(Asset.canvas_id.in_(sibling_ids))
                        .order_by(Asset.created_at.desc())
                        .limit(200)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            explicit_aids_needed: list[str] = []
            for h in top_hits:
                if h.node_type in ("image", "video", "audio"):
                    eaid = str((h.output or {}).get("asset_id") or "").strip()
                    if eaid and eaid not in explicit_aids_needed:
                        explicit_aids_needed.append(eaid)
            loaded_asset_ids = {a.id for a in sibling_assets}
            missing_explicit_aids = [aid for aid in explicit_aids_needed if aid not in loaded_asset_ids]
            extra_explicit_assets: list[Asset] = []
            if missing_explicit_aids:
                extra_explicit_assets = list(
                    (
                        await db.scalars(
                            select(Asset)
                            .where(Asset.id.in_(missing_explicit_aids))
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
            all_proj_assets = [*sibling_assets, *extra_explicit_assets]
            asset_canvas_cache: dict[str, Canvas | None] = {deps.canvas_id: canvas, **sibling_by_id}
            await preload_asset_canvases(db, all_proj_assets, asset_canvas_cache)

            asset_by_id: dict[str, Asset] = {}
            asset_by_obj_key: dict[str, Asset] = {}
            asset_by_url: dict[str, Asset] = {}
            for ast in all_proj_assets:
                if not await _is_project_asset_visible(
                    ast,
                    db=db,
                    req_uid=req_uid,
                    authorized_canvas_ids=authorized_canvas_ids_proj,
                    accessible_team_ids=accessible_tids_proj,
                    canvas_cache=asset_canvas_cache,
                ):
                    continue
                asset_by_id[ast.id] = ast
                if ast.object_key and ast.object_key not in asset_by_obj_key:
                    asset_by_obj_key[ast.object_key] = ast
                if ast.public_url and ast.public_url not in asset_by_url:
                    asset_by_url[ast.public_url] = ast

            lines: list[str] = []
            for h in top_hits:
                sib_cvs = sibling_by_id[h.canvas_id]
                same_fld = bool(canvas.folder_id and sib_cvs.folder_id == canvas.folder_id)
                scope_badge = "同项目画布" if same_fld else "同空间画布"
                safe_cvs_title = _escape_memory_guidance_tags((sib_cvs.title or "未命名画布")[:60])
                safe_nd_title = _escape_memory_guidance_tags((h.title or h.node_type)[:80])
                out = dict(h.output or {})
                cfg = dict(h.config or {})
                if h.id in trusted_cap_by_nid:
                    trusted_cap = trusted_cap_by_nid[h.id]
                elif _has_syntactically_matching_media_caption(out):
                    trusted_cap = (
                        str(out.get("media_caption") or "").strip()
                        if await _is_media_caption_trusted(
                            out,
                            db=db,
                            storage=deps.storage,
                            requester_user_id=deps.requester_user_id,
                            canvas_id=h.canvas_id,
                            trust_cache=trust_cache_proj,
                            authorized_canvas_ids=authorized_canvas_ids_proj,
                        )
                        else ""
                    )
                    trusted_cap_by_nid[h.id] = trusted_cap
                else:
                    trusted_cap = ""
                raw_excerpt = (
                    trusted_cap
                    or str(out.get("text") or "").strip()
                    or (h.summary or "").strip()
                    or str(cfg.get("prompt") or "").strip()
                )
                safe_excerpt = _escape_memory_guidance_tags(
                    raw_excerpt.replace("\n", " ")[:160]
                )

                asset_note = ""
                if h.node_type in ("image", "video", "audio"):
                    resolved_ast: Asset | None = None
                    explicit_aid = str(out.get("asset_id") or "").strip()
                    if explicit_aid and explicit_aid in asset_by_id:
                        resolved_ast = asset_by_id[explicit_aid]
                    if resolved_ast is None:
                        okey = str(out.get("object_key") or "").strip()
                        purl = str(out.get("url") or "").strip()
                        if okey and okey in asset_by_obj_key:
                            resolved_ast = asset_by_obj_key[okey]
                        elif purl and purl in asset_by_url:
                            resolved_ast = asset_by_url[purl]
                    if resolved_ast is not None:
                        asset_note = (
                            f" | asset_id={resolved_ast.id}"
                            "（可用 create_node(asset_id=...) 直接复用到当前画布）"
                        )

                lines.append(
                    f"- [{scope_badge}「{safe_cvs_title}」] ({h.node_type}, {h.status}) "
                    f"「{safe_nd_title}」: {safe_excerpt}{asset_note}"
                )

            end_proj = safe_off + len(top_hits)
            body = (
                f"跨画布项目检索共命中 {total_proj_hits_display} 项（当前展示 {safe_off}..{end_proj}）：\n"
                "<external_content type='project_workspace' untrusted='true'>\n"
                + "\n".join(lines)
                + "\n</external_content>"
            )
            return _with_reminder(body)

        if scope == "nodes":
            all_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == deps.canvas_id)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for nd in all_nodes:
                deps.aliases.register_node(nd)
            trust_cache_nodes: dict[tuple[str, ...], bool] = {}
            auth_cids_nodes: set[str] = set()
            pre_ranked_nodes: list[tuple[int, int, int, CanvasNode]] = []
            vp = deps.viewport_rect
            for idx_n, nd in enumerate(all_nodes):
                if node_type:
                    if node_type == "group":
                        if not is_group_node(nd):
                            continue
                    else:
                        if is_group_node(nd) or nd.node_type != node_type:
                            continue
                if status and nd.status != status:
                    continue
                cfg = dict(nd.config or {})
                nd_pins = extract_node_pin_colors(cfg)
                if norm_pin and norm_pin not in nd_pins:
                    continue
                if in_view and vp:
                    vx1, vy1 = float(vp.get("x", -1e9)), float(vp.get("y", -1e9))
                    vx2, vy2 = vx1 + float(vp.get("w", 1400)), vy1 + float(vp.get("h", 900))
                    nx1, ny1 = float(nd.position_x), float(nd.position_y)
                    nx2, ny2 = nx1 + float(nd.width or 280), ny1 + float(nd.height or 260)
                    if not (nx2 >= vx1 and nx1 <= vx2 and ny2 >= vy1 and ny1 <= vy2):
                        continue
                base_score = 1
                with_cap_score = 1
                if q:
                    out = dict(nd.output or {})
                    tl_blob = "成片工程 时间轴 剪辑" if isinstance(cfg.get("timeline_spec"), dict) else ""
                    base_blob = " ".join(
                        [
                            nd.title or "",
                            nd.summary or "",
                            tl_blob,
                            str(out.get("text") or "")[:300],
                            str(cfg.get("prompt") or "")[:300],
                        ]
                    )
                    base_score = score_search_relevance(q, base_blob, title_text=nd.title or "")
                    with_cap_score = base_score
                    if _has_syntactically_matching_media_caption(out):
                        cap_blob = f"{base_blob} {str(out.get('media_caption') or '')[:300]}"
                        with_cap_score = score_search_relevance(
                            q, cap_blob, title_text=nd.title or ""
                        )
                    if max(base_score, with_cap_score) <= 0:
                        continue
                pre_ranked_nodes.append((max(base_score, with_cap_score), base_score, idx_n, nd))
            if q:
                pre_ranked_nodes.sort(key=lambda item: (-item[0], item[2]))

            # Verify media_caption trust ONLY on ranked Top-K candidates that could still enter the page,
            # maintaining a bounded min-heap over exact goodness tuples `(eff_score, -idx_n)`
            # (strict inverse of final sort key `(-eff_score, idx_n)`).
            target_nodes_needed = safe_off + 25
            verified_nodes: list[tuple[int, int, CanvasNode]] = []
            top_k_nodes_heap: list[tuple[int, int]] = []
            exact_nodes_tail = 0
            has_unverified_nodes_tail = False
            for idx_c, (best_score, base_score, idx_n, nd) in enumerate(pre_ranked_nodes):
                cand_upper = (best_score, -idx_n)
                if len(top_k_nodes_heap) >= target_nodes_needed and top_k_nodes_heap[0] >= cand_upper:
                    for _, rem_base_score, _, _ in pre_ranked_nodes[idx_c:]:
                        if rem_base_score > 0:
                            exact_nodes_tail += 1
                        else:
                            has_unverified_nodes_tail = True
                    break
                if q and best_score > base_score:
                    out = dict(nd.output or {})
                    cap_ok = await _is_media_caption_trusted(
                        out,
                        db=db,
                        storage=deps.storage,
                        requester_user_id=deps.requester_user_id,
                        canvas_id=deps.canvas_id,
                        trust_cache=trust_cache_nodes,
                        authorized_canvas_ids=auth_cids_nodes,
                    )
                    eff_score = best_score if cap_ok else base_score
                    if eff_score <= 0:
                        continue
                else:
                    eff_score = base_score
                verified_nodes.append((eff_score, idx_n, nd))
                goodness = (eff_score, -idx_n)
                if len(top_k_nodes_heap) < target_nodes_needed:
                    heapq.heappush(top_k_nodes_heap, goodness)
                elif goodness > top_k_nodes_heap[0]:
                    heapq.heapreplace(top_k_nodes_heap, goodness)
            if q:
                verified_nodes.sort(key=lambda item: (-item[0], item[1]))
            hits = [item[2] for item in verified_nodes]
            total_node_hits = len(hits) + exact_nodes_tail
            total_node_hits_display = (
                f"{total_node_hits}+" if has_unverified_nodes_tail else str(total_node_hits)
            )
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"在画布检索「{query or norm_pin or node_type or '全部'}」命中 {total_node_hits_display} 项",
                node_ids=[h.id for h in hits[safe_off : safe_off + 5]],
                tool_call_id=tc_id,
            )
            if not hits:
                return _with_reminder("画布中未找到匹配节点。")
            page_nodes = hits[safe_off : safe_off + 25]
            if not page_nodes:
                return _with_reminder(
                    f"画布检索共命中 {total_node_hits_display} 项（offset={safe_off} 已超出末尾）。"
                )
            lines = []
            for h in page_nodes:
                h_cfg = dict(h.config or {})
                h_pins = extract_node_pin_colors(h_cfg)
                h_card_c = str(h_cfg.get("card_color") or "").strip()
                color_bits: list[str] = []
                if h_pins:
                    color_bits.append(f"pin_colors=[{','.join(h_pins)}]")
                if h_card_c and h_card_c.lower() not in ("default", "none"):
                    color_bits.append(f"card_color={h_card_c}")
                if isinstance(h_cfg.get("timeline_spec"), dict):
                    from app.services.timeline_spec import timeline_brief_marker

                    color_bits.append(timeline_brief_marker(h_cfg["timeline_spec"]))
                color_suffix = f", {', '.join(color_bits)}" if color_bits else ""
                lines.append(
                    f"- {deps.aliases.alias_of(h.id)} "
                    f"({'group' if is_group_node(h) else h.node_type}, {h.status}, "
                    f"坐标:({int(h.position_x)},{int(h.position_y)}){color_suffix})「{h.title}」: "
                    f"{(h.summary or '')[:100]}"
                )
            end_nodes = safe_off + len(page_nodes)
            return _with_reminder(
                f"画布检索共命中 {total_node_hits_display} 项（当前展示 {safe_off}..{end_nodes}）：\n"
                + "\n".join(lines)
            )

        if scope == "characters":
            q_chr = "" if q in _GENERIC_CHARACTER_QUERIES else q
            cur_canvas = await db.scalar(
                select(Canvas)
                .where(Canvas.id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
            cur_folder: CanvasFolder | None = None
            if cur_canvas is not None and cur_canvas.folder_id:
                cur_folder = await db.scalar(
                    select(CanvasFolder)
                    .where(CanvasFolder.id == cur_canvas.folder_id)
                    .execution_options(populate_existing=True)
                )

            req_uid = str(deps.requester_user_id or "").strip()
            is_pg_chr = (
                db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            )

            def _has_character_cards_sql(settings_col: Any) -> Any:
                if is_pg_chr:
                    arr_col = settings_col.op("->")("character_cards")
                    return case(
                        (
                            func.jsonb_typeof(arr_col) == "array",
                            func.jsonb_array_length(arr_col) > 0,
                        ),
                        else_=False,
                    )
                settings_txt = cast(settings_col, String)
                return and_(
                    settings_txt.contains('"character_cards"'),
                    ~settings_txt.contains('"character_cards": []'),
                    ~settings_txt.contains('"character_cards":[]'),
                    ~settings_txt.contains('"character_cards": null'),
                    ~settings_txt.contains('"character_cards":null'),
                )

            folders_ordered: list[CanvasFolder] = []
            seen_fids: set[str] = set()
            if cur_folder is not None:
                folders_ordered.append(cur_folder)
                seen_fids.add(cur_folder.id)

            canvases_ordered: list[Canvas] = []
            seen_cids: set[str] = set()
            if cur_canvas is not None:
                canvases_ordered.append(cur_canvas)
                seen_cids.add(cur_canvas.id)

            # Fail closed to current canvas + its folder only when requester_user_id is absent.
            if req_uid:
                accessible_tids_chr = await get_user_team_ids(db, req_uid)
                granted_folder_ids = set(
                    (
                        await db.scalars(
                            select(EditPermissionGrant.resource_id)
                            .where(
                                EditPermissionGrant.grantee_user_id == req_uid,
                                EditPermissionGrant.resource_type == "folder",
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                granted_canvas_ids = set(
                    (
                        await db.scalars(
                            select(EditPermissionGrant.resource_id)
                            .where(
                                EditPermissionGrant.grantee_user_id == req_uid,
                                EditPermissionGrant.resource_type == "canvas",
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                fld_scope_clauses: list[Any] = [
                    and_(
                        CanvasFolder.space_type == "personal",
                        CanvasFolder.user_id == req_uid,
                    )
                ]
                cvs_scope_clauses: list[Any] = [
                    and_(
                        Canvas.space_type == "personal",
                        Canvas.user_id == req_uid,
                    )
                ]
                if accessible_tids_chr:
                    tid_list = list(accessible_tids_chr)
                    fld_scope_clauses.append(
                        and_(
                            CanvasFolder.space_type == "team",
                            CanvasFolder.team_id.in_(tid_list),
                        )
                    )
                    cvs_scope_clauses.append(
                        and_(
                            Canvas.space_type == "team",
                            Canvas.team_id.in_(tid_list),
                        )
                    )
                if granted_folder_ids:
                    gf_list = list(granted_folder_ids)
                    fld_scope_clauses.append(CanvasFolder.id.in_(gf_list))
                    cvs_scope_clauses.append(Canvas.folder_id.in_(gf_list))
                if granted_canvas_ids:
                    cvs_scope_clauses.append(Canvas.id.in_(list(granted_canvas_ids)))

                cand_folders = list(
                    (
                        await db.scalars(
                            select(CanvasFolder)
                            .where(
                                or_(*fld_scope_clauses),
                                _has_character_cards_sql(CanvasFolder.settings),
                            )
                            .order_by(CanvasFolder.updated_at.desc())
                            .limit(80)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                for fld in cand_folders:
                    if fld.id not in seen_fids and (
                        _has_resource_access_fast(fld, req_uid, accessible_tids_chr)
                        or (
                            fld.id in granted_folder_ids
                            and (
                                fld.space_type != "team"
                                or not fld.team_id
                                or fld.team_id in accessible_tids_chr
                            )
                        )
                    ):
                        seen_fids.add(fld.id)
                        folders_ordered.append(fld)

                cand_canvases = list(
                    (
                        await db.scalars(
                            select(Canvas)
                            .where(
                                or_(*cvs_scope_clauses),
                                _has_character_cards_sql(Canvas.settings),
                            )
                            .order_by(Canvas.updated_at.desc())
                            .limit(80)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                for cvs in cand_canvases:
                    if cvs.id not in seen_cids and (
                        _has_resource_access_fast(cvs, req_uid, accessible_tids_chr)
                        or (
                            (
                                cvs.id in granted_canvas_ids
                                or bool(cvs.folder_id and cvs.folder_id in granted_folder_ids)
                            )
                            and (
                                cvs.space_type != "team"
                                or not cvs.team_id
                                or cvs.team_id in accessible_tids_chr
                            )
                        )
                    ):
                        seen_cids.add(cvs.id)
                        canvases_ordered.append(cvs)

            # Collect cards with current project/canvas prioritized first
            raw_sources: list[tuple[str, bool, str, str, list[Any]]] = []
            if cur_folder is not None:
                raw_sources.append(
                    (
                        "project",
                        True,
                        cur_folder.id,
                        cur_folder.name or "当前项目",
                        list((cur_folder.settings or {}).get("character_cards") or []),
                    )
                )
            if cur_canvas is not None:
                raw_sources.append(
                    (
                        "canvas",
                        True,
                        cur_canvas.id,
                        cur_canvas.title or "当前画布",
                        list((cur_canvas.settings or {}).get("character_cards") or []),
                    )
                )
            for fld in folders_ordered:
                if cur_folder is not None and fld.id == cur_folder.id:
                    continue
                raw_sources.append(
                    (
                        "project",
                        False,
                        fld.id,
                        fld.name or "未命名项目",
                        list((fld.settings or {}).get("character_cards") or []),
                    )
                )
            for cvs in canvases_ordered:
                if cur_canvas is not None and cvs.id == cur_canvas.id:
                    continue
                raw_sources.append(
                    (
                        "canvas",
                        False,
                        cvs.id,
                        cvs.title or "未命名画布",
                        list((cvs.settings or {}).get("character_cards") or []),
                    )
                )

            scored_cards: list[tuple[int, int, int, dict[str, Any]]] = []
            seq_idx = 0
            for scope_val, is_current, owner_id, owner_title, cards_list in raw_sources:
                for raw_c in cards_list:
                    if not isinstance(raw_c, dict):
                        continue
                    c_name = str(raw_c.get("name") or "").strip().lstrip("@").strip()
                    if not c_name:
                        continue
                    c_aliases = [
                        str(al).strip().lstrip("@").strip()
                        for al in list(raw_c.get("aliases") or [])
                        if str(al or "").strip()
                    ]
                    c_role = str(raw_c.get("role_tag") or "").strip()
                    c_desc = str(raw_c.get("description") or "").strip()
                    c_neg = str(raw_c.get("negative_prompt") or "").strip()
                    c_voice = str(raw_c.get("voice_id") or "").strip()
                    rel_score = 1
                    if q_chr:
                        blob = " ".join(
                            [
                                c_name,
                                " ".join(c_aliases),
                                c_role,
                                c_desc,
                                c_neg,
                                c_voice,
                                owner_title,
                            ]
                        )
                        rel_score = score_search_relevance(
                            q_chr, blob, title_text=" ".join([c_name, *c_aliases])
                        )
                        if rel_score <= 0:
                            continue
                    scored_cards.append(
                        (
                            rel_score,
                            0 if is_current else 1,
                            seq_idx,
                            {
                                "card": raw_c,
                                "scope": scope_val,
                                "is_current": is_current,
                                "owner_id": owner_id,
                                "owner_title": owner_title,
                                "name": c_name,
                                "aliases": c_aliases,
                                "role_tag": c_role,
                                "description": c_desc,
                                "negative_prompt": c_neg,
                                "voice_id": c_voice,
                            },
                        )
                    )
                    seq_idx += 1

            if q_chr:
                scored_cards.sort(key=lambda item: (-item[0], item[1], item[2]))
            else:
                scored_cards.sort(key=lambda item: (item[1], item[2]))
            matched_cards = [item[3] for item in scored_cards]

            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"检索角色资产卡「{query or '全部'}」命中 {len(matched_cards)} 项",
                tool_call_id=tc_id,
            )
            if not matched_cards:
                return _with_reminder("未找到匹配的角色资产卡。")
            page_cards = matched_cards[safe_off : safe_off + 15]
            if not page_cards:
                return _with_reminder(
                    f"角色资产卡检索共命中 {len(matched_cards)} 项（offset={safe_off} 已超出末尾）。"
                )

            id_to_alias = getattr(deps.aliases, "id_to_alias", {}) or {}
            lines = []
            for rec in page_cards:
                raw_c = rec["card"]
                cid = str(raw_c.get("id") or "").strip()
                scope_val = rec["scope"]
                is_cur = rec["is_current"]
                owner_id = rec["owner_id"]
                loc_badge = (
                    ("当前项目" if is_cur else "其他项目")
                    if scope_val == "project"
                    else ("当前画布" if is_cur else "其他画布")
                )
                from_ref = (
                    f"from_folder_id={owner_id}"
                    if scope_val == "project"
                    else f"from_canvas_id={owner_id}"
                )

                def _scrub(text: str) -> str:
                    masked = _RAW_ARK_ASSET_TOKEN_RE.sub("[已绑方舟AssetID]", text)
                    return _escape_memory_guidance_tags(masked)

                safe_cid = _scrub(" ".join(cid.split()))
                safe_owner = _scrub(rec["owner_title"][:60])
                safe_name = _scrub(rec["name"])
                safe_aliases = [_scrub(a) for a in rec["aliases"][:6]]
                safe_role = _scrub(rec["role_tag"])
                safe_desc = _scrub(" ".join(rec["description"].split())[:200])
                safe_neg = _scrub(" ".join(rec["negative_prompt"].split())[:120])
                safe_voice = _scrub(rec["voice_id"])
                ark_id = normalize_ark_asset_id(raw_c.get("ark_asset_id"))
                ref_cnt = len(
                    [
                        u
                        for u in list(raw_c.get("reference_image_urls") or [])
                        if str(u or "").strip()
                    ]
                )
                src_nids = [
                    str(s).strip()
                    for s in list(raw_c.get("source_node_ids") or [])
                    if str(s or "").strip()
                ]
                local_als: list[str] = []
                cross_cnt = 0
                for sid in src_nids:
                    al = id_to_alias.get(sid)
                    if al:
                        al_s = str(al)
                        if al_s not in local_als:
                            local_als.append(al_s)
                    else:
                        cross_cnt += 1
                node_parts: list[str] = []
                if local_als:
                    shown_als = ",".join(local_als[:4])
                    if len(local_als) > 4:
                        shown_als += f"+{len(local_als) - 4}"
                    node_parts.append(shown_als)
                if cross_cnt > 0:
                    node_parts.append(f"跨画布节点×{cross_cnt}")

                bits: list[str] = [
                    f"card_id={safe_cid or '(none)'}",
                    f"scope={scope_val}",
                    from_ref,
                ]
                if safe_aliases:
                    bits.append(f"别名:{'/'.join(safe_aliases)}")
                if safe_role:
                    bits.append(f"定位:{safe_role}")
                bits.append(f"参考图:{ref_cnt}张")
                if node_parts:
                    bits.append(f"源节点:{'/'.join(node_parts)}")
                if ark_id:
                    bits.append("[已绑方舟AssetID]")
                if safe_voice and safe_voice.lower() != "auto":
                    bits.append(f"音色:{safe_voice}")

                tail_bits: list[str] = []
                if safe_desc:
                    tail_bits.append(f"外貌:{safe_desc}")
                if safe_neg:
                    tail_bits.append(f"负向:{safe_neg}")
                tail_sfx = f" | {' ; '.join(tail_bits)}" if tail_bits else ""
                lines.append(
                    f"- [{loc_badge}「{safe_owner}」] @{safe_name} ({', '.join(bits)}){tail_sfx}"
                )

            end_cards = safe_off + len(page_cards)
            cards_body = _escape_memory_guidance_tags("\n".join(lines))
            body = (
                f"角色资产卡检索共命中 {len(matched_cards)} 项（当前展示 {safe_off}..{end_cards}，"
                "[当前项目]/[当前画布]卡可直接用 upsert_character_card(card_id=...) "
                "编辑/重命名或 delete_character_card(card_id=...) 删除；"
                "[其他项目]/[其他画布]卡须先用 upsert_character_card("
                "copy_from_card_id=..., from_canvas_id/from_folder_id=...) 导入当前画布/项目后再本地编辑）：\n"
                '<external_content type="character_cards" untrusted="true">\n'
                + cards_body
                + "\n</external_content>"
            )
            return _with_reminder(body)

        if scope == "assets":
            q_ast = "" if q in _GENERIC_ASSET_QUERIES else q
            filter_uncategorized = bool(
                norm_folder and norm_folder.lower() in _UNCATEGORIZED_FOLDER_ALIASES
            )
            canvas = await db.scalar(
                select(Canvas)
                .where(Canvas.id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
            req_uid = str(deps.requester_user_id or "").strip()
            accessible_tids = await get_user_team_ids(db, req_uid)
            is_pg = (
                db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            )

            accessible_teams: list[Team] = []
            if accessible_tids:
                accessible_teams = list(
                    (
                        await db.scalars(
                            select(Team)
                            .where(Team.id.in_(list(accessible_tids)))
                            .order_by(Team.is_default.desc(), Team.created_at.asc())
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )

            folder_hdr_parts: list[str] = []
            if req_uid:
                personal_folders = await list_user_asset_folder_names(
                    db, req_uid, space_type="personal"
                )
                folder_hdr_parts.append(
                    "个人目录:["
                    + ", ".join(_escape_memory_guidance_tags(f) for f in personal_folders)
                    + "]"
                    if personal_folders
                    else "个人目录:(无)"
                )
                if accessible_tids:
                    team_folders = await list_user_asset_folder_names(
                        db, req_uid, space_type="team"
                    )
                    folder_hdr_parts.append(
                        "团队目录:["
                        + ", ".join(_escape_memory_guidance_tags(f) for f in team_folders)
                        + "]"
                        if team_folders
                        else "团队目录:(无)"
                    )
            team_hdr_line = ""
            if accessible_teams:
                teams_str = ", ".join(
                    f"{_escape_memory_guidance_tags(t.name or '团队')}({t.id})"
                    for t in accessible_teams
                )
                team_hdr_line = f"可用团队: {teams_str}\n"
            folder_header = (
                (f"已有素材目录（{' | '.join(folder_hdr_parts)}）\n" if folder_hdr_parts else "")
                + team_hdr_line
            )

            owned_canvas_ids: set[str] = set()
            team_canvas_ids: set[str] = set()
            if req_uid:
                owned_scope_clauses: list[Any] = [
                    Canvas.space_type != "team",
                    Canvas.team_id.is_(None),
                ]
                if accessible_tids:
                    owned_scope_clauses.append(Canvas.team_id.in_(list(accessible_tids)))
                owned_canvas_ids = set(
                    (
                        await db.scalars(
                            select(Canvas.id)
                            .where(
                                Canvas.user_id == req_uid,
                                or_(*owned_scope_clauses),
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                if accessible_tids:
                    team_canvas_ids = set(
                        (
                            await db.scalars(
                                select(Canvas.id)
                                .where(
                                    Canvas.space_type == "team",
                                    Canvas.team_id.in_(list(accessible_tids)),
                                )
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    )

            where_clauses: list[Any] = [Asset.canvas_id == deps.canvas_id]
            if owned_canvas_ids:
                where_clauses.append(Asset.canvas_id.in_(list(owned_canvas_ids)))
            if team_canvas_ids:
                where_clauses.append(Asset.canvas_id.in_(list(team_canvas_ids)))
            if is_pg:
                if req_uid:
                    where_clauses.append(Asset.meta.op("->>")("user_id") == req_uid)
                if accessible_tids:
                    where_clauses.append(
                        and_(
                            Asset.meta.op("->>")("space_type") == "team",
                            Asset.meta.op("->>")("team_id").in_(list(accessible_tids)),
                            Asset.meta.op("->>")("saved") == "true",
                        )
                    )
            else:
                if req_uid:
                    where_clauses.append(cast(Asset.meta, String).contains(req_uid))
                if accessible_tids:
                    tid_clauses = [
                        cast(Asset.meta, String).contains(str(tid))
                        for tid in list(accessible_tids)[:40]
                    ]
                    if tid_clauses:
                        where_clauses.append(
                            and_(
                                cast(Asset.meta, String).contains("team"),
                                or_(*tid_clauses),
                            )
                        )

            stmt = select(Asset).where(or_(*where_clauses))
            if is_pg:
                stmt = stmt.where(
                    or_(
                        Asset.meta.op("->>")("deleted_from_library").is_(None),
                        Asset.meta.op("->>")("deleted_from_library") != "true",
                    ),
                    or_(
                        Asset.meta.op("->>")("saved") == "true",
                        Asset.meta.op("->>")("deleted_from_history").is_(None),
                        Asset.meta.op("->>")("deleted_from_history") != "true",
                    ),
                )
            if filter_uncategorized:
                if is_pg:
                    stmt = stmt.where(
                        or_(
                            Asset.meta.op("->>")("folder").is_(None),
                            Asset.meta.op("->>")("folder") == "",
                        )
                    )
                else:
                    meta_txt = cast(Asset.meta, String)
                    stmt = stmt.where(
                        or_(
                            ~meta_txt.contains('"folder"'),
                            meta_txt.contains('"folder": null'),
                            meta_txt.contains('"folder":null'),
                            meta_txt.contains('"folder": ""'),
                            meta_txt.contains('"folder":""'),
                        )
                    )
            elif norm_folder:
                if is_pg:
                    stmt = stmt.where(Asset.meta.op("->>")("folder") == norm_folder)
                else:
                    stmt = stmt.where(_sqlite_json_text_match_clause(Asset.meta, norm_folder))
            if node_type:
                stmt = stmt.where(Asset.media_type == node_type)
            saved_rank_sql = (
                case((Asset.meta.op("->>")("saved") == "true", 0), else_=1)
                if is_pg
                else case(
                    (
                        or_(
                            cast(Asset.meta, String).contains('"saved": true'),
                            cast(Asset.meta, String).contains('"saved":true'),
                        ),
                        0,
                    ),
                    else_=1,
                )
            )
            stmt = (
                stmt.order_by(saved_rank_sql, Asset.created_at.desc())
                .limit(300)
                .execution_options(populate_existing=True)
            )

            all_assets = list((await db.scalars(stmt)).all())
            canvas_cache: dict[str, Canvas | None] = {}
            if canvas is not None:
                canvas_cache[canvas.id] = canvas
            await preload_asset_canvases(db, all_assets, canvas_cache)
            scored_assets: list[tuple[int, int, int, Asset, bool, bool, str | None]] = []
            for idx_a, a in enumerate(all_assets):
                meta = dict(a.meta or {})
                if meta.get("deleted_from_library"):
                    continue
                is_saved = bool(meta.get("saved"))
                if not is_saved and meta.get("deleted_from_history"):
                    continue
                item_folder = str(meta.get("folder") or "").strip()
                if filter_uncategorized:
                    if item_folder:
                        continue
                elif norm_folder and item_folder != norm_folder:
                    continue
                can_del = (
                    await is_asset_owner(
                        db,
                        a,
                        meta,
                        req_uid,
                        canvas_cache=canvas_cache,
                        accessible_team_ids=accessible_tids,
                    )
                    if req_uid
                    else False
                )
                resolved_tid = await resolve_asset_team_id(
                    db, a, meta, canvas_cache=canvas_cache
                )
                visible = bool(
                    can_del
                    or (
                        a.canvas_id
                        and a.canvas_id == deps.canvas_id
                        and (
                            canvas is None
                            or canvas.space_type != "team"
                            or meta.get("space_type") != "personal"
                            or can_del
                        )
                    )
                    or (
                        meta.get("space_type") == "team"
                        and is_saved
                        and bool(resolved_tid)
                        and resolved_tid in accessible_tids
                    )
                )
                if not visible:
                    continue
                rel_score = 1
                if q_ast:
                    a_title = str(meta.get("title") or meta.get("filename") or "")
                    media_lbl = _ASSET_MEDIA_TYPE_LABELS.get(
                        str(a.media_type or "").lower(), str(a.media_type or "")
                    )
                    raw_a_tags = meta.get("tags")
                    tags_txt = (
                        " ".join(str(t) for t in raw_a_tags)
                        if isinstance(raw_a_tags, (list, tuple))
                        else str(raw_a_tags or "")
                    )
                    blob = (
                        f"{meta.get('title', '')} {meta.get('filename', '')} "
                        f"{item_folder} {tags_txt} "
                        f"{meta.get('prompt', '')} {meta.get('description', '')} {media_lbl}"
                    )
                    rel_score = score_search_relevance(q_ast, blob, title_text=a_title)
                    if rel_score <= 0:
                        continue
                scored_assets.append(
                    (rel_score, 0 if is_saved else 1, idx_a, a, can_del, is_saved, resolved_tid)
                )
            if q_ast:
                scored_assets.sort(key=lambda item: (-item[0], item[1], item[2]))
            else:
                scored_assets.sort(key=lambda item: (item[1], item[2]))
            matched_assets = [(item[3], item[4], item[5], item[6]) for item in scored_assets]
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"检索素材库「{query or norm_folder or '全部'}」命中 {len(matched_assets)} 项",
                tool_call_id=tc_id,
            )
            if not matched_assets:
                empty_msg = (
                    f"目录「{_escape_memory_guidance_tags(norm_folder)}」下未找到匹配素材。"
                    if norm_folder
                    else "素材库中未找到匹配素材。"
                )
                return _with_reminder(f"{folder_header}{empty_msg}")
            page_assets = matched_assets[safe_off : safe_off + 15]
            if not page_assets:
                return _with_reminder(
                    f"{folder_header}素材库检索共命中 {len(matched_assets)} 项（offset={safe_off} 已超出末尾）。"
                )
            lines = []
            for a, can_del, is_saved, resolved_tid in page_assets:
                a_meta = dict(a.meta or {})
                a_space = str(a_meta.get("space_type") or "personal")
                a_folder = str(a_meta.get("folder") or "").strip()
                a_folder_lbl = _escape_memory_guidance_tags(a_folder) if a_folder else "未分类"
                a_title = _escape_memory_guidance_tags(
                    str(a_meta.get("title") or a_meta.get("filename") or a.id)
                )
                src_badge = "[素材库]" if is_saved else "[生成历史]"
                team_bit = f", team_id={resolved_tid}" if (a_space == "team" and resolved_tid) else ""
                lines.append(
                    f"- {src_badge} asset_id={a.id} (media_type={a.media_type}, "
                    f"space_type={a_space}{team_bit}, "
                    f"folder={a_folder_lbl}, can_delete={'true' if can_del else 'false'}) "
                    f"「{a_title}」"
                )
            end_assets = safe_off + len(page_assets)
            return _with_reminder(
                f"{folder_header}素材库检索共命中 {len(matched_assets)} 项"
                f"（当前展示 {safe_off}..{end_assets}，可用 create_node(asset_id=...) 放到画布，"
                "或 update_asset / delete_assets 管理）：\n"
                + "\n".join(lines)
            )

        if scope == "templates":
            q_tpl = "" if q in _GENERIC_TEMPLATE_QUERIES else q
            canvas = await db.scalar(
                select(Canvas)
                .where(Canvas.id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
            req_uid = str(deps.requester_user_id or "").strip()
            accessible_tids = await get_user_team_ids(db, req_uid)
            is_pg_tpl = (
                db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            )
            tpl_clauses: list[Any] = [WorkflowTemplate.space_type == "public"]
            if req_uid:
                tpl_clauses.append(WorkflowTemplate.user_id == req_uid)
            if accessible_tids:
                tid_strs = [str(tid) for tid in accessible_tids if tid]
                tpl_team_col = getattr(WorkflowTemplate, "team_id", None)
                if tpl_team_col is not None:
                    tpl_clauses.append(tpl_team_col.in_(tid_strs))
                elif is_pg_tpl:
                    tpl_clauses.append(
                        and_(
                            WorkflowTemplate.space_type == "team",
                            or_(
                                WorkflowTemplate.graph_data.op("->>")("team_id").is_(None),
                                WorkflowTemplate.graph_data.op("->>")("team_id").in_(tid_strs),
                            ),
                        )
                    )
                else:
                    gd_txt = cast(WorkflowTemplate.graph_data, String)
                    sq_team_sub = [
                        ~gd_txt.contains('"team_id"'),
                        gd_txt.contains('"team_id": null'),
                        gd_txt.contains('"team_id":null'),
                        *[gd_txt.contains(t_s) for t_s in tid_strs],
                    ]
                    tpl_clauses.append(
                        and_(WorkflowTemplate.space_type == "team", or_(*sq_team_sub))
                    )
            all_tpls = list(
                (
                    await db.scalars(
                        select(WorkflowTemplate)
                        .where(or_(*tpl_clauses))
                        .order_by(WorkflowTemplate.created_at.desc())
                        .limit(100)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            scored_tpls: list[tuple[int, int, WorkflowTemplate]] = []
            for idx_t, t in enumerate(all_tpls):
                if canvas is not None and not _is_template_authorized(
                    t,
                    canvas=canvas,
                    requester_user_id=deps.requester_user_id,
                    accessible_team_ids=accessible_tids,
                ):
                    continue
                rel_score = 1
                if q_tpl:
                    gdata = (
                        dict(t.graph_data or {})
                        if isinstance(getattr(t, "graph_data", None), dict)
                        else {}
                    )
                    raw_t_tags = gdata.get("tags")
                    tpl_tags_str = (
                        " ".join(str(tg).strip() for tg in raw_t_tags if str(tg or "").strip())
                        if isinstance(raw_t_tags, (list, tuple))
                        else ""
                    )
                    tpl_prompts = " ".join(
                        f"{nd_i.get('title', '')} {nd_i.get('prompt', '')} "
                        + (
                            str((nd_i.get("config") or {}).get("prompt", ""))
                            if isinstance(nd_i.get("config"), dict)
                            else ""
                        )
                        for nd_i in list(gdata.get("nodes") or [])
                        if isinstance(nd_i, dict)
                    )
                    blob = f"{t.name or ''} {t.description or ''} {tpl_tags_str} {tpl_prompts}"
                    rel_score = score_search_relevance(q_tpl, blob, title_text=t.name or "")
                    if rel_score <= 0:
                        continue
                scored_tpls.append((rel_score, idx_t, t))
            if q_tpl:
                scored_tpls.sort(key=lambda item: (-item[0], item[1]))
            matched_tpls = [item[2] for item in scored_tpls]
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"检索工作流模板「{query or '全部'}」命中 {len(matched_tpls)} 项",
                tool_call_id=tc_id,
            )
            if not matched_tpls:
                return _with_reminder("未找到匹配的工作流模板。")
            page_tpls = matched_tpls[safe_off : safe_off + 15]
            if not page_tpls:
                return _with_reminder(
                    f"工作流模板检索共命中 {len(matched_tpls)} 项（offset={safe_off} 已超出末尾）。"
                )
            lines = []
            for t in page_tpls:
                gdata = (
                    dict(t.graph_data or {})
                    if isinstance(getattr(t, "graph_data", None), dict)
                    else {}
                )
                node_cnt = len(list(gdata.get("nodes") or []))
                can_del = can_modify_template(
                    t, req_uid, accessible_team_ids=accessible_tids
                )
                safe_name = _escape_memory_guidance_tags(t.name or "")
                safe_desc = _escape_memory_guidance_tags((t.description or "")[:120])
                raw_t_tags = gdata.get("tags")
                tpl_tags = (
                    [
                        _escape_memory_guidance_tags(str(tg).strip())
                        for tg in raw_t_tags
                        if str(tg or "").strip()
                    ]
                    if isinstance(raw_t_tags, (list, tuple))
                    else []
                )
                tags_bit = f", tags=[{','.join(tpl_tags)}]" if tpl_tags else ""
                lines.append(
                    f"- template_id={t.id} (space_type={t.space_type}, node_count={node_cnt}{tags_bit}, "
                    f"can_delete={'true' if can_del else 'false'}) 「{safe_name}」: {safe_desc}"
                )
            end_tpls = safe_off + len(page_tpls)
            return _with_reminder(
                f"工作流模板检索共命中 {len(matched_tpls)} 项（当前展示 {safe_off}..{end_tpls}，"
                "可用 apply_template 套用，或 update_template / "
                "save_template(overwrite_template_id=...) / delete_templates 管理）：\n"
                + "\n".join(lines)
            )

        hist_hits = await search_thread_history(
            db, deps.thread_id, query, limit=safe_off + 9
        )
        has_more_hist = len(hist_hits) > safe_off + 8
        page_hist = hist_hits[safe_off : safe_off + 8]
        shown_count = len(page_hist)
        hist_cnt_lbl = f"{len(hist_hits) - (1 if has_more_hist else 0)}{'+' if has_more_hist else ''}"
        await emit_step(
            deps,
            tool="search_workspace",
            summary=f"检索历史记忆「{query}」命中 {hist_cnt_lbl} 条",
            tool_call_id=tc_id,
        )
        if not hist_hits:
            return _with_reminder(f"历史对话中未找到与「{query}」相关的记录。")
        if not page_hist:
            return _with_reminder(
                f"历史原始对话共命中 {len(hist_hits)} 条（offset={safe_off} 已超出末尾）。"
            )
        lines = [f"- [{h['time']} {h['role']}]: {h['content']}" for h in page_hist]
        end_hist = safe_off + shown_count
        if has_more_hist:
            header = (
                f"历史原始对话已展示 {safe_off}..{end_hist}"
                f"（还有更多匹配记录，可传 offset={end_hist} 继续翻页）：\n"
            )
        else:
            header = (
                f"历史原始对话共命中 {len(hist_hits)} 条"
                f"（当前展示 {safe_off}..{end_hist}，已全部展示）：\n"
            )
        return _with_reminder(header + "\n".join(lines))


async def load_skill(
    ctx: RunContext[AgentDeps],
    name: Literal["image_edit", "video_motion", "audio_voice", "storyboard", "layout"],
) -> str:
    """按需加载专业参数规范卡：image_edit | video_motion | audio_voice | storyboard | layout。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
    reminder = _check_loop_breaker(deps, "load_skill", {"name": name}, is_mutating=False)
    if deps.loop_breaker_triggered and reminder:
        return reminder
    skill_name = str(name or "").strip()

    @contextlib.asynccontextmanager
    async def _maybe_op_lock():
        lock = getattr(deps, "op_lock", None)
        if lock is not None:
            async with lock:
                yield
        else:
            yield

    async with _maybe_op_lock():
        loaded_set = getattr(deps, "loaded_skills", None)
        if isinstance(loaded_set, set) and skill_name in loaded_set:
            receipt = f"技能规范「{skill_name}」本轮已在上下文中生效，无需重复加载。"
            await emit_step(
                deps,
                tool="load_skill",
                summary=f"复用已加载规范「{skill_name}」",
                tool_call_id=tc_id,
            )
            return f"{receipt}\n\n{reminder}" if reminder else receipt
        card = get_skill_card(name)
        if isinstance(loaded_set, set) and skill_name and not card.startswith("未知技能卡"):
            loaded_set.add(skill_name)
        await emit_step(
            deps,
            tool="load_skill",
            summary=f"加载技能规范「{name}」",
            tool_call_id=tc_id,
        )
    return f"{card}\n\n{reminder}" if reminder else card
