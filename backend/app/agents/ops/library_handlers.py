"""Modular Agent canvas_ops handlers for Asset Library, Character Cards, and Workflow Templates."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    MAX_CARD_REF_IMAGES,
    MAX_CHARACTER_CARDS,
    resolve_character_card_live_urls,
    sanitize_character_cards,
)
from app.agents.deps import AgentDeps
from app.agents.ops.serializers import _as_str_list, _is_asset_authorized
from app.api.deps import has_canvas_access, has_folder_access, resolve_folder_access
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.services.library_ops import (
    can_modify_template,
    delete_user_asset_folder,
    ensure_user_asset_folder,
    get_user_team_ids,
    is_asset_owner,
    resolve_team_id_for_asset_write,
)
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import _is_public_http_url

__all__ = [
    "dedupe_deferred_sse_events",
    "handle_delete_assets",
    "handle_delete_character_card",
    "handle_delete_templates",
    "handle_manage_asset_folder",
    "handle_save_to_assets",
    "handle_update_asset",
    "handle_update_template",
    "handle_upsert_character_card",
]

_DEDUPABLE_SSE_TYPES = frozenset(
    {
        "library.assets.updated",
        "library.templates.updated",
        "canvas.character_cards.updated",
    }
)
_FORBIDDEN_ACTIVE_EXTENSIONS = (".svg", ".svgz", ".html", ".htm", ".xhtml")
_FORBIDDEN_ACTIVE_MIMES = frozenset(
    {"image/svg+xml", "text/html", "application/xhtml+xml"}
)


def dedupe_deferred_sse_events(
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> list[tuple[str, CanvasEvent]]:
    """Consolidate library & character-card SSE events to at most 1 per `(canvas_id, type, scope)`.

    Keeps the LAST event for each dedupe key so `canvas.character_cards.updated` always carries
    the final post-batch card list while preserving all other events in original order.
    """
    seen_keys: set[tuple[str, str, str | None]] = set()
    reversed_out: list[tuple[str, CanvasEvent]] = []
    for sse_cid, sse_ev in reversed(deferred_sse_events):
        if sse_ev.type in _DEDUPABLE_SSE_TYPES:
            scope_val: str | None = None
            if sse_ev.type == "canvas.character_cards.updated":
                ev_data = sse_ev.data if isinstance(sse_ev.data, dict) else {}
                scope_val = str(ev_data.get("scope") or "").strip().lower() or "canvas"
            key = (str(sse_cid), str(sse_ev.type), scope_val)
            if key in seen_keys:
                continue
            seen_keys.add(key)
        reversed_out.append((sse_cid, sse_ev))
    reversed_out.reverse()
    return reversed_out


def _is_forbidden_active_media_url(raw_url: str | None) -> bool:
    """Return True if `raw_url` points to an active document (SVG / HTML / XHTML / javascript:)."""
    clean = str(raw_url or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low.startswith(("javascript:", "data:image/svg", "data:text/html", "data:application/xhtml")):
        return True
    path_only = low.split("#", 1)[0].split("?", 1)[0]
    return path_only.endswith(_FORBIDDEN_ACTIVE_EXTENSIONS)


def _is_forbidden_active_mime(raw_mime: str | None) -> bool:
    clean = str(raw_mime or "").split(";", 1)[0].strip().lower()
    return bool(clean and clean in _FORBIDDEN_ACTIVE_MIMES)


def _parse_attachment_index(
    raw_val: Any,
    attachments: Sequence[dict[str, Any]],
) -> tuple[int | None, str | None]:
    """Strictly parse an integer `attachment_index`, rejecting bools, floats, negatives, and OOB."""
    if isinstance(raw_val, bool):
        return None, "attachment_index 必须是有效整数"
    if isinstance(raw_val, int):
        idx_val = raw_val
    elif isinstance(raw_val, str):
        s = raw_val.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            return None, "attachment_index 必须是有效整数"
        idx_val = int(s)
    else:
        return None, "attachment_index 必须是有效整数"
    if idx_val < 0 or idx_val >= len(attachments):
        return None, f"附件索引 {idx_val} 越界（当前共 {len(attachments)} 个附件）"
    if not isinstance(attachments[idx_val], dict):
        return None, f"附件 #{idx_val} 数据格式无效"
    return idx_val, None


def _enqueue_library_event(
    deferred_sse_events: list[tuple[str, CanvasEvent]],
    *,
    event_type: Literal["library.assets.updated", "library.templates.updated"],
    deps: AgentDeps,
    data: dict[str, Any] | None = None,
) -> None:
    deferred_sse_events.append(
        (
            deps.canvas_id,
            CanvasEvent(
                type=event_type,
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=dict(data or {}),
            ),
        )
    )


async def _authorize_media_url(
    raw_url: str,
    *,
    deps: AgentDeps,
    db: AsyncSession,
    allow_unauthenticated_same_canvas: bool,
    canvas_id_override: str | None = None,
) -> tuple[bool, str | None]:
    """Validate and authorize a media URL (internal storage or public HTTP(S)); reject SVG/HTML."""
    clean = str(raw_url or "").strip()
    if not clean or _is_forbidden_active_media_url(clean):
        return False, None
    if is_internal_storage_url(clean, deps.storage):
        key = extract_storage_object_key(clean, storage=deps.storage)
        if not key or _is_forbidden_active_media_url(key):
            return False, None
        ok = await is_storage_object_key_authorized(
            key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=canvas_id_override or deps.canvas_id,
            allow_unauthenticated_same_canvas=allow_unauthenticated_same_canvas,
        )
        return (True, key) if ok else (False, None)
    if _is_public_http_url(clean):
        return True, None
    return False, None


async def _validate_attachment_media(
    att: dict[str, Any],
    *,
    deps: AgentDeps,
    db: AsyncSession,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fail-closed validation of an attachment dict's url / object_key / thumbnail_url."""
    att_url = str(att.get("url") or att.get("public_url") or "").strip()
    raw_obj_key = str(att.get("object_key") or "").strip()
    att_thumb = str(att.get("thumbnail_url") or "").strip()
    att_mime = str(att.get("mime_type") or "").strip()

    if (
        _is_forbidden_active_media_url(att_url)
        or _is_forbidden_active_media_url(raw_obj_key)
        or _is_forbidden_active_mime(att_mime)
    ):
        return None, "拒绝: 不允许绑定 SVG/HTML 等可执行文档作为素材"

    norm_obj_key: str | None = None
    if raw_obj_key:
        norm_obj_key = normalize_storage_object_key(raw_obj_key)
        if not norm_obj_key or _is_forbidden_active_media_url(norm_obj_key):
            return None, "拒绝: 无权绑定附件的本地存储对象"
        key_ok = await is_storage_object_key_authorized(
            norm_obj_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=False,
        )
        if not key_ok:
            return None, "拒绝: 无权绑定附件的本地存储对象"

    url_key: str | None = None
    if att_url:
        if is_internal_storage_url(att_url, deps.storage):
            url_key = extract_storage_object_key(att_url, storage=deps.storage)
            if not url_key or _is_forbidden_active_media_url(url_key):
                return None, "拒绝: 无权绑定附件的本地存储对象"
            url_ok = await is_storage_object_key_authorized(
                url_key,
                db=db,
                requester_user_id=deps.requester_user_id,
                canvas_id=deps.canvas_id,
                allow_unauthenticated_same_canvas=False,
            )
            if not url_ok:
                return None, "拒绝: 无权绑定附件的本地存储对象"
        elif not _is_public_http_url(att_url):
            return None, "拒绝: 附件媒体链接不合法或未授权"

    if not att_url and not norm_obj_key:
        return None, "失败: 附件缺少有效的媒体地址"

    if norm_obj_key and url_key and norm_obj_key.lower() != url_key.lower():
        return None, "拒绝: 附件存储键与媒体链接不一致"

    eff_obj_key = norm_obj_key or url_key
    eff_pub_url = att_url or (deps.storage.get_public_url(eff_obj_key) if eff_obj_key else "")

    safe_thumb = ""
    if att_thumb and not _is_forbidden_active_media_url(att_thumb):
        thumb_ok, _ = await _authorize_media_url(
            att_thumb,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=False,
        )
        if thumb_ok:
            safe_thumb = att_thumb

    return (
        {
            "url": eff_pub_url,
            "object_key": eff_obj_key,
            "thumbnail_url": safe_thumb or eff_pub_url,
            "mime_type": att_mime,
        },
        None,
    )


def _infer_attachment_media_type(att: dict[str, Any], mime_type: str) -> str:
    raw_mt = str(att.get("media_type") or "").strip().lower()
    if raw_mt in ("image", "video", "audio", "text", "file"):
        return raw_mt
    m_low = (mime_type or "").lower()
    if m_low.startswith("video/"):
        return "video"
    if m_low.startswith("audio/"):
        return "audio"
    if m_low.startswith("text/"):
        return "text"
    return "image"


