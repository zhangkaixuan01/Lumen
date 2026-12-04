"""Workspace retrieval (`nodes`, `assets`, `templates`, `history`, `project`) and Skill loading tools."""

from __future__ import annotations

from typing import Literal

from pydantic_ai import RunContext
from sqlalchemy import String, cast, or_, select

from app.agents.aliases import is_group_node
from app.agents.canvas_ops import _is_template_authorized
from app.agents.context import _escape_memory_guidance_tags, search_thread_history
from app.agents.deps import AgentDeps
from app.agents.skills import get_skill_card
from app.agents.tools.common import _check_loop_breaker, emit_step
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.library import WorkflowTemplate


async def search_workspace(
    ctx: RunContext[AgentDeps],
    scope: Literal["nodes", "assets", "templates", "history", "project"],
    query: str = "",
    node_type: str | None = None,
    status: str | None = None,
    in_view: bool = False,
) -> str:
    """统一站内检索工具：
    - nodes: 在超大画布中按关键词、类型、状态或当前视野检索节点/分组，返回短别名与坐标
    - assets: 检索用户本人与团队素材库中的图片/音频/视频，返回可用于 `create_node(asset_id=...)` 的素材 ID
    - templates: 检索可用工作流模板，返回可用于 `canvas_ops([{op:"apply_template", template_id:...}])` 的模板 ID
    - history: 在当前会话的全部原始消息中检索被压缩前的早期细节
    - project: 跨画布检索所属项目（或同空间）其他画布的设定与素材（返回可复用的 asset_id）
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    reminder = _check_loop_breaker(
        deps,
        "search_workspace",
        {
            "scope": scope,
            "query": query,
            "node_type": node_type,
            "status": status,
            "in_view": in_view,
        },
        is_mutating=False,
    )
    if deps.loop_breaker_triggered and reminder:
        return reminder

    def _with_reminder(body: str) -> str:
        return f"{body}\n\n{reminder}" if reminder else body

    async with deps.op_lock:
        db = deps.db
        q = (query or "").strip().lower()

        if scope == "project":
            from app.api.deps import has_canvas_access

            canvas = await db.get(Canvas, deps.canvas_id)
            if canvas is None:
                return _with_reminder("未找到当前画布。")

            req_uid = str(deps.requester_user_id or "").strip()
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
                        )
                    ).all()
                )

            authorized_siblings: list[Canvas] = []
            for cand_canvas in candidate_canvases:
                if req_uid and await has_canvas_access(db, cand_canvas, req_uid):
                    authorized_siblings.append(cand_canvas)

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

            sib_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id.in_(sibling_ids))
                        .order_by(CanvasNode.updated_at.desc(), CanvasNode.created_at.desc())
                        .limit(500)
                    )
                ).all()
            )

            proj_hits: list[CanvasNode] = []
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
                sib_cvs = sibling_by_id.get(nd.canvas_id)
                if sib_cvs is None:
                    continue
                out = dict(nd.output or {})
                cfg = dict(nd.config or {})
                if q:
                    blob = " ".join(
                        [
                            sib_cvs.title or "",
                            nd.title or "",
                            nd.summary or "",
                            str(out.get("text") or "")[:500],
                            str(out.get("media_caption") or "")[:400],
                            str(cfg.get("prompt") or "")[:300],
                        ]
                    ).lower()
                    if not all(tok in blob for tok in q.split() if tok):
                        continue
                proj_hits.append(nd)

            proj_hits.sort(
                key=lambda item: (
                    0
                    if (
                        canvas.folder_id
                        and sibling_by_id[item.canvas_id].folder_id == canvas.folder_id
                    )
                    else 1,
                    sibling_order.get(item.canvas_id, 999),
                )
            )

            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"跨画布项目检索「{query or node_type or '全部'}」命中 {len(proj_hits)} 项",
                tool_call_id=tc_id,
            )
            if not proj_hits:
                return _with_reminder("跨画布项目检索未找到匹配的节点或素材。")

            top_hits = proj_hits[:20]
            sibling_assets = list(
                (
                    await db.scalars(
                        select(Asset)
                        .where(Asset.canvas_id.in_(sibling_ids))
                        .order_by(Asset.created_at.desc())
                    )
                ).all()
            )
            asset_by_id: dict[str, Asset] = {}
            asset_by_obj_key: dict[str, Asset] = {}
            asset_by_url: dict[str, Asset] = {}
            for ast in sibling_assets:
                if dict(ast.meta or {}).get("deleted_from_library"):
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
                raw_excerpt = (
                    str(out.get("media_caption") or "").strip()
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
                    if explicit_aid:
                        resolved_ast = asset_by_id.get(explicit_aid) or await db.get(
                            Asset, explicit_aid
                        )
                        if resolved_ast is not None and dict(resolved_ast.meta or {}).get(
                            "deleted_from_library"
                        ):
                            resolved_ast = None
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

            body = (
                f"跨画布项目检索命中 {len(proj_hits)} 项（展示前 {len(top_hits)} 项）：\n"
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
            hits: list[CanvasNode] = []
            vp = deps.viewport_rect
            for nd in all_nodes:
                if (
                    node_type
                    and nd.node_type != node_type
                    and not (node_type == "group" and is_group_node(nd))
                ):
                    continue
                if status and nd.status != status:
                    continue
                if in_view and vp:
                    vx1, vy1 = float(vp.get("x", -1e9)), float(vp.get("y", -1e9))
                    vx2, vy2 = vx1 + float(vp.get("w", 1400)), vy1 + float(vp.get("h", 900))
                    nx1, ny1 = float(nd.position_x), float(nd.position_y)
                    nx2, ny2 = nx1 + float(nd.width or 280), ny1 + float(nd.height or 260)
                    if not (nx2 >= vx1 and nx1 <= vx2 and ny2 >= vy1 and ny1 <= vy2):
                        continue
                if q:
                    out = dict(nd.output or {})
                    cfg = dict(nd.config or {})
                    blob = " ".join(
                        [
                            nd.title or "",
                            nd.summary or "",
                            str(out.get("text") or "")[:300],
                            str(out.get("media_caption") or "")[:300],
                            str(cfg.get("prompt") or "")[:200],
                        ]
                    ).lower()
                    if not all(tok in blob for tok in q.split() if tok):
                        continue
                hits.append(nd)
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"在画布检索「{query or node_type or '全部'}」命中 {len(hits)} 项",
                node_ids=[h.id for h in hits[:5]],
                tool_call_id=tc_id,
            )
            if not hits:
                return _with_reminder("画布中未找到匹配节点。")
            lines = [
                f"- {deps.aliases.alias_of(h.id)} "
                f"({'group' if is_group_node(h) else h.node_type}, {h.status}, "
                f"坐标:({int(h.position_x)},{int(h.position_y)}))「{h.title}」: {(h.summary or '')[:100]}"
                for h in hits[:25]
            ]
            return _with_reminder(
                f"画布检索命中 {len(hits)} 项（展示前 {min(25, len(hits))} 项）：\n"
                + "\n".join(lines)
            )

        if scope == "assets":
            canvas = await db.get(Canvas, deps.canvas_id)
            where_clauses = [Asset.canvas_id == deps.canvas_id]
            if deps.requester_user_id:
                where_clauses.append(cast(Asset.meta, String).contains(deps.requester_user_id))
            if canvas is not None and canvas.space_type == "team":
                where_clauses.append(cast(Asset.meta, String).contains("team"))
            stmt = (
                select(Asset)
                .where(or_(*where_clauses))
                .order_by(Asset.created_at.desc())
                .limit(300)
            )
            if node_type:
                stmt = stmt.where(Asset.media_type == node_type)
            all_assets = list((await db.scalars(stmt)).all())
            matched_assets: list[Asset] = []
            for a in all_assets:
                meta = dict(a.meta or {})
                if meta.get("deleted_from_library"):
                    continue
                owner = meta.get("user_id")
                visible = bool(
                    (deps.requester_user_id and owner == deps.requester_user_id)
                    or (a.canvas_id and a.canvas_id == deps.canvas_id)
                    or (
                        canvas is not None
                        and canvas.space_type == "team"
                        and meta.get("space_type") == "team"
                        and bool(meta.get("saved"))
                    )
                )
                if not visible:
                    continue
                if q:
                    blob = (
                        f"{meta.get('title', '')} {meta.get('filename', '')} "
                        f"{meta.get('tags', '')} {a.media_type}"
                    ).lower()
                    if not all(tok in blob for tok in q.split() if tok):
                        continue
                matched_assets.append(a)
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"检索素材库「{query or '全部'}」命中 {len(matched_assets)} 项",
                tool_call_id=tc_id,
            )
            if not matched_assets:
                return _with_reminder("素材库中未找到匹配素材。")
            lines = [
                f"- asset_id={a.id} ({a.media_type}) "
                f"「{(a.meta or {}).get('title') or (a.meta or {}).get('filename') or a.id}」"
                for a in matched_assets[:15]
            ]
            return _with_reminder(
                "素材库检索结果（可用 create_node(asset_id=...) 放到画布上）：\n" + "\n".join(lines)
            )

        if scope == "templates":
            from app.api.v1.teams import get_user_accessible_team_ids

            canvas = await db.get(Canvas, deps.canvas_id)
            accessible_tids = await get_user_accessible_team_ids(db, deps.requester_user_id)
            all_tpls = list(
                (
                    await db.scalars(
                        select(WorkflowTemplate)
                        .order_by(WorkflowTemplate.created_at.desc())
                        .limit(100)
                    )
                ).all()
            )
            matched_tpls: list[WorkflowTemplate] = []
            for t in all_tpls:
                if canvas is not None and not _is_template_authorized(
                    t,
                    canvas=canvas,
                    requester_user_id=deps.requester_user_id,
                    accessible_team_ids=accessible_tids,
                ):
                    continue
                if q:
                    blob = f"{t.name} {t.description}".lower()
                    if not all(tok in blob for tok in q.split() if tok):
                        continue
                matched_tpls.append(t)
            await emit_step(
                deps,
                tool="search_workspace",
                summary=f"检索工作流模板「{query or '全部'}」命中 {len(matched_tpls)} 项",
                tool_call_id=tc_id,
            )
            if not matched_tpls:
                return _with_reminder("未找到匹配的工作流模板。")
            lines = [
                f"- template_id={t.id} 「{t.name}」: {(t.description or '')[:100]}"
                for t in matched_tpls[:15]
            ]
            return _with_reminder(
                "可用工作流模板（可用 canvas_ops([{op:'apply_template', template_id:...}]) 套用）：\n"
                + "\n".join(lines)
            )

        hist_hits = await search_thread_history(db, deps.thread_id, query, limit=8)
        await emit_step(
            deps,
            tool="search_workspace",
            summary=f"检索历史记忆「{query}」命中 {len(hist_hits)} 条",
            tool_call_id=tc_id,
        )
        if not hist_hits:
            return _with_reminder(f"历史对话中未找到与「{query}」相关的记录。")
        lines = [f"- [{h['time']} {h['role']}]: {h['content']}" for h in hist_hits]
        return _with_reminder("历史原始对话检索结果：\n" + "\n".join(lines))


async def load_skill(
    ctx: RunContext[AgentDeps],
    name: Literal["image_edit", "video_motion", "audio_voice", "storyboard", "layout"],
) -> str:
    """按需加载专业参数规范卡：image_edit | video_motion | audio_voice | storyboard | layout。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    reminder = _check_loop_breaker(deps, "load_skill", {"name": name}, is_mutating=False)
    if deps.loop_breaker_triggered and reminder:
        return reminder
    card = get_skill_card(name)
    await emit_step(
        deps,
        tool="load_skill",
        summary=f"加载技能规范「{name}」",
        tool_call_id=tc_id,
    )
    return f"{card}\n\n{reminder}" if reminder else card