async def handle_save_to_assets(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    resolve_node: Callable[[str | None], CanvasNode | None],
    format_missing_hint: Callable[[Any], str],
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Save a canvas node OR chat attachment to Asset Library (promoting uploaded Assets in-place)."""
    raw_title = str(raw_op.get("title") or "").strip()[:200]
    has_folder = "folder" in raw_op and raw_op.get("folder") is not None
    raw_folder = str(raw_op.get("folder") or "").strip() if has_folder else ""
    raw_space = str(raw_op.get("space_type") or "").strip().lower()
    if raw_space and raw_space not in ("personal", "team"):
        results_lines.append(
            f"#{idx + 1} save_to_assets 失败: 不支持的 space_type '{raw_space}'（仅支持 personal 或 team）"
        )
        return
    req_team_id = str(raw_op.get("team_id") or "").strip() or None

    has_att_idx = "attachment_index" in raw_op and raw_op.get("attachment_index") is not None
    has_target = bool(str(raw_op.get("target") or "").strip())

    # ---------------- Mode 1: Chat Attachment (promote-in-place when existing owned Asset matches) ----------------
    if has_att_idx and not has_target:
        att_idx, idx_err = _parse_attachment_index(raw_op.get("attachment_index"), deps.attachments)
        if idx_err is not None or att_idx is None:
            results_lines.append(f"#{idx + 1} save_to_assets 失败: {idx_err}")
            return

        att = deps.attachments[att_idx]
        validated, val_err = await _validate_attachment_media(att, deps=deps, db=db)
        if val_err is not None or validated is None:
            results_lines.append(f"#{idx + 1} save_to_assets {val_err}")
            return

        eff_pub_url = str(validated["url"])
        eff_obj_key = validated["object_key"]
        safe_thumb_url = str(validated["thumbnail_url"] or eff_pub_url)
        att_mime = str(validated["mime_type"] or "application/octet-stream")

        # Promote-in-place check: avoid duplicating Assets already created by POST /api/v1/assets/upload
        existing_ast: Asset | None = None
        if deps.requester_user_id:
            att_id = str(att.get("id") or att.get("asset_id") or "").strip()
            candidates: list[Asset] = []
            if att_id:
                cand_by_id = await db.get(Asset, att_id)
                if cand_by_id is not None:
                    candidates.append(cand_by_id)
            if not candidates and eff_obj_key:
                candidates = list(
                    (
                        await db.scalars(
                            select(Asset)
                            .where(Asset.object_key == eff_obj_key, Asset.canvas_id.is_(None))
                            .order_by(Asset.created_at.desc())
                            .limit(5)
                        )
                    ).all()
                )
            for cand in candidates:
                c_meta = dict(cand.meta or {})
                if not await is_asset_owner(db, cand, c_meta, deps.requester_user_id):
                    continue
                key_matches = bool(
                    eff_obj_key
                    and str(cand.object_key or "").strip().lower() == eff_obj_key.lower()
                )
                url_matches = bool(
                    not eff_obj_key
                    and eff_pub_url
                    and str(cand.public_url or "").strip() == eff_pub_url
                )
                if key_matches or url_matches:
                    existing_ast = cand
                    break

        if existing_ast is not None and deps.requester_user_id:
            before_meta = copy.deepcopy(dict(existing_ast.meta or {}))
            before_canvas_id = existing_ast.canvas_id
            meta = copy.deepcopy(before_meta)

            eff_space_type = (
                raw_space
                if raw_space in ("personal", "team")
                else str(meta.get("space_type") or "personal")
            )
            eff_team_id: str | None = None
            if eff_space_type == "team":
                try:
                    eff_team_id = await resolve_team_id_for_asset_write(
                        db,
                        deps.requester_user_id,
                        req_team_id or (str(meta.get("team_id") or "").strip() or None),
                        fallback_canvas=canvas,
                        raise_http=False,
                    )
                except ValueError as exc:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                    return

            created_folder = False
            if raw_folder:
                try:
                    _, created_folder = await ensure_user_asset_folder(
                        db,
                        deps.requester_user_id,
                        raw_folder,
                        space_type=eff_space_type,
                        commit=False,
                    )
                except ValueError as exc:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                    return

            if raw_title:
                meta["title"] = raw_title
            if has_folder:
                meta["folder"] = raw_folder or None
            meta["space_type"] = eff_space_type
            if eff_space_type == "team" and eff_team_id:
                meta["team_id"] = eff_team_id
            else:
                meta.pop("team_id", None)
            meta["saved"] = True
            meta.pop("deleted_from_library", None)

            if existing_ast.canvas_id:
                ast_cvs = await db.get(Canvas, existing_ast.canvas_id)
                if eff_space_type == "personal":
                    if ast_cvs is not None and ast_cvs.space_type == "team":
                        existing_ast.canvas_id = None
                elif ast_cvs is not None and (
                    ast_cvs.space_type != "team" or ast_cvs.team_id != eff_team_id
                ):
                    existing_ast.canvas_id = None

            existing_ast.meta = meta
            flag_modified(existing_ast, "meta")
            existing_ast.updated_at = datetime.now(UTC)
            await db.flush()

            new_changeset_entries.append(
                {
                    "kind": "update_asset",
                    "asset_id": existing_ast.id,
                    "before_meta": before_meta,
                    "before_canvas_id": before_canvas_id,
                    "created_folder": created_folder,
                    "folder_name": raw_folder if created_folder else None,
                    "folder_space_type": eff_space_type if created_folder else None,
                    "after_updated_at": (
                        existing_ast.updated_at.isoformat() if existing_ast.updated_at else ""
                    ),
                }
            )
            _enqueue_library_event(
                deferred_sse_events,
                event_type="library.assets.updated",
                deps=deps,
                data={"action": "update", "asset_id": existing_ast.id},
            )
            title_lbl = str(meta.get("title") or existing_ast.id)
            folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
            space_sfx = "，团队空间" if eff_space_type == "team" else ""
            results_lines.append(
                f"#{idx + 1} 已更新并归类素材「{title_lbl}」({existing_ast.id}{folder_sfx}{space_sfx})"
            )
            summary_tags.append("归类素材")
            return

        # No existing owned Asset row -> create a new Asset from attachment
        eff_space_type = raw_space if raw_space in ("personal", "team") else "personal"
        eff_team_id = None
        if eff_space_type == "team":
            if deps.requester_user_id:
                try:
                    eff_team_id = await resolve_team_id_for_asset_write(
                        db,
                        deps.requester_user_id,
                        req_team_id,
                        fallback_canvas=canvas,
                        raise_http=False,
                    )
                except ValueError as exc:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                    return
            elif canvas.space_type == "team" and canvas.team_id:
                eff_team_id = canvas.team_id
            else:
                results_lines.append(
                    f"#{idx + 1} save_to_assets 失败: 团队空间素材必须指定有效的所属团队"
                )
                return

        created_folder = False
        if raw_folder and deps.requester_user_id:
            try:
                _, created_folder = await ensure_user_asset_folder(
                    db,
                    deps.requester_user_id,
                    raw_folder,
                    space_type=eff_space_type,
                    commit=False,
                )
            except ValueError as exc:
                results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                return

        title_val = (
            raw_title
            or str(att.get("title") or att.get("name") or att.get("filename") or "上传素材").strip()[
                :200
            ]
        )
        media_type_val = _infer_attachment_media_type(att, att_mime)
        meta_new: dict[str, Any] = {
            "title": title_val,
            "user_id": deps.requester_user_id,
            "space_type": eff_space_type,
            "folder": raw_folder or None,
            "saved": True,
        }
        if eff_space_type == "team" and eff_team_id:
            meta_new["team_id"] = eff_team_id

        asset = Asset(
            id=generate_id("ast"),
            canvas_id=None,
            media_type=media_type_val,
            storage_provider=str(att.get("storage_provider") or getattr(deps.storage, "name", "local")),
            object_key=eff_obj_key or eff_pub_url,
            public_url=eff_pub_url,
            thumbnail_url=safe_thumb_url or None,
            mime_type=att_mime,
            file_size=int(att.get("file_size") or att.get("size_bytes") or 0),
            meta=meta_new,
        )
        db.add(asset)
        await db.flush()
        new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": asset.id,
                "linked_node_id": None,
                "created_storage_object": False,
                "created_folder": created_folder,
                "folder_name": raw_folder if created_folder else None,
                "folder_space_type": eff_space_type if created_folder else None,
            }
        )
        _enqueue_library_event(
            deferred_sse_events,
            event_type="library.assets.updated",
            deps=deps,
            data={"action": "create", "asset_id": asset.id},
        )
        folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
        space_sfx = "，团队空间" if eff_space_type == "team" else ""
        results_lines.append(
            f"#{idx + 1} 已将附件「{title_val}」存入素材库 ({asset.id}{folder_sfx}{space_sfx})"
        )
        summary_tags.append("存入素材库")
        return

    # ---------------- Mode 2: Canvas Node Target ----------------
    target = resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target):
        hint = format_missing_hint(raw_op.get("target"))
        results_lines.append(f"#{idx + 1} save_to_assets 失败: 未找到目标节点{hint}")
        return
    cfg_sta = dict(target.config or {})
    out = dict(target.output or {})
    url = str(out.get("url") or "").strip()
    txt_body = str(out.get("text") or "").strip()
    if not url and not txt_body:
        results_lines.append(f"#{idx + 1} save_to_assets 失败: 节点暂无可保存的内容")
        return

    storage_provider_name = "local"
    raw_out_obj_key = str(out.get("object_key") or "").strip()
    has_internal_url = bool(url and is_internal_storage_url(url, deps.storage))

    norm_obj_key = None
    if raw_out_obj_key:
        norm_obj_key = normalize_storage_object_key(raw_out_obj_key)
        if not norm_obj_key:
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 无权绑定目标节点的本地存储对象"
            )
            return
        key_ok = await is_storage_object_key_authorized(
            norm_obj_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=(deps.requester_user_id is None),
        )
        if not key_ok:
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 无权绑定目标节点的本地存储对象"
            )
            return

    url_key = None
    if has_internal_url:
        url_key = extract_storage_object_key(url, storage=deps.storage)
        if not url_key:
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 无权绑定目标节点的本地存储对象"
            )
            return
        url_key_ok = await is_storage_object_key_authorized(
            url_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=(deps.requester_user_id is None),
        )
        if not url_key_ok:
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 无权绑定目标节点的本地存储对象"
            )
            return

    if norm_obj_key and url_key and norm_obj_key.lower() != url_key.lower():
        results_lines.append(f"#{idx + 1} save_to_assets 拒绝: 节点存储键与媒体链接不一致")
        return

    eff_space_type = raw_space if raw_space in ("personal", "team") else canvas.space_type
    eff_team_id = None
    if eff_space_type == "team":
        if deps.requester_user_id:
            try:
                eff_team_id = await resolve_team_id_for_asset_write(
                    db,
                    deps.requester_user_id,
                    req_team_id,
                    fallback_canvas=canvas,
                    raise_http=False,
                )
            except ValueError as exc:
                results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                return
        elif canvas.space_type == "team" and canvas.team_id:
            eff_team_id = canvas.team_id
        else:
            results_lines.append(
                f"#{idx + 1} save_to_assets 失败: 团队空间素材必须指定有效的所属团队"
            )
            return

    created_folder = False
    if raw_folder and deps.requester_user_id:
        try:
            _, created_folder = await ensure_user_asset_folder(
                db,
                deps.requester_user_id,
                raw_folder,
                space_type=eff_space_type,
                commit=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
            return

    obj_key = norm_obj_key or url_key or f"node/{target.id}"
    pub_url = url
    safe_thumb_url = str(out.get("thumbnail_url") or "").strip()
    if safe_thumb_url and is_internal_storage_url(safe_thumb_url, deps.storage):
        thumb_key_sta = extract_storage_object_key(safe_thumb_url, storage=deps.storage)
        thumb_ok_sta = (
            await is_storage_object_key_authorized(
                thumb_key_sta,
                db=db,
                requester_user_id=deps.requester_user_id,
                canvas_id=deps.canvas_id,
                allow_unauthenticated_same_canvas=(deps.requester_user_id is None),
            )
            if thumb_key_sta
            else False
        )
        if not thumb_ok_sta:
            safe_thumb_url = ""
    mime_val = str(
        out.get("mime_type")
        or ("text/markdown" if target.node_type == "text" else "application/octet-stream")
    )
    file_sz = int(out.get("size_bytes") or 0)
    created_storage_obj_sta = False
    if target.node_type == "text" and txt_body and not pub_url:
        body_bytes = txt_body.encode("utf-8")
        gen_key = deps.storage.build_object_key(
            category=f"users/{deps.requester_user_id or 'anon'}/assets",
            filename=f"{target.id}.md",
            content_type="text/markdown",
        )
        stored = await deps.storage.put_bytes(
            body_bytes,
            object_key=gen_key,
            content_type="text/markdown; charset=utf-8",
        )
        storage_provider_name = stored.provider
        obj_key = stored.object_key
        pub_url = stored.public_url
        file_sz = stored.size
        created_storage_obj_sta = True

    # Cross-space isolation: detach `canvas_id` when target space/team differs from current canvas
    same_space_canvas = eff_space_type == canvas.space_type and (
        eff_space_type != "team" or eff_team_id == canvas.team_id
    )
    asset_canvas_id = deps.canvas_id if same_space_canvas else None
    title_val = raw_title or str(target.title or target.node_type)

    meta_node: dict[str, Any] = {
        "title": title_val,
        "prompt": str(cfg_sta.get("prompt") or out.get("prompt") or "")[:1000],
        "user_id": deps.requester_user_id,
        "space_type": eff_space_type,
        "folder": raw_folder or None,
        "saved": True,
        "source_node_id": target.id,
        "text": txt_body[:4000] if target.node_type == "text" else None,
    }
    if eff_space_type == "team" and eff_team_id:
        meta_node["team_id"] = eff_team_id

    asset = Asset(
        id=generate_id("ast"),
        canvas_id=asset_canvas_id,
        media_type=target.node_type,
        storage_provider=storage_provider_name,
        object_key=obj_key,
        public_url=pub_url or f"node://{target.id}",
        thumbnail_url=(safe_thumb_url or pub_url) or None,
        mime_type=mime_val,
        file_size=file_sz,
        meta=meta_node,
    )
    db.add(asset)
    await db.flush()
    new_changeset_entries.append(
        {
            "kind": "create_asset",
            "asset_id": asset.id,
            "linked_node_id": None,
            "created_storage_object": created_storage_obj_sta,
            "created_folder": created_folder,
            "folder_name": raw_folder if created_folder else None,
            "folder_space_type": eff_space_type if created_folder else None,
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.assets.updated",
        deps=deps,
        data={"action": "create", "asset_id": asset.id},
    )
    folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
    space_sfx = "，团队空间" if eff_space_type == "team" else ""
    results_lines.append(
        f"#{idx + 1} 已将「{target.title}」存入素材库 ({asset.id}{folder_sfx}{space_sfx})"
    )
    summary_tags.append("存入素材库")


async def handle_update_asset(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Update an owned Asset's `title`, `folder`, and/or `space_type`/`team_id`."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} update_asset 拒绝: 缺少有效的操作用户身份")
        return

    asset_id = str(raw_op.get("asset_id") or "").strip()
    if not asset_id:
        results_lines.append(f"#{idx + 1} update_asset 失败: 缺少 asset_id")
        return

    asset = await db.get(Asset, asset_id)
    if asset is None:
        results_lines.append(f"#{idx + 1} update_asset 失败: 未找到素材 ({asset_id})")
        return

    meta = dict(asset.meta or {})
    if not await is_asset_owner(db, asset, meta, uid):
        results_lines.append(f"#{idx + 1} update_asset 拒绝: 无权修改他人创建的素材 ({asset_id})")
        return

    has_title = "title" in raw_op and raw_op.get("title") is not None
    has_folder = "folder" in raw_op
    has_space = "space_type" in raw_op and raw_op.get("space_type") is not None
    has_team_id = "team_id" in raw_op and raw_op.get("team_id") is not None
    if not any((has_title, has_folder, has_space, has_team_id)):
        results_lines.append(
            f"#{idx + 1} update_asset 失败: 未提供需要更新的字段（title/folder/space_type）"
        )
        return

    new_title = ""
    if has_title:
        new_title = str(raw_op.get("title") or "").strip()[:200]
        if not new_title:
            results_lines.append(f"#{idx + 1} update_asset 失败: 素材标题不能为空")
            return

    if has_space:
        target_space = str(raw_op.get("space_type") or "").strip().lower()
        if target_space not in ("personal", "team"):
            results_lines.append(
                f"#{idx + 1} update_asset 失败: 不支持的 space_type '{target_space}'（仅支持 personal 或 team）"
            )
            return
    else:
        target_space = str(meta.get("space_type") or "personal")

    asset_cvs = await db.get(Canvas, asset.canvas_id) if asset.canvas_id else None
    eff_team_id: str | None = None
    if target_space == "team":
        req_tid = str(raw_op.get("team_id") or "").strip() or None
        existing_tid = str(meta.get("team_id") or "").strip() or None
        try:
            eff_team_id = await resolve_team_id_for_asset_write(
                db,
                uid,
                req_tid or existing_tid,
                fallback_canvas=asset_cvs or canvas,
                raise_http=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} update_asset 失败: {exc}")
            return

    new_folder = str(raw_op.get("folder") or "").strip() if has_folder else ""
    before_meta = copy.deepcopy(meta)
    before_canvas_id = asset.canvas_id

    created_folder = False
    if has_folder and new_folder:
        try:
            _, created_folder = await ensure_user_asset_folder(
                db,
                uid,
                new_folder,
                space_type=target_space,
                commit=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} update_asset 失败: {exc}")
            return

    if has_title:
        meta["title"] = new_title
    if has_folder:
        meta["folder"] = new_folder or None
    if has_space or target_space == "team":
        meta["space_type"] = target_space
        if target_space == "team" and eff_team_id:
            meta["team_id"] = eff_team_id
            if asset_cvs is not None and (
                asset_cvs.space_type != "team" or asset_cvs.team_id != eff_team_id
            ):
                asset.canvas_id = None
        else:
            meta.pop("team_id", None)
            if asset_cvs is not None and asset_cvs.space_type == "team":
                asset.canvas_id = None
    meta["saved"] = True

    asset.meta = meta
    flag_modified(asset, "meta")
    asset.updated_at = datetime.now(UTC)
    await db.flush()

    new_changeset_entries.append(
        {
            "kind": "update_asset",
            "asset_id": asset.id,
            "before_meta": before_meta,
            "before_canvas_id": before_canvas_id,
            "created_folder": created_folder,
            "folder_name": new_folder if created_folder else None,
            "folder_space_type": target_space if created_folder else None,
            "after_updated_at": asset.updated_at.isoformat() if asset.updated_at else "",
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.assets.updated",
        deps=deps,
        data={"action": "update", "asset_id": asset.id},
    )
    details: list[str] = []
    if has_folder:
        details.append(f"目录「{new_folder}」" if new_folder else "移出目录")
    if has_space:
        details.append("团队空间" if target_space == "team" else "个人空间")
    detail_sfx = f"（{' · '.join(details)}）" if details else ""
    results_lines.append(
        f"#{idx + 1} 已更新素材「{meta.get('title') or asset.id}」({asset.id}){detail_sfx}"
    )
    summary_tags.append("更新素材")


async def handle_manage_asset_folder(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Create or delete a user asset folder in personal or team space."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} manage_asset_folder 拒绝: 缺少有效的操作用户身份")
        return

    action = str(raw_op.get("action") or "").strip().lower()
    if action not in ("create", "delete"):
        results_lines.append(
            f"#{idx + 1} manage_asset_folder 失败: 不支持的操作 '{action}'（仅支持 create 或 delete）"
        )
        return

    folder_name = str(raw_op.get("name") or raw_op.get("folder") or "").strip()
    if not folder_name:
        results_lines.append(f"#{idx + 1} manage_asset_folder 失败: 目录名称不能为空")
        return

    raw_space = str(raw_op.get("space_type") or "").strip().lower()
    if raw_space and raw_space not in ("personal", "team"):
        results_lines.append(
            f"#{idx + 1} manage_asset_folder 失败: 不支持的 space_type '{raw_space}'（仅支持 personal 或 team）"
        )
        return
    eff_space = raw_space or "personal"
    space_label = "团队空间" if eff_space == "team" else "个人空间"

    if action == "create":
        try:
            _, created_new = await ensure_user_asset_folder(
                db,
                uid,
                folder_name,
                space_type=eff_space,
                commit=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} manage_asset_folder 失败: {exc}")
            return
        new_changeset_entries.append(
            {
                "kind": "manage_asset_folder",
                "action": "create",
                "user_id": uid,
                "space_type": eff_space,
                "folder_name": folder_name,
                "created_new": created_new,
            }
        )
        _enqueue_library_event(
            deferred_sse_events,
            event_type="library.assets.updated",
            deps=deps,
            data={"action": "folder_create", "folder": folder_name, "space_type": eff_space},
        )
        verb = "创建" if created_new else "确认存在"
        results_lines.append(f"#{idx + 1} 已{verb}素材目录「{folder_name}」（{space_label}）")
        summary_tags.append("管理素材目录")
        return

    try:
        del_info = await delete_user_asset_folder(
            db,
            uid,
            folder_name,
            space_type=eff_space,
            commit=False,
        )
    except PermissionError as exc:
        results_lines.append(f"#{idx + 1} manage_asset_folder 拒绝: {exc}")
        return
    except ValueError as exc:
        results_lines.append(f"#{idx + 1} manage_asset_folder 失败: {exc}")
        return

    affected_ids = list(del_info.get("affected_asset_ids") or [])
    new_changeset_entries.append(
        {
            "kind": "manage_asset_folder",
            "action": "delete",
            "user_id": uid,
            "space_type": eff_space,
            "folder_name": folder_name,
            "had_pref_entry": bool(del_info.get("had_pref_entry")),
            "affected_asset_ids": affected_ids,
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.assets.updated",
        deps=deps,
        data={"action": "folder_delete", "folder": folder_name, "space_type": eff_space},
    )
    results_lines.append(
        f"#{idx + 1} 已删除素材目录「{folder_name}」（{space_label}，已移出 {len(affected_ids)} 项素材目录标签并保留素材）"
    )
    summary_tags.append("管理素材目录")


async def handle_delete_assets(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_confirmations: list[dict[str, Any]],
) -> None:
    """Validate ownership and emit a HITL `delete_assets` confirmation card."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} delete_assets 拒绝: 缺少有效的操作用户身份")
        return

    raw_ids = list(
        dict.fromkeys(
            [
                *_as_str_list(raw_op.get("asset_ids")),
                *_as_str_list(raw_op.get("asset_id")),
            ]
        )
    )
    if not raw_ids:
        results_lines.append(f"#{idx + 1} delete_assets 失败: 未提供要删除的 asset_ids")
        return

    del_scope = str(raw_op.get("scope") or "library").strip().lower()
    if del_scope not in ("library", "history"):
        results_lines.append(
            f"#{idx + 1} delete_assets 失败: 不支持的删除范围 '{del_scope}'（仅支持 library 或 history）"
        )
        return

    canvas_cache: dict[str, Canvas | None] = {}
    valid_rows: list[tuple[Asset, dict[str, Any]]] = []
    for aid in raw_ids:
        ast = await db.get(Asset, aid)
        if ast is None:
            results_lines.append(f"#{idx + 1} delete_assets 失败: 未找到素材 ({aid})")
            continue
        meta = dict(ast.meta or {})
        if not await is_asset_owner(db, ast, meta, uid, canvas_cache=canvas_cache):
            results_lines.append(
                f"#{idx + 1} delete_assets 拒绝: 无权删除他人创建的素材 ({aid})"
            )
            continue
        if del_scope == "library" and meta.get("deleted_from_library"):
            results_lines.append(
                f"#{idx + 1} delete_assets 失败: 素材 ({aid}) 已从素材库中删除"
            )
            continue
        if del_scope == "history" and meta.get("deleted_from_history"):
            results_lines.append(
                f"#{idx + 1} delete_assets 失败: 素材 ({aid}) 已从生成历史中删除"
            )
            continue
        valid_rows.append((ast, meta))

    if not valid_rows:
        return

    req_id = generate_id("cfm")
    valid_ids: list[str] = []
    titles: list[str] = []
    items: list[dict[str, Any]] = []
    for ast, meta in valid_rows:
        title = str(meta.get("title") or ast.media_type or ast.id).strip()
        valid_ids.append(ast.id)
        titles.append(title)
        items.append(
            {
                "id": ast.id,
                "title": title,
                "media_type": ast.media_type,
                "thumbnail_url": ast.thumbnail_url
                or (ast.public_url if ast.media_type == "image" else None),
                "folder": meta.get("folder"),
                "space_type": str(meta.get("space_type") or "personal"),
            }
        )

    joined_titles = "、".join(titles[:6]) + (
        f" 等 {len(titles)} 项" if len(titles) > 6 else ""
    )
    noun = "生成历史" if del_scope == "history" else "素材"
    confirm_item: dict[str, Any] = {
        "run_id": deps.run_id,
        "thread_id": deps.thread_id,
        "request_id": req_id,
        "kind": "delete_assets",
        "requester_user_id": uid,
        "asset_ids": valid_ids,
        "titles": titles,
        "delete_scope": del_scope,
        "items": items,
        "message": f"Agent 请求删除 {len(valid_rows)} 项{noun}：{joined_titles}",
        "status": "pending",
        "created_at": datetime.now(UTC).isoformat(),
    }
    new_confirmations.append(confirm_item)
    results_lines.append(
        f"#{idx + 1} 已向用户弹出删除素材确认卡片（{len(valid_rows)} 项：{joined_titles}），用户点击确认后会自动删除"
    )
    summary_tags.append("发起删除素材确认")


def _find_card_in_list(
    cards: list[dict[str, Any]],
    *,
    card_id: str | None,
    name: str | None,
) -> dict[str, Any] | None:
    if card_id:
        for c in cards:
            if str(c.get("id") or "").strip() == card_id:
                return c
        return None
    if name:
        clean_low = name.strip().lstrip("@").strip().lower()
        if not clean_low:
            return None
        for c in cards:
            if str(c.get("name") or "").strip().lstrip("@").strip().lower() == clean_low:
                return c
    return None


async def handle_delete_character_card(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    results_lines: list[str],
    summary_tags: list[str],
    new_confirmations: list[dict[str, Any]],
) -> None:
    """Validate scope & folder RBAC and emit HITL `delete_character_cards` confirmation card(s)."""
    raw_scope = str(raw_op.get("scope") or "").strip().lower()
    if raw_scope and raw_scope not in ("canvas", "project", "folder"):
        results_lines.append(
            f"#{idx + 1} delete_character_card 失败: 不支持的作用域 '{raw_scope}'（仅支持 canvas 或 project）"
        )
        return
    top_scope: str | None = (
        "folder"
        if raw_scope in ("project", "folder")
        else ("canvas" if raw_scope == "canvas" else None)
    )

    specs: list[tuple[str | None, str | None, str | None]] = []
    raw_cards_list = raw_op.get("cards")
    if isinstance(raw_cards_list, list):
        for entry in raw_cards_list:
            if isinstance(entry, dict):
                c_id = str(entry.get("card_id") or entry.get("id") or "").strip() or None
                c_nm = str(entry.get("name") or "").strip().lstrip("@").strip() or None
                e_sc_raw = str(entry.get("scope") or "").strip().lower()
                e_sc = (
                    "folder"
                    if e_sc_raw in ("project", "folder")
                    else ("canvas" if e_sc_raw == "canvas" else top_scope)
                )
                if c_id or c_nm:
                    specs.append((c_id, c_nm, e_sc))
            elif isinstance(entry, str) and entry.strip():
                tok = entry.strip()
                if tok.startswith("chr_"):
                    specs.append((tok, None, top_scope))
                else:
                    specs.append((None, tok.lstrip("@").strip(), top_scope))

    for cid_tok in _as_str_list(raw_op.get("card_ids")):
        specs.append((cid_tok, None, top_scope))
    for nm_tok in _as_str_list(raw_op.get("names")):
        clean_nm = nm_tok.lstrip("@").strip()
        if clean_nm:
            specs.append((None, clean_nm, top_scope))

    single_cid = str(raw_op.get("card_id") or "").strip() or None
    single_nm = str(raw_op.get("name") or "").strip().lstrip("@").strip() or None
    if single_cid or single_nm:
        specs.append((single_cid, single_nm, top_scope))

    if not specs:
        results_lines.append(
            f"#{idx + 1} delete_character_card 失败: 请提供要删除的角色 card_id、name 或 cards 列表"
        )
        return

    canvas_cards = [
        dict(c)
        for c in list((canvas.settings or {}).get("character_cards") or [])
        if isinstance(c, dict)
    ]
    folder_obj: CanvasFolder | None = None
    folder_cards: list[dict[str, Any]] = []
    if canvas.folder_id:
        folder_obj = await db.scalar(
            select(CanvasFolder)
            .where(CanvasFolder.id == canvas.folder_id)
            .execution_options(populate_existing=True)
        )
        if folder_obj is not None:
            folder_cards = [
                dict(c)
                for c in list((folder_obj.settings or {}).get("character_cards") or [])
                if isinstance(c, dict)
            ]

    resolved_by_scope: dict[str, list[dict[str, Any]]] = {"canvas": [], "folder": []}
    seen_ids_by_scope: dict[str, set[str]] = {"canvas": set(), "folder": set()}

    for spec_cid, spec_nm, spec_scope in specs:
        label = spec_cid or (f"@{spec_nm}" if spec_nm else "未知角色")
        if spec_scope == "folder":
            if folder_obj is None:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 当前画布未归属项目文件夹，不存在项目角色卡 ({label})"
                )
                continue
            hit = _find_card_in_list(folder_cards, card_id=spec_cid, name=spec_nm)
            if hit is None:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 未在项目角色库中找到目标角色卡 ({label})"
                )
                continue
            hit_id = str(hit.get("id") or "").strip()
            if hit_id and hit_id not in seen_ids_by_scope["folder"]:
                seen_ids_by_scope["folder"].add(hit_id)
                resolved_by_scope["folder"].append(hit)
        elif spec_scope == "canvas":
            hit = _find_card_in_list(canvas_cards, card_id=spec_cid, name=spec_nm)
            if hit is None:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 未在画布角色库中找到目标角色卡 ({label})"
                )
                continue
            hit_id = str(hit.get("id") or "").strip()
            if hit_id and hit_id not in seen_ids_by_scope["canvas"]:
                seen_ids_by_scope["canvas"].add(hit_id)
                resolved_by_scope["canvas"].append(hit)
        else:
            c_hit = _find_card_in_list(canvas_cards, card_id=spec_cid, name=spec_nm)
            f_hit = (
                _find_card_in_list(folder_cards, card_id=spec_cid, name=spec_nm)
                if folder_obj is not None
                else None
            )
            if c_hit is not None and f_hit is not None and not spec_cid:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 角色 @{spec_nm} 同时存在于画布角色库与项目角色库，请明确指定 scope=\"canvas\" 或 scope=\"project\"（或传 card_id）"
                )
                continue
            if c_hit is not None:
                hit_id = str(c_hit.get("id") or "").strip()
                if hit_id and hit_id not in seen_ids_by_scope["canvas"]:
                    seen_ids_by_scope["canvas"].add(hit_id)
                    resolved_by_scope["canvas"].append(c_hit)
            elif f_hit is not None:
                hit_id = str(f_hit.get("id") or "").strip()
                if hit_id and hit_id not in seen_ids_by_scope["folder"]:
                    seen_ids_by_scope["folder"].add(hit_id)
                    resolved_by_scope["folder"].append(f_hit)
            else:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 未找到目标角色卡 ({label})"
                )

    # Strictly enforce folder edit permission for project cards (never silently downgrade!)
    if resolved_by_scope["folder"]:
        if folder_obj is None:
            resolved_by_scope["folder"] = []
        elif deps.requester_user_id:
            can_edit_fld, _ = await resolve_folder_access(db, folder_obj, deps.requester_user_id)
            if not can_edit_fld:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 拒绝: 无权编辑项目角色库"
                )
                resolved_by_scope["folder"] = []

    for grp_scope in ("canvas", "folder"):
        grp_cards = resolved_by_scope[grp_scope]
        if not grp_cards:
            continue
        req_id = generate_id("cfm")
        card_ids: list[str] = []
        titles: list[str] = []
        items: list[dict[str, Any]] = []
        for c in grp_cards:
            cid = str(c.get("id") or "").strip()
            cname = str(c.get("name") or "").strip().lstrip("@").strip() or cid
            refs = [str(u).strip() for u in list(c.get("reference_image_urls") or []) if str(u or "").strip()]
            thumb = str(c.get("avatar_url") or "").strip() or (refs[0] if refs else None)
            subtitle = (
                str(c.get("role_tag") or "").strip()
                or str(c.get("description") or "").strip()[:40]
                or None
            )
            card_ids.append(cid)
            titles.append(f"@{cname}")
            items.append(
                {
                    "id": cid,
                    "title": f"@{cname}",
                    "subtitle": subtitle,
                    "thumbnail_url": thumb,
                    "scope": "project" if grp_scope == "folder" else "canvas",
                }
            )
        joined_titles = "、".join(titles[:6]) + (
            f" 等 {len(titles)} 张" if len(titles) > 6 else ""
        )
        scope_noun = "项目" if grp_scope == "folder" else "画布"
        confirm_item: dict[str, Any] = {
            "run_id": deps.run_id,
            "thread_id": deps.thread_id,
            "request_id": req_id,
            "kind": "delete_character_cards",
            "requester_user_id": deps.requester_user_id,
            "card_ids": card_ids,
            "titles": titles,
            "scope": grp_scope,
            "folder_id": folder_obj.id if (grp_scope == "folder" and folder_obj is not None) else None,
            "items": items,
            "message": f"Agent 请求删除 {len(grp_cards)} 张{scope_noun}角色卡：{joined_titles}",
            "status": "pending",
            "created_at": datetime.now(UTC).isoformat(),
        }
        new_confirmations.append(confirm_item)
        results_lines.append(
            f"#{idx + 1} 已向用户弹出删除角色卡确认卡片（{len(grp_cards)} 张{scope_noun}角色卡：{joined_titles}），用户点击确认后会自动删除"
        )
        summary_tags.append("发起删除角色卡确认")


async def handle_update_template(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Update an owned non-public WorkflowTemplate's `name` and/or `description`."""
    tpl_id = str(raw_op.get("template_id") or "").strip()
    if not tpl_id:
        results_lines.append(f"#{idx + 1} update_template 失败: 缺少 template_id")
        return

    tpl = await db.get(WorkflowTemplate, tpl_id)
    if tpl is None:
        results_lines.append(f"#{idx + 1} update_template 失败: 未找到模板 ({tpl_id})")
        return

    if not can_modify_template(tpl, deps.requester_user_id):
        reason = "系统预置模板不可修改" if tpl.space_type == "public" else "仅模板创建者本人可修改"
        results_lines.append(f"#{idx + 1} update_template 拒绝: {reason} ({tpl_id})")
        return

    has_name = "name" in raw_op and raw_op.get("name") is not None
    has_desc = "description" in raw_op and raw_op.get("description") is not None
    if not has_name and not has_desc:
        results_lines.append(
            f"#{idx + 1} update_template 失败: 未提供需要更新的 name 或 description"
        )
        return

    clean_name = ""
    if has_name:
        clean_name = str(raw_op.get("name") or "").strip()[:120]
        if not clean_name:
            results_lines.append(f"#{idx + 1} update_template 失败: 模板名称不能为空")
            return

    before_template = {
        "id": tpl.id,
        "user_id": tpl.user_id,
        "space_type": tpl.space_type,
        "name": tpl.name,
        "description": tpl.description,
        "cover_url": tpl.cover_url,
        "graph_data": copy.deepcopy(dict(tpl.graph_data or {})),
    }

    if has_name:
        tpl.name = clean_name
    if has_desc:
        tpl.description = str(raw_op.get("description") or "").strip()[:500]
    tpl.updated_at = datetime.now(UTC)
    await db.flush()

    new_changeset_entries.append(
        {
            "kind": "update_template",
            "template_id": tpl.id,
            "before_template": before_template,
            "after_updated_at": tpl.updated_at.isoformat() if tpl.updated_at else "",
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.templates.updated",
        deps=deps,
        data={"action": "update", "template_id": tpl.id},
    )
    results_lines.append(f"#{idx + 1} 已更新模板「{tpl.name}」({tpl.id})")
    summary_tags.append("更新模板")


async def handle_delete_templates(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_confirmations: list[dict[str, Any]],
) -> None:
    """Validate ownership/non-public guard and emit a HITL `delete_templates` confirmation card."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} delete_templates 拒绝: 缺少有效的操作用户身份")
        return

    raw_ids = list(
        dict.fromkeys(
            [
                *_as_str_list(raw_op.get("template_ids")),
                *_as_str_list(raw_op.get("template_id")),
            ]
        )
    )
    if not raw_ids:
        results_lines.append(f"#{idx + 1} delete_templates 失败: 未提供要删除的 template_ids")
        return

    valid_tpls: list[WorkflowTemplate] = []
    for tid in raw_ids:
        tpl = await db.get(WorkflowTemplate, tid)
        if tpl is None:
            results_lines.append(f"#{idx + 1} delete_templates 失败: 未找到模板 ({tid})")
            continue
        if not can_modify_template(tpl, uid):
            reason = "系统预置模板不可删除" if tpl.space_type == "public" else "仅模板创建者本人可删除"
            results_lines.append(f"#{idx + 1} delete_templates 拒绝: {reason} ({tid})")
            continue
        valid_tpls.append(tpl)

    if not valid_tpls:
        return

    req_id = generate_id("cfm")
    valid_ids = [t.id for t in valid_tpls]
    titles = [t.name for t in valid_tpls]
    items = [
        {
            "id": t.id,
            "title": t.name,
            "subtitle": str(t.description or "").strip()[:60] or None,
            "thumbnail_url": t.cover_url,
            "space_type": t.space_type,
        }
        for t in valid_tpls
    ]
    joined_titles = "、".join(titles[:6]) + (
        f" 等 {len(titles)} 个" if len(titles) > 6 else ""
    )
    confirm_item: dict[str, Any] = {
        "run_id": deps.run_id,
        "thread_id": deps.thread_id,
        "request_id": req_id,
        "kind": "delete_templates",
        "requester_user_id": uid,
        "template_ids": valid_ids,
        "titles": titles,
        "items": items,
        "message": f"Agent 请求删除 {len(valid_tpls)} 个工作流模板：{joined_titles}",
        "status": "pending",
        "created_at": datetime.now(UTC).isoformat(),
    }
    new_confirmations.append(confirm_item)
    results_lines.append(
        f"#{idx + 1} 已向用户弹出删除模板确认卡片（{len(valid_tpls)} 个：{joined_titles}），用户点击确认后会自动删除"
    )
    summary_tags.append("发起删除模板确认")


async def _find_copy_source_card(
    *,
    copy_from_card_id: str,
    from_canvas_id: str | None,
    from_folder_id: str | None,
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
) -> tuple[dict[str, Any] | None, str | None, str | None, str | None]:
    """Locate a source character card with strict read-access verification.

    Returns `(card_dict, resolve_canvas_id, source_owner_id, error_msg)`.
    """
    uid = str(deps.requester_user_id or "").strip() or None

    if from_folder_id:
        src_fld = await db.get(CanvasFolder, from_folder_id)
        if src_fld is None:
            return None, None, None, f"失败: 未找到来源项目文件夹 ({from_folder_id})"
        if uid:
            if not await has_folder_access(db, src_fld, uid):
                return None, None, None, f"拒绝: 无权访问来源项目文件夹 ({from_folder_id})"
        elif from_folder_id != canvas.folder_id:
            return None, None, None, f"拒绝: 无权访问来源项目文件夹 ({from_folder_id})"
        f_cards = [
            dict(c)
            for c in list((src_fld.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
        if hit is None:
            return None, None, None, f"失败: 未在来源项目中找到角色卡 ({copy_from_card_id})"
        sibling_cid = await db.scalar(
            select(Canvas.id).where(Canvas.folder_id == src_fld.id).limit(1)
        )
        return hit, (str(sibling_cid) if sibling_cid else deps.canvas_id), src_fld.user_id, None

    if from_canvas_id:
        src_cvs = await db.get(Canvas, from_canvas_id)
        if src_cvs is None:
            return None, None, None, f"失败: 未找到来源画布 ({from_canvas_id})"
        if uid:
            if not await has_canvas_access(db, src_cvs, uid):
                return None, None, None, f"拒绝: 无权访问来源画布 ({from_canvas_id})"
        elif from_canvas_id != canvas.id:
            return None, None, None, f"拒绝: 无权访问来源画布 ({from_canvas_id})"
        c_cards = [
            dict(c)
            for c in list((src_cvs.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        hit = _find_card_in_list(c_cards, card_id=copy_from_card_id, name=None)
        if hit is not None:
            return hit, src_cvs.id, src_cvs.user_id, None
        if src_cvs.folder_id:
            src_fld = await db.get(CanvasFolder, src_cvs.folder_id)
            if src_fld is not None and (not uid or await has_folder_access(db, src_fld, uid)):
                f_cards = [
                    dict(c)
                    for c in list((src_fld.settings or {}).get("character_cards") or [])
                    if isinstance(c, dict)
                ]
                f_hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
                if f_hit is not None:
                    return f_hit, src_cvs.id, src_fld.user_id, None
        return None, None, None, f"失败: 未在来源画布中找到角色卡 ({copy_from_card_id})"

    # Auto-search: current canvas & folder first, then bounded accessible folders & canvases
    cur_c_cards = [
        dict(c)
        for c in list((canvas.settings or {}).get("character_cards") or [])
        if isinstance(c, dict)
    ]
    hit = _find_card_in_list(cur_c_cards, card_id=copy_from_card_id, name=None)
    if hit is not None:
        return hit, canvas.id, canvas.user_id, None

    if canvas.folder_id:
        cur_fld = await db.get(CanvasFolder, canvas.folder_id)
        if cur_fld is not None:
            f_cards = [
                dict(c)
                for c in list((cur_fld.settings or {}).get("character_cards") or [])
                if isinstance(c, dict)
            ]
            f_hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
            if f_hit is not None:
                return f_hit, canvas.id, cur_fld.user_id, None

    if not uid:
        return None, None, None, f"失败: 未找到来源角色卡 ({copy_from_card_id})"

    accessible_tids = await get_user_team_ids(db, uid)
    fld_clauses: list[Any] = [CanvasFolder.user_id == uid]
    cvs_clauses: list[Any] = [Canvas.user_id == uid]
    if accessible_tids:
        fld_clauses.append(
            (CanvasFolder.space_type == "team") & CanvasFolder.team_id.in_(list(accessible_tids))
        )
        cvs_clauses.append(
            (Canvas.space_type == "team") & Canvas.team_id.in_(list(accessible_tids))
        )

    cand_folders = (
        await db.scalars(
            select(CanvasFolder)
            .where(
                or_(*fld_clauses),
                cast(CanvasFolder.settings, String).contains(copy_from_card_id),
            )
            .limit(80)
        )
    ).all()
    for cfld in cand_folders:
        if not await has_folder_access(db, cfld, uid):
            continue
        f_cards = [
            dict(c)
            for c in list((cfld.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        f_hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
        if f_hit is not None:
            sib_cid = await db.scalar(
                select(Canvas.id).where(Canvas.folder_id == cfld.id).limit(1)
            )
            return f_hit, (str(sib_cid) if sib_cid else deps.canvas_id), cfld.user_id, None

    cand_canvases = (
        await db.scalars(
            select(Canvas)
            .where(
                or_(*cvs_clauses),
                cast(Canvas.settings, String).contains(copy_from_card_id),
            )
            .limit(80)
        )
    ).all()
    for ccvs in cand_canvases:
        if not await has_canvas_access(db, ccvs, uid):
            continue
        c_cards = [
            dict(c)
            for c in list((ccvs.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        c_hit = _find_card_in_list(c_cards, card_id=copy_from_card_id, name=None)
        if c_hit is not None:
            return c_hit, ccvs.id, ccvs.user_id, None

    return None, None, None, f"失败: 未找到可访问的来源角色卡 ({copy_from_card_id})"


async def handle_upsert_character_card(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    is_pg: bool,
    resolve_node: Callable[[str | None], CanvasNode | None],
    touch_node: Callable[[str], None],
    get_accessible_tids: Callable[[], Any],
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> bool:
    """Create, update, rename, incrementally edit, or cross-canvas copy a Character Card.

    Returns True when character cards were mutated (so caller refreshes `deps.character_cards`).
    """
    uid = str(deps.requester_user_id or "").strip() or None
    allow_unauth_same_canvas = uid is None

    # 1) Optional cross-canvas / cross-project copy base
    copied_base: dict[str, Any] | None = None
    copy_from_id = str(raw_op.get("copy_from_card_id") or "").strip()
    if copy_from_id:
        from_cid = str(raw_op.get("from_canvas_id") or "").strip() or None
        from_fid = str(raw_op.get("from_folder_id") or "").strip() or None
        src_card, src_cid, src_owner_id, copy_err = await _find_copy_source_card(
            copy_from_card_id=copy_from_id,
            from_canvas_id=from_cid,
            from_folder_id=from_fid,
            deps=deps,
            db=db,
            canvas=canvas,
        )
        if copy_err is not None or src_card is None:
            results_lines.append(f"#{idx + 1} upsert_character_card {copy_err}")
            return False

        live_urls = await resolve_character_card_live_urls(
            db, src_cid or deps.canvas_id, src_card
        )
        auth_copied_urls: list[str] = []
        for u in live_urls:
            ok_u, _ = await _authorize_media_url(
                u,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
                canvas_id_override=src_cid or deps.canvas_id,
            )
            if ok_u and u not in auth_copied_urls:
                auth_copied_urls.append(u)

        raw_src_avatar = str(src_card.get("avatar_url") or "").strip()
        copied_avatar: str | None = None
        if raw_src_avatar:
            ok_av, _ = await _authorize_media_url(
                raw_src_avatar,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
                canvas_id_override=src_cid or deps.canvas_id,
            )
            if ok_av:
                copied_avatar = raw_src_avatar
        if not copied_avatar and auth_copied_urls:
            copied_avatar = auth_copied_urls[0]

        copied_base = {
            k: v for k, v in copy.deepcopy(src_card).items() if not str(k).startswith("_")
        }
        copied_base.pop("id", None)
        copied_base["source_node_ids"] = []
        copied_base["reference_image_urls"] = auth_copied_urls
        copied_base["avatar_url"] = copied_avatar
        # Strip personal Volcengine Ark Asset ID whenever copying from a different owner!
        if not uid or not src_owner_id or str(src_owner_id) != uid:
            copied_base["ark_asset_id"] = None

    # 2) Load current canvas cards & optional folder (locked in canonical PG order after Canvas)
    canvas_cards = copy.deepcopy(
        [
            dict(c)
            for c in list((canvas.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
    )
    folder_obj: CanvasFolder | None = None
    folder_cards: list[dict[str, Any]] = []
    target_card_id = str(raw_op.get("card_id") or "").strip()
    req_scope = str(raw_op.get("scope") or "").strip().lower()

    need_folder = bool(
        canvas.folder_id and (req_scope in ("project", "folder") or bool(target_card_id))
    )
    if need_folder and canvas.folder_id:
        fld_stmt = (
            select(CanvasFolder)
            .where(CanvasFolder.id == canvas.folder_id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            fld_stmt = fld_stmt.with_for_update()
        folder_obj = await db.scalar(fld_stmt)
        if folder_obj is not None:
            folder_cards = copy.deepcopy(
                [
                    dict(c)
                    for c in list((folder_obj.settings or {}).get("character_cards") or [])
                    if isinstance(c, dict)
                ]
            )

    has_name_param = "name" in raw_op and raw_op.get("name") is not None
    raw_clean_name = (
        re.sub(r"\s+", " ", str(raw_op.get("name") or "").strip()).lstrip("@").strip()[:48]
        if has_name_param
        else ""
    )
    if has_name_param and not raw_clean_name:
        results_lines.append(f"#{idx + 1} upsert_character_card 失败: 角色名称不能为空")
        return False

    # 3) Determine target scope & existing card (respecting strict folder RBAC when targeting folder cards)
    is_folder = False
    target_folder: CanvasFolder | None = None
    existing_card: dict[str, Any] | None = None

    if target_card_id:
        hit_folder = (
            _find_card_in_list(folder_cards, card_id=target_card_id, name=None)
            if folder_obj is not None
            else None
        )
        hit_canvas = _find_card_in_list(canvas_cards, card_id=target_card_id, name=None)
        if req_scope in ("project", "folder"):
            if folder_obj is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 当前画布未归属项目文件夹"
                )
                return False
            if uid:
                can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
                if not can_edit_fld:
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 拒绝: 无权编辑项目角色库"
                    )
                    return False
            if hit_folder is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 未在项目角色库中找到角色卡 ({target_card_id})"
                )
                return False
            is_folder = True
            target_folder = folder_obj
            existing_card = hit_folder
        elif req_scope == "canvas":
            if hit_canvas is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 未在画布角色库中找到角色卡 ({target_card_id})"
                )
                return False
            existing_card = hit_canvas
        else:
            if hit_folder is not None and hit_canvas is None:
                if uid and folder_obj is not None:
                    can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
                    if not can_edit_fld:
                        results_lines.append(
                            f"#{idx + 1} upsert_character_card 拒绝: 无权编辑项目角色库"
                        )
                        return False
                is_folder = True
                target_folder = folder_obj
                existing_card = hit_folder
            elif hit_canvas is not None:
                existing_card = hit_canvas
            else:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 未找到目标角色卡 ({target_card_id})"
                )
                return False
    elif req_scope in ("project", "folder") and canvas.folder_id and folder_obj is not None:
        can_edit_fld = True
        if uid:
            can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
        if can_edit_fld:
            is_folder = True
            target_folder = folder_obj
        else:
            # Refuse explicitly if trying to overwrite an existing project card; allow brand-new
            # cards without `card_id` to fall back to canvas scope for backward compatibility.
            cand_nm = raw_clean_name or str((copied_base or {}).get("name") or "").strip()
            if cand_nm and _find_card_in_list(folder_cards, card_id=None, name=cand_nm) is not None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 无权编辑项目角色库"
                )
                return False

    prev_cards = folder_cards if (is_folder and target_folder is not None) else canvas_cards

    # 4) Resolve final `clean_name` and check rename collisions
    if raw_clean_name:
        clean_name = raw_clean_name
    elif existing_card is not None:
        clean_name = (
            str(existing_card.get("name") or "").strip().lstrip("@").strip()[:48]
        )
    elif copied_base is not None:
        clean_name = (
            str(copied_base.get("name") or "").strip().lstrip("@").strip()[:48]
        )
    else:
        clean_name = ""

    if not clean_name:
        results_lines.append(f"#{idx + 1} upsert_character_card 失败: 角色名称不能为空")
        return False

    if existing_card is None:
        existing_card = _find_card_in_list(prev_cards, card_id=None, name=clean_name)

    before_card_snap = copy.deepcopy(existing_card) if existing_card is not None else None
    if existing_card is not None:
        orig_cid = str(existing_card.get("id") or "").strip()
        orig_name_low = str(existing_card.get("name") or "").strip().lstrip("@").strip().lower()
        base_cards = [
            c
            for c in prev_cards
            if (orig_cid and str(c.get("id") or "").strip() != orig_cid)
            or (
                not orig_cid
                and str(c.get("name") or "").strip().lstrip("@").strip().lower() != orig_name_low
            )
        ]
        if clean_name.lower() != orig_name_low:
            collision = _find_card_in_list(base_cards, card_id=None, name=clean_name)
            if collision is not None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 角色名称 @{clean_name} 已存在，无法重命名冲突"
                )
                return False
    else:
        base_cards = list(prev_cards)

    # 5) Collect & authorize attachments (`attachment_index` / `attachment_indices`)
    att_indices: list[int] = []
    if "attachment_index" in raw_op and raw_op.get("attachment_index") is not None:
        a_idx, a_err = _parse_attachment_index(raw_op.get("attachment_index"), deps.attachments)
        if a_err is not None or a_idx is None:
            results_lines.append(f"#{idx + 1} upsert_character_card 失败: {a_err}")
            return False
        att_indices.append(a_idx)
    if "attachment_indices" in raw_op and raw_op.get("attachment_indices") is not None:
        raw_att_list = raw_op.get("attachment_indices")
        if not isinstance(raw_att_list, list):
            results_lines.append(
                f"#{idx + 1} upsert_character_card 失败: attachment_indices 必须是整数列表"
            )
            return False
        for raw_ai in raw_att_list:
            a_idx, a_err = _parse_attachment_index(raw_ai, deps.attachments)
            if a_err is not None or a_idx is None:
                results_lines.append(f"#{idx + 1} upsert_character_card 失败: {a_err}")
                return False
            if a_idx not in att_indices:
                att_indices.append(a_idx)

    att_urls: list[str] = []
    for a_idx in att_indices:
        validated_att, att_val_err = await _validate_attachment_media(
            deps.attachments[a_idx], deps=deps, db=db
        )
        if att_val_err is not None or validated_att is None:
            results_lines.append(f"#{idx + 1} upsert_character_card {att_val_err}")
            return False
        au = str(validated_att["url"] or "").strip()
        if au and au not in att_urls:
            att_urls.append(au)

    # 6) Collect & authorize library assets (`asset_id` / `asset_ids`)
    req_asset_ids = list(
        dict.fromkeys(
            [
                *_as_str_list(raw_op.get("asset_id")),
                *_as_str_list(raw_op.get("asset_ids")),
            ]
        )
    )
    asset_urls: list[str] = []
    if req_asset_ids:
        acc_tids = await get_accessible_tids()
        for aid in req_asset_ids:
            ast = await db.get(Asset, aid)
            ast_cvs = (
                await db.get(Canvas, ast.canvas_id)
                if (ast is not None and ast.canvas_id and ast.canvas_id != canvas.id)
                else (canvas if (ast is not None and ast.canvas_id == canvas.id) else None)
            )
            auth_cids: set[str] = set()
            if (
                ast_cvs is not None
                and ast_cvs.id != canvas.id
                and uid
                and await has_canvas_access(db, ast_cvs, uid)
            ):
                auth_cids.add(ast_cvs.id)
            if ast is None or not _is_asset_authorized(
                ast,
                canvas=canvas,
                requester_user_id=uid,
                asset_canvas=ast_cvs,
                authorized_canvas_ids=auth_cids,
                accessible_team_ids=acc_tids,
            ):
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 素材不存在或无权访问 ({aid})"
                )
                return False
            cand_u = (
                str(ast.thumbnail_url or "").strip()
                if ast.media_type == "video"
                else str(ast.public_url or "").strip()
            )
            if not cand_u or cand_u.startswith("node://"):
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 素材 ({aid}) 缺少可用图片链接"
                )
                return False
            u_ok, _ = await _authorize_media_url(
                cand_u,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
                canvas_id_override=ast.canvas_id or deps.canvas_id,
            )
            if not u_ok:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 素材链接未授权或不安全 ({aid})"
                )
                return False
            if cand_u not in asset_urls:
                asset_urls.append(cand_u)

    # 7) Validate explicit `reference_image_urls`, `add_reference_image_urls`, and `avatar_url`
    has_ref_urls_param = "reference_image_urls" in raw_op
    explicit_ref_urls = [u for u in _as_str_list(raw_op.get("reference_image_urls")) if u]
    add_ref_urls = [u for u in _as_str_list(raw_op.get("add_reference_image_urls")) if u]
    rem_ref_urls = [u for u in _as_str_list(raw_op.get("remove_reference_image_urls")) if u]

    for check_u in (*explicit_ref_urls, *add_ref_urls):
        ok_u, _ = await _authorize_media_url(
            check_u,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        if not ok_u:
            results_lines.append(
                f"#{idx + 1} upsert_character_card 拒绝: 无权绑定未授权或不安全的参考图链接"
            )
            return False

    has_avatar_param = "avatar_url" in raw_op
    explicit_avatar_url: str | None = None
    if has_avatar_param and raw_op.get("avatar_url") is not None:
        cand_av = str(raw_op.get("avatar_url") or "").strip()
        if cand_av:
            ok_av, _ = await _authorize_media_url(
                cand_av,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
            )
            if not ok_av:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 无权绑定未授权或不安全的头像链接"
                )
                return False
            explicit_avatar_url = cand_av

    # 8) Build merged card base (existing -> copy base -> overrides)
    if existing_card is not None:
        merged_card: dict[str, Any] = copy.deepcopy(existing_card)
        if copied_base is not None:
            for k, v in copied_base.items():
                if k not in ("id", "created_at"):
                    merged_card[k] = v
    elif copied_base is not None:
        merged_card = copy.deepcopy(copied_base)
    else:
        merged_card = {}

    merged_card["name"] = clean_name
    for field_key in ("role_tag", "description", "negative_prompt", "voice_id"):
        if raw_op.get(field_key) is not None:
            merged_card[field_key] = raw_op.get(field_key)
    if "ark_asset_id" in raw_op:
        merged_card["ark_asset_id"] = raw_op.get("ark_asset_id")
    if "aliases" in raw_op:
        merged_card["aliases"] = [] if raw_op.get("aliases") is None else raw_op.get("aliases")

    # 9) Resolve `source_nodes` + incremental `add_source_nodes` / `remove_source_nodes`
    has_src_node_param = any(
        k in raw_op for k in ("source_node_ids", "source_nodes", "source_node")
    )
    src_node_tokens = [
        *_as_str_list(raw_op.get("source_node_ids")),
        *_as_str_list(
            raw_op.get("source_nodes")
            if "source_nodes" in raw_op
            else raw_op.get("source_node")
        ),
    ]
    add_src_tokens = [
        *_as_str_list(raw_op.get("add_source_nodes")),
        *_as_str_list(raw_op.get("add_source_node_ids")),
    ]
    rem_src_tokens = [
        *_as_str_list(raw_op.get("remove_source_nodes")),
        *_as_str_list(raw_op.get("remove_source_node_ids")),
    ]

    async def _collect_node_urls(nd: CanvasNode) -> list[str]:
        out_nd = dict(nd.output or {})
        out_urls: list[str] = []
        primary = str(out_nd.get("url") or "").strip()
        if primary:
            ok_p, _ = await _authorize_media_url(
                primary,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
            )
            if ok_p:
                out_urls.append(primary)
        return out_urls

    def _collect_all_node_output_urls(nd: CanvasNode) -> set[str]:
        out_nd = dict(nd.output or {})
        found: set[str] = set()
        for k_u in ("url", "last_frame_url", "thumbnail_url"):
            u_val = str(out_nd.get(k_u) or "").strip()
            if u_val:
                found.add(u_val)
        for v_item in list(out_nd.get("versions") or []):
            if isinstance(v_item, dict):
                for k_u in ("url", "last_frame_url", "thumbnail_url"):
                    u_val = str(v_item.get(k_u) or "").strip()
                    if u_val:
                        found.add(u_val)
        return found

    resolved_replace_sids: list[str] = []
    replace_src_urls: list[str] = []
    for stok in src_node_tokens:
        snd = resolve_node(stok)
        if snd is not None and not is_group_node(snd):
            if snd.id not in resolved_replace_sids:
                resolved_replace_sids.append(snd.id)
            for su in await _collect_node_urls(snd):
                if su not in replace_src_urls:
                    replace_src_urls.append(su)
            touch_node(snd.id)

    eff_src_nids: list[str] = (
        list(resolved_replace_sids)
        if has_src_node_param
        else _as_str_list(merged_card.get("source_node_ids"))
    )

    add_src_urls: list[str] = []
    for stok in add_src_tokens:
        snd = resolve_node(stok)
        if snd is not None and not is_group_node(snd):
            if snd.id not in eff_src_nids:
                eff_src_nids.append(snd.id)
            for su in await _collect_node_urls(snd):
                if su not in add_src_urls:
                    add_src_urls.append(su)
            touch_node(snd.id)

    removed_src_nids: set[str] = set()
    removed_node_urls: set[str] = set()
    for rtok in rem_src_tokens:
        rnd = resolve_node(rtok)
        if rnd is not None and not is_group_node(rnd):
            removed_src_nids.add(rnd.id)
            removed_node_urls.update(_collect_all_node_output_urls(rnd))
            touch_node(rnd.id)
        else:
            clean_rtok = rtok.strip()
            if clean_rtok in eff_src_nids:
                removed_src_nids.add(clean_rtok)
                db_rnd = await db.get(CanvasNode, clean_rtok)
                if db_rnd is not None:
                    removed_node_urls.update(_collect_all_node_output_urls(db_rnd))

    if removed_src_nids:
        eff_src_nids = [sid for sid in eff_src_nids if sid not in removed_src_nids]

    if eff_src_nids:
        merged_card["source_node_ids"] = eff_src_nids
    elif has_src_node_param or removed_src_nids:
        merged_card["source_node_ids"] = []

    # 10) Compute final `reference_image_urls` & `avatar_url` + 6-image overflow tracking
    cur_refs = [u for u in _as_str_list(merged_card.get("reference_image_urls")) if u]
    cur_avatar = str(merged_card.get("avatar_url") or "").strip()
    has_incremental_ops = bool(
        add_ref_urls or rem_ref_urls or add_src_urls or removed_node_urls
    )
    has_direct_bind = bool(att_urls or asset_urls)

    truncated_refs = False
    removed_url_set: set[str] = set()
    refs_updated = False
    new_refs = list(cur_refs)

    if has_ref_urls_param or has_src_node_param:
        # Replace mode
        combined = list(
            dict.fromkeys(
                [
                    *replace_src_urls,
                    *explicit_ref_urls,
                    *add_src_urls,
                    *att_urls,
                    *asset_urls,
                    *add_ref_urls,
                ]
            )
        )
        explicit_keep = (
            set(explicit_ref_urls)
            | set(add_ref_urls)
            | set(att_urls)
            | set(asset_urls)
            | set(add_src_urls)
        )
        removed_url_set = (set(rem_ref_urls) | removed_node_urls) - explicit_keep
        combined = [u for u in combined if u not in removed_url_set]
        if combined or (has_ref_urls_param and raw_op.get("reference_image_urls") == []):
            new_refs = combined
            refs_updated = True
    elif has_incremental_ops or has_direct_bind:
        explicit_retain = set(add_ref_urls) | set(att_urls) | set(asset_urls) | set(add_src_urls)
        removed_url_set = (set(rem_ref_urls) | removed_node_urls) - explicit_retain
        kept_refs = [u for u in cur_refs if u not in removed_url_set]
        new_refs = list(
            dict.fromkeys(
                [*kept_refs, *add_src_urls, *att_urls, *asset_urls, *add_ref_urls]
            )
        )
        refs_updated = True

    if len(new_refs) > MAX_CARD_REF_IMAGES:
        truncated_refs = True
        new_refs = new_refs[:MAX_CARD_REF_IMAGES]

    if refs_updated:
        merged_card["reference_image_urls"] = new_refs

    # Recompute `avatar_url` cleanly
    if has_avatar_param:
        merged_card["avatar_url"] = (
            explicit_avatar_url if explicit_avatar_url else (new_refs[0] if new_refs else None)
        )
    elif refs_updated:
        if (
            not cur_avatar
            or cur_avatar in removed_url_set
            or (
                (has_ref_urls_param or has_src_node_param)
                and cur_avatar not in new_refs
            )
        ):
            merged_card["avatar_url"] = new_refs[0] if new_refs else None

    # 11) Sanitize, persist & broadcast SSE
    sanitized = sanitize_character_cards(
        [*base_cards, merged_card], max_items=MAX_CHARACTER_CARDS
    )
    saved_entry = next(
        (
            c
            for c in sanitized
            if str(c.get("name") or "").strip().lower() == clean_name.lower()
        ),
        merged_card,
    )
    if eff_src_nids or "source_node_ids" in merged_card:
        saved_entry["source_node_ids"] = list(eff_src_nids)

    card_id_val = str(saved_entry.get("id") or "")
    ref_cnt = len(list(saved_entry.get("reference_image_urls") or []))
    src_cnt = len(eff_src_nids)

    if is_folder and target_folder is not None:
        f_settings = dict(target_folder.settings or {})
        f_settings["character_cards"] = sanitized
        target_folder.settings = f_settings
        target_folder.updated_at = datetime.now(UTC)
        flag_modified(target_folder, "settings")
        sibling_cids = list(
            (
                await db.scalars(
                    select(Canvas.id).where(Canvas.folder_id == target_folder.id)
                )
            ).all()
        )
        ev_payload = {
            "scope": "folder",
            "folder_id": target_folder.id,
            "items": sanitized,
        }
        for cid in list(dict.fromkeys([deps.canvas_id, *sibling_cids])):
            deferred_sse_events.append(
                (
                    cid,
                    CanvasEvent(
                        type="canvas.character_cards.updated",
                        canvas_id=cid,
                        run_id=deps.run_id or None,
                        thread_id=deps.thread_id if cid == deps.canvas_id else None,
                        data=ev_payload,
                    ),
                )
            )
    else:
        c_settings = dict(canvas.settings or {})
        c_settings["character_cards"] = sanitized
        canvas.settings = c_settings
        flag_modified(canvas, "settings")
        deferred_sse_events.append(
            (
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={"scope": "canvas", "items": sanitized},
                ),
            )
        )

    new_changeset_entries.append(
        {
            "kind": "upsert_character_card",
            "scope": "folder" if is_folder else "canvas",
            "folder_id": (
                target_folder.id if (is_folder and target_folder is not None) else None
            ),
            "card_id": card_id_val,
            "before_card": before_card_snap,
            "before_cards": prev_cards,
        }
    )
    scope_label = "项目角色库" if is_folder else "当前画布角色库"
    dyn_note = f"，绑定源节点 {src_cnt} 个" if src_cnt and not ref_cnt else ""
    ark_note = "，已绑定方舟人像资产" if saved_entry.get("ark_asset_id") else ""
    trunc_note = (
        f"；注意：角色参考图上限为 {MAX_CARD_REF_IMAGES} 张，超出部分未写入"
        if truncated_refs
        else ""
    )
    results_lines.append(
        f"#{idx + 1} 已保存角色卡 @{clean_name} 至{scope_label}（参考图 {ref_cnt} 张{dyn_note}{ark_note}）{trunc_note}"
    )
    summary_tags.append("保存角色卡")
    return True
