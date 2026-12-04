"""Single-transaction batch executor for the 21 validated Canvas Agent operations."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.deps import AgentDeps
from app.agents.ops.serializers import (
    MODALITY_BADGES,
    VALID_GROUP_COLORS,
    VALID_MODALITIES,
    _as_str_list,
    _check_node_writable,
    _edge_snapshot,
    _is_asset_authorized,
    _is_template_authorized,
    _node_has_content,
    _node_snapshot,
    _safe_float,
    _safe_int,
    _safe_publish,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.ops.spatial import (
    DEFAULT_NODE_H,
    DEFAULT_NODE_W,
    GROUP_PAD_TOP,
    GROUP_PAD_X,
    _compute_semantic_position,
    _estimate_node_dimensions,
    _find_containing_group,
    _recompute_group_bounds,
    apply_auto_layout,
)
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate


async def execute_canvas_ops_batch(
    *,
    deps: AgentDeps,
    ops: list[dict[str, Any]],
    tool_call_id: str | None = None,
) -> dict[str, Any]:
    """Validate & execute a batch of canvas operations in ONE DB transaction + consolidated SSE patch."""
    if tool_call_id and tool_call_id in deps.executed_tool_calls:
        cached_txt = deps.executed_tool_calls[tool_call_id]
        return {
            "ok": True,
            "idempotent_replay": True,
            "summary": "画布操作（幂等重放）",
            "node_ids": [],
            "cursor_pos": None,
            "results_text": cached_txt,
        }

    db = deps.db
    canvas = await db.scalar(
        select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
    )
    if canvas is None:
        return {"ok": False, "error": "画布不存在"}

    all_nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(CanvasNode.canvas_id == deps.canvas_id)
                .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    all_edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(CanvasEdge.canvas_id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )

    by_id: dict[str, CanvasNode] = {n.id: n for n in all_nodes}
    edge_by_id: dict[str, CanvasEdge] = {e.id: e for e in all_edges}
    for nd in all_nodes:
        deps.aliases.register_node(nd)
    alias_snap = deps.aliases.snapshot()

    upserted_nodes: dict[str, CanvasNode] = {}
    upserted_edges: dict[str, CanvasEdge] = {}
    removed_node_ids: set[str] = set()
    removed_edge_ids: set[str] = set()
    touched_node_ids: list[str] = []
    results_lines: list[str] = []
    new_confirmations: list[dict[str, Any]] = []
    new_changeset_entries: list[dict[str, Any]] = []
    recorded_group_snapshots: set[str] = set()
    summary_tags: list[str] = []
    renamed_canvas_title: str | None = None
    deferred_sse_events: list[tuple[str, CanvasEvent]] = []

    def _touch(nid: str) -> None:
        if nid not in touched_node_ids:
            touched_node_ids.append(nid)

    def _resolve_node(token: str | None) -> CanvasNode | None:
        nid = deps.aliases.resolve(token)
        if not nid or nid in removed_node_ids:
            return None
        return by_id.get(nid)

    def _record_group_before_once(grp: CanvasNode) -> None:
        if grp.id not in recorded_group_snapshots:
            recorded_group_snapshots.add(grp.id)
            new_changeset_entries.append(
                {
                    "kind": "update_group",
                    "node_id": grp.id,
                    "title": grp.title,
                    "before": _node_snapshot(grp),
                }
            )

    try:
        for idx, raw_op in enumerate((ops or [])[:40]):
            if not isinstance(raw_op, dict):
                results_lines.append(f"#{idx + 1} 失败: 操作必须是对象")
                continue
            op_name = str(raw_op.get("op") or raw_op.get("type") or "").strip().lower()

            if op_name == "create_node":
                modality = (
                    str(raw_op.get("node_type") or raw_op.get("modality") or "text")
                    .strip()
                    .lower()
                )
                if modality not in VALID_MODALITIES:
                    results_lines.append(f"#{idx + 1} create_node 失败: 不支持的节点类型 {modality}")
                    continue
                ref = str(raw_op.get("ref") or "").strip() or None
                title = str(raw_op.get("title") or "").strip()[:200] or {
                    "text": "文本",
                    "image": "图片",
                    "video": "视频",
                    "audio": "音频",
                }[modality]
                placement = str(raw_op.get("placement") or "").strip().lower() or None
                anchor_tok = (
                    raw_op.get("anchor") or raw_op.get("anchor_ref") or raw_op.get("group")
                )
                anchor_nd = _resolve_node(str(anchor_tok)) if anchor_tok else None

                badge = MODALITY_BADGES[modality]
                prompt_str = str(raw_op.get("prompt") or "").strip()
                text_str = str(raw_op.get("text") or raw_op.get("content") or "").strip()
                raw_params = raw_op.get("params")
                params_dict = dict(raw_params) if isinstance(raw_params, dict) else {}
                model_str = str(raw_op.get("model") or "").strip() or None
                card_color = raw_op.get("card_color") or raw_op.get("color")
                pin_color = raw_op.get("pin_color")
                est_w, est_h = _estimate_node_dimensions(modality, params_dict, text_str)

                active_nodes_now = [n for n in all_nodes if n.id not in removed_node_ids]
                px, py = _compute_semantic_position(
                    placement=placement,
                    anchor_node=anchor_nd,
                    nodes=active_nodes_now,
                    selected_ids=deps.selected_node_ids,
                    point_anchor=deps.point_anchor,
                    viewport_rect=deps.viewport_rect,
                    node_w=est_w,
                    node_h=est_h,
                )

                cfg: dict[str, Any] = {
                    "prompt": prompt_str,
                    "params": params_dict,
                    "model": model_str,
                    "locked": False,
                    "card_color": str(card_color) if card_color else None,
                    "agent_name": badge["name"],
                    "agent_color": badge["color"],
                    "agent_role": badge["role_label"],
                }
                if pin_color:
                    cfg["pin_color"] = str(pin_color)
                    cfg["pin_colors"] = [str(pin_color)]

                out: dict[str, Any] = {}
                status_val = "idle"
                summary_val = ""
                version_val = 1

                att_idx = raw_op.get("attachment_index")
                if att_idx is not None:
                    try:
                        att = deps.attachments[int(att_idx)]
                        att_url = str(att.get("url") or att.get("public_url") or "").strip()
                        if att_url:
                            out = {
                                "url": att_url,
                                "thumbnail_url": att.get("thumbnail_url") or att_url,
                                "mime_type": att.get("mime_type") or "image/png",
                                "active_version": 1,
                                "versions": [
                                    {
                                        "version": 1,
                                        "url": att_url,
                                        "prompt": title,
                                        "created_at": datetime.now(UTC).isoformat(),
                                    }
                                ],
                            }
                            status_val = "done"
                            summary_val = f"来自附件: {title}"
                    except (ValueError, IndexError, TypeError):
                        pass

                asset_id = str(raw_op.get("asset_id") or "").strip()
                if asset_id and not out:
                    from app.api.deps import has_canvas_access

                    ast = await db.get(Asset, asset_id)
                    ast_canvas = (
                        await db.get(Canvas, ast.canvas_id)
                        if (ast is not None and ast.canvas_id and ast.canvas_id != canvas.id)
                        else None
                    )
                    authorized_cids: set[str] = set()
                    if (
                        ast_canvas is not None
                        and deps.requester_user_id
                        and await has_canvas_access(db, ast_canvas, deps.requester_user_id)
                    ):
                        authorized_cids.add(ast_canvas.id)
                    if ast is None or not _is_asset_authorized(
                        ast,
                        canvas=canvas,
                        requester_user_id=deps.requester_user_id,
                        asset_canvas=ast_canvas,
                        authorized_canvas_ids=authorized_cids,
                    ):
                        results_lines.append(
                            f"#{idx + 1} create_node 失败: 素材不存在或无权访问 ({asset_id})"
                        )
                        continue
                    ast_meta = dict(ast.meta or {})
                    ast_text = str(ast_meta.get("text") or "").strip()
                    ast_url = ast.public_url if not ast.public_url.startswith("node://") else ""
                    out = {
                        "url": ast_url,
                        "thumbnail_url": ast.thumbnail_url or ast.public_url,
                        "asset_id": ast.id,
                        "object_key": ast.object_key,
                        "mime_type": ast.mime_type,
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "url": ast_url,
                                **({"text": ast_text} if ast_text else {}),
                                "prompt": title,
                                "created_at": datetime.now(UTC).isoformat(),
                            }
                        ],
                    }
                    if ast_text:
                        out["text"] = ast_text
                    status_val = "done"
                    summary_val = ast_text[:110] if ast_text else f"素材库引用: {title}"

                if modality == "text" and text_str and not out:
                    out = {
                        "text": text_str,
                        "mime_type": "text/markdown",
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "text": text_str,
                                "prompt": prompt_str or title,
                                "created_at": datetime.now(UTC).isoformat(),
                            }
                        ],
                    }
                    status_val = "done"
                    summary_val = text_str.replace("\n", " ")[:110]

                new_node = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type=modality,
                    title=title,
                    status=status_val,
                    execution_mode="agent",
                    position_x=px,
                    position_y=py,
                    width=est_w,
                    height=est_h,
                    config=cfg,
                    output=out,
                    summary=summary_val,
                    version=version_val,
                )
                db.add(new_node)
                await db.flush()
                all_nodes.append(new_node)
                by_id[new_node.id] = new_node
                alias = deps.aliases.register_node(new_node, ref=ref)
                upserted_nodes[new_node.id] = new_node
                _touch(new_node.id)

                if placement == "in_group" and anchor_nd is not None and is_group_node(anchor_nd):
                    _record_group_before_once(anchor_nd)
                    gcfg = dict(anchor_nd.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if new_node.id not in mids:
                        mids.append(new_node.id)
                        gcfg["member_node_ids"] = mids
                        anchor_nd.config = gcfg
                        flag_modified(anchor_nd, "config")
                        _recompute_group_bounds(anchor_nd, by_id)
                        upserted_nodes[anchor_nd.id] = anchor_nd

                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": new_node.id, "title": new_node.title}
                )
                results_lines.append(
                    f"#{idx + 1} 已创建 {modality} 节点 {alias}「{title}」@({int(px)},{int(py)})"
                )
                summary_tags.append(f"新建{title[:10]}")

            elif op_name == "update_node":
                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target):
                    results_lines.append(f"#{idx + 1} update_node 失败: 未找到目标节点")
                    continue
                err = await _check_node_writable(target, deps)
                if err:
                    results_lines.append(f"#{idx + 1} update_node 拒绝: {err}")
                    continue

                before = _node_snapshot(target)
                if raw_op.get("title") is not None:
                    target.title = str(raw_op["title"]).strip()[:200] or target.title

                cfg = dict(target.config or {})
                if raw_op.get("prompt") is not None:
                    cfg["prompt"] = str(raw_op["prompt"])
                if raw_op.get("model") is not None:
                    cfg["model"] = str(raw_op["model"]) or None
                if isinstance(raw_op.get("params"), dict):
                    cfg["params"] = {**dict(cfg.get("params") or {}), **dict(raw_op["params"])}
                if "card_color" in raw_op or "color" in raw_op:
                    cfg["card_color"] = raw_op.get("card_color") or raw_op.get("color")
                target.config = cfg
                flag_modified(target, "config")

                new_text = (
                    raw_op.get("text")
                    if raw_op.get("text") is not None
                    else raw_op.get("content")
                )
                if new_text is not None and target.node_type == "text":
                    new_text_str = str(new_text)
                    out = dict(target.output or {})
                    prev_versions = list(out.get("versions") or [])
                    has_prior_text = bool(prev_versions or out.get("text") or out.get("url"))
                    next_ver = (
                        max(
                            int(target.version or 0) if has_prior_text else 0,
                            *(int(v.get("version") or 0) for v in prev_versions),
                            0,
                        )
                        + 1
                    )
                    prev_versions.append(
                        {
                            "version": next_ver,
                            "text": new_text_str,
                            "prompt": str(cfg.get("prompt") or target.title),
                            "created_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    out.update(
                        {
                            "text": new_text_str,
                            "active_version": next_ver,
                            "versions": prev_versions,
                            "error": None,
                        }
                    )
                    target.output = out
                    target.version = next_ver
                    target.status = "done"
                    target.summary = new_text_str.replace("\n", " ")[:110]
                    flag_modified(target, "output")

                deps.aliases.register_node(target)
                upserted_nodes[target.id] = target
                _touch(target.id)
                new_changeset_entries.append(
                    {
                        "kind": "update_node",
                        "node_id": target.id,
                        "title": target.title,
                        "before": before,
                    }
                )
                al_t = deps.aliases.alias_of(target.id)
                results_lines.append(
                    f"#{idx + 1} 已更新节点 {al_t}「{target.title}」(v{target.version})"
                )
                summary_tags.append("更新节点")

            elif op_name == "duplicate_node":
                src = _resolve_node(str(raw_op.get("target") or ""))
                if src is None or is_group_node(src):
                    results_lines.append(f"#{idx + 1} duplicate_node 失败: 未找到目标节点")
                    continue
                ref = str(raw_op.get("ref") or "").strip() or None
                px, py = _compute_semantic_position(
                    placement=str(raw_op.get("placement") or "right_of"),
                    anchor_node=src,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=deps.selected_node_ids,
                    point_anchor=deps.point_anchor,
                    viewport_rect=deps.viewport_rect,
                )
                dup_cfg = {**dict(src.config or {}), "locked": False}
                dup = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type=src.node_type,
                    title=str(raw_op.get("title") or f"{src.title} 副本")[:200],
                    status="done" if src.status == "done" else "idle",
                    execution_mode=src.execution_mode,
                    position_x=px,
                    position_y=py,
                    width=src.width,
                    height=src.height,
                    config=dup_cfg,
                    output=dict(src.output or {}),
                    summary=src.summary,
                    version=src.version,
                )
                db.add(dup)
                await db.flush()
                all_nodes.append(dup)
                by_id[dup.id] = dup
                alias = deps.aliases.register_node(dup, ref=ref)
                upserted_nodes[dup.id] = dup
                _touch(dup.id)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": dup.id, "title": dup.title}
                )
                results_lines.append(f"#{idx + 1} 已复制节点为 {alias}「{dup.title}」")
                summary_tags.append("复制节点")

            elif op_name == "move_nodes":
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                seen_mv: set[str] = set()
                valid_targets: list[CanvasNode] = []
                for t in raw_targets:
                    nd = _resolve_node(t)
                    if nd is not None and nd.id not in seen_mv:
                        seen_mv.add(nd.id)
                        valid_targets.append(nd)
                if not valid_targets:
                    results_lines.append(f"#{idx + 1} move_nodes 失败: 未找到目标节点")
                    continue
                placement = str(raw_op.get("placement") or "").strip().lower() or None
                anchor_tok = raw_op.get("anchor") or raw_op.get("anchor_ref")
                anchor_nd = _resolve_node(str(anchor_tok)) if anchor_tok else None
                dx = _safe_float(raw_op.get("dx"), 0.0)
                dy = _safe_float(raw_op.get("dy"), 0.0)

                moved_count = 0
                affected_groups: set[str] = set()
                for t_idx, nd in enumerate(valid_targets):
                    err = await _check_node_writable(nd, deps)
                    if err:
                        results_lines.append(f"#{idx + 1} move_nodes 跳过: {err}")
                        continue
                    old_x, old_y = nd.position_x, nd.position_y
                    before = _node_snapshot(nd)
                    if placement:
                        nx, ny = _compute_semantic_position(
                            placement=placement,
                            anchor_node=anchor_nd if t_idx == 0 else valid_targets[t_idx - 1],
                            nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                            selected_ids=deps.selected_node_ids,
                            point_anchor=deps.point_anchor,
                            viewport_rect=deps.viewport_rect,
                        )
                        nd.position_x, nd.position_y = nx, ny
                    else:
                        nd.position_x = round(nd.position_x + dx, 1)
                        nd.position_y = round(nd.position_y + dy, 1)

                    step_dx = nd.position_x - old_x
                    step_dy = nd.position_y - old_y
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)
                    moved_count += 1
                    new_changeset_entries.append(
                        {"kind": "move_node", "node_id": nd.id, "title": nd.title, "before": before}
                    )

                    if is_group_node(nd):
                        for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                            mnd = by_id.get(mid)
                            if mnd and mnd.id not in removed_node_ids and mnd.id not in seen_mv:
                                if await _check_node_writable(mnd, deps) is None:
                                    mbefore = _node_snapshot(mnd)
                                    mnd.position_x = round(mnd.position_x + step_dx, 1)
                                    mnd.position_y = round(mnd.position_y + step_dy, 1)
                                    upserted_nodes[mnd.id] = mnd
                                    new_changeset_entries.append(
                                        {
                                            "kind": "move_node",
                                            "node_id": mnd.id,
                                            "title": mnd.title,
                                            "before": mbefore,
                                        }
                                    )
                    else:
                        grp = _find_containing_group(nd.id, all_nodes, removed_node_ids)
                        if grp is not None:
                            affected_groups.add(grp.id)

                for gid in affected_groups:
                    grp = by_id.get(gid)
                    if grp is not None and grp.id not in removed_node_ids:
                        _record_group_before_once(grp)
                        _recompute_group_bounds(grp, by_id)
                        upserted_nodes[grp.id] = grp
                results_lines.append(f"#{idx + 1} 已移动 {moved_count} 个节点")
                summary_tags.append("移动节点")

            elif op_name == "delete_nodes":
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                delete_members = bool(raw_op.get("delete_members", False))
                immediate_nodes: list[CanvasNode] = []
                confirm_nodes: list[CanvasNode] = []
                seen_del: set[str] = set()

                for tok in raw_targets:
                    nd = _resolve_node(tok)
                    if nd is None or nd.id in seen_del:
                        continue
                    err = await _check_node_writable(nd, deps)
                    if err:
                        results_lines.append(f"#{idx + 1} delete_nodes 拒绝: {err}")
                        continue
                    if is_group_node(nd):
                        seen_del.add(nd.id)
                        immediate_nodes.append(nd)
                        if delete_members:
                            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                                mnd = by_id.get(mid)
                                if mnd is None or mnd.id in seen_del or mnd.id in removed_node_ids:
                                    continue
                                merr = await _check_node_writable(mnd, deps)
                                if merr:
                                    results_lines.append(f"#{idx + 1} 跳过成员删除: {merr}")
                                    continue
                                seen_del.add(mnd.id)
                                if _node_has_content(mnd):
                                    confirm_nodes.append(mnd)
                                else:
                                    immediate_nodes.append(mnd)
                    else:
                        seen_del.add(nd.id)
                        if _node_has_content(nd):
                            confirm_nodes.append(nd)
                        else:
                            immediate_nodes.append(nd)

                affected_groups_del: set[str] = set()
                for nd in immediate_nodes:
                    attached_edges = [
                        e
                        for e in all_edges
                        if e.id not in removed_edge_ids
                        and (e.source_node_id == nd.id or e.target_node_id == nd.id)
                    ]
                    new_changeset_entries.append(
                        {
                            "kind": "delete_group" if is_group_node(nd) else "delete_node",
                            "node_id": nd.id,
                            "title": nd.title,
                            "before": _node_snapshot(nd),
                            "before_edges": [_edge_snapshot(e) for e in attached_edges],
                        }
                    )
                    for e in attached_edges:
                        removed_edge_ids.add(e.id)
                        upserted_edges.pop(e.id, None)
                        await db.delete(e)
                    grp = _find_containing_group(nd.id, all_nodes, removed_node_ids)
                    if grp is not None and grp.id not in seen_del and grp.id not in removed_node_ids:
                        _record_group_before_once(grp)
                        gcfg = dict(grp.config or {})
                        gcfg["member_node_ids"] = [
                            m for m in list(gcfg.get("member_node_ids") or []) if m != nd.id
                        ]
                        grp.config = gcfg
                        flag_modified(grp, "config")
                        affected_groups_del.add(grp.id)
                    removed_node_ids.add(nd.id)
                    upserted_nodes.pop(nd.id, None)
                    await db.delete(nd)

                for gid in affected_groups_del:
                    grp = by_id.get(gid)
                    if grp is not None and grp.id not in removed_node_ids:
                        _recompute_group_bounds(grp, by_id)
                        upserted_nodes[grp.id] = grp

                if immediate_nodes:
                    results_lines.append(
                        f"#{idx + 1} 已直接删除 {len(immediate_nodes)} 个空节点/空分组"
                    )
                    summary_tags.append("删除空节点")

                if confirm_nodes:
                    req_id = generate_id("cfm")
                    titles = [c.title or c.node_type for c in confirm_nodes]
                    c_ids = [c.id for c in confirm_nodes]
                    joined_titles = "、".join(titles)
                    confirm_item = {
                        "run_id": deps.run_id,
                        "thread_id": deps.thread_id,
                        "request_id": req_id,
                        "kind": "delete_nodes",
                        "node_ids": c_ids,
                        "titles": titles,
                        "message": f"Agent 请求删除 {len(confirm_nodes)} 个包含内容的节点：{joined_titles}",
                        "status": "pending",
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    new_confirmations.append(confirm_item)
                    results_lines.append(
                        f"#{idx + 1} 已向用户弹出删除确认卡片"
                        f"（{len(confirm_nodes)} 个有内容节点：{joined_titles}），用户点击确认后会自动删除"
                    )
                    summary_tags.append("发起删除确认")

            elif op_name == "connect":
                src = _resolve_node(str(raw_op.get("source") or ""))
                dst = _resolve_node(str(raw_op.get("target") or ""))
                if src is None or dst is None or is_group_node(src) or is_group_node(dst):
                    results_lines.append(f"#{idx + 1} connect 失败: 源或目标节点不存在或为分组")
                    continue
                if src.id == dst.id:
                    results_lines.append(f"#{idx + 1} connect 失败: 禁止节点自环连线")
                    continue
                dup_edge = next(
                    (
                        e
                        for e in all_edges
                        if e.id not in removed_edge_ids
                        and e.source_node_id == src.id
                        and e.target_node_id == dst.id
                    ),
                    None,
                )
                if dup_edge is not None:
                    results_lines.append(f"#{idx + 1} 连线已存在，跳过重复连接")
                    continue
                edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=deps.canvas_id,
                    source_node_id=src.id,
                    target_node_id=dst.id,
                )
                db.add(edge)
                await db.flush()
                all_edges.append(edge)
                edge_by_id[edge.id] = edge
                upserted_edges[edge.id] = edge
                _touch(src.id)
                _touch(dst.id)
                new_changeset_entries.append({"kind": "create_edge", "edge_id": edge.id})
                results_lines.append(
                    f"#{idx + 1} 已连接 {deps.aliases.alias_of(src.id)} -> {deps.aliases.alias_of(dst.id)}"
                )
                summary_tags.append("连线")

            elif op_name == "disconnect":
                eid = str(raw_op.get("edge_id") or "").strip()
                target_edge: CanvasEdge | None = edge_by_id.get(eid) if eid else None
                if target_edge is None:
                    src = _resolve_node(str(raw_op.get("source") or ""))
                    dst = _resolve_node(str(raw_op.get("target") or ""))
                    if src and dst:
                        target_edge = next(
                            (
                                e
                                for e in all_edges
                                if e.id not in removed_edge_ids
                                and e.source_node_id == src.id
                                and e.target_node_id == dst.id
                            ),
                            None,
                        )
                if target_edge is None or target_edge.id in removed_edge_ids:
                    results_lines.append(f"#{idx + 1} disconnect 失败: 未找到对应连线")
                    continue
                new_changeset_entries.append(
                    {"kind": "delete_edge", "before": _edge_snapshot(target_edge)}
                )
                removed_edge_ids.add(target_edge.id)
                upserted_edges.pop(target_edge.id, None)
                await db.delete(target_edge)
                results_lines.append(f"#{idx + 1} 已断开连线")
                summary_tags.append("断线")

            elif op_name == "group":
                raw_members = _as_str_list(
                    raw_op.get("members") if "members" in raw_op else raw_op.get("targets")
                )
                already_grouped: set[str] = set()
                for nd in all_nodes:
                    if nd.id not in removed_node_ids and is_group_node(nd):
                        already_grouped.update(
                            list(dict(nd.config or {}).get("member_node_ids") or [])
                        )

                member_nodes: list[CanvasNode] = []
                for tok in raw_members:
                    nd = _resolve_node(tok)
                    if nd is None or is_group_node(nd):
                        continue
                    if nd.id in already_grouped:
                        results_lines.append(f"#{idx + 1} 跳过已在其他组内的节点「{nd.title}」")
                        continue
                    if nd not in member_nodes:
                        member_nodes.append(nd)
                if not member_nodes:
                    results_lines.append(
                        f"#{idx + 1} group 失败: 没有可编入新组的有效节点（分组不可嵌套）"
                    )
                    continue

                ref = str(raw_op.get("ref") or "").strip() or None
                g_title = str(raw_op.get("title") or "新建组").strip()[:120]
                g_color = str(raw_op.get("color") or "slate").strip().lower()
                if g_color not in VALID_GROUP_COLORS:
                    g_color = "slate"

                grp = CanvasNode(
                    id=generate_id("nod_grp"),
                    canvas_id=deps.canvas_id,
                    node_type="text",
                    title=g_title,
                    status="idle",
                    execution_mode="agent",
                    position_x=0.0,
                    position_y=0.0,
                    width=420.0,
                    height=320.0,
                    config={
                        "is_group": True,
                        "group_color": g_color,
                        "member_node_ids": [m.id for m in member_nodes],
                    },
                )
                _recompute_group_bounds(grp, by_id)
                db.add(grp)
                await db.flush()
                all_nodes.append(grp)
                by_id[grp.id] = grp
                alias = deps.aliases.register_node(grp, ref=ref)
                upserted_nodes[grp.id] = grp
                _touch(grp.id)
                new_changeset_entries.append(
                    {"kind": "create_group", "node_id": grp.id, "title": g_title}
                )
                results_lines.append(
                    f"#{idx + 1} 已创建分组 {alias}「{g_title}」（含 {len(member_nodes)} 个节点）"
                )
                summary_tags.append("打组")

            elif op_name == "ungroup":
                grp = _resolve_node(str(raw_op.get("target") or ""))
                if grp is None or not is_group_node(grp):
                    results_lines.append(f"#{idx + 1} ungroup 失败: 未找到目标分组")
                    continue
                err = await _check_node_writable(grp, deps)
                if err:
                    results_lines.append(f"#{idx + 1} ungroup 拒绝: {err}")
                    continue
                new_changeset_entries.append(
                    {
                        "kind": "delete_group",
                        "node_id": grp.id,
                        "title": grp.title,
                        "before": _node_snapshot(grp),
                    }
                )
                removed_node_ids.add(grp.id)
                upserted_nodes.pop(grp.id, None)
                await db.delete(grp)
                results_lines.append(f"#{idx + 1} 已解组「{grp.title}」（成员节点已保留）")
                summary_tags.append("解组")

            elif op_name == "update_group":
                grp = _resolve_node(str(raw_op.get("target") or ""))
                if grp is None or not is_group_node(grp):
                    results_lines.append(f"#{idx + 1} update_group 失败: 未找到目标分组")
                    continue
                err = await _check_node_writable(grp, deps)
                if err:
                    results_lines.append(f"#{idx + 1} update_group 拒绝: {err}")
                    continue
                _record_group_before_once(grp)
                gcfg = dict(grp.config or {})
                members = [
                    m for m in list(gcfg.get("member_node_ids") or []) if m not in removed_node_ids
                ]
                if raw_op.get("title") is not None:
                    grp.title = str(raw_op["title"]).strip()[:120]
                if raw_op.get("color") is not None and str(raw_op["color"]) in VALID_GROUP_COLORS:
                    gcfg["group_color"] = str(raw_op["color"])

                other_grouped: set[str] = set()
                for nd in all_nodes:
                    if nd.id not in removed_node_ids and nd.id != grp.id and is_group_node(nd):
                        other_grouped.update(
                            list(dict(nd.config or {}).get("member_node_ids") or [])
                        )

                for tok in _as_str_list(raw_op.get("add_members")):
                    m = _resolve_node(tok)
                    if m and not is_group_node(m) and m.id not in members and m.id not in other_grouped:
                        members.append(m.id)
                rm_ids = {
                    nid
                    for tok in _as_str_list(raw_op.get("remove_members"))
                    if (nid := deps.aliases.resolve(tok))
                }
                if rm_ids:
                    members = [m for m in members if m not in rm_ids]
                gcfg["member_node_ids"] = members
                grp.config = gcfg
                flag_modified(grp, "config")
                _recompute_group_bounds(grp, by_id)
                deps.aliases.register_node(grp)
                upserted_nodes[grp.id] = grp
                _touch(grp.id)
                results_lines.append(
                    f"#{idx + 1} 已更新分组「{grp.title}」（现含 {len(members)} 个节点）"
                )
                summary_tags.append("更新分组")

            elif op_name == "auto_layout":
                mode = str(raw_op.get("mode") or "flow").strip().lower()
                grp_tok = raw_op.get("group")
                raw_targets = _as_str_list(raw_op.get("targets"))
                target_nodes: list[CanvasNode] = []
                seen_lt: set[str] = set()
                origin_x, origin_y = 180.0, 180.0
                grp: CanvasNode | None = None

                if grp_tok:
                    grp = _resolve_node(str(grp_tok))
                    if grp and is_group_node(grp):
                        mids = list(dict(grp.config or {}).get("member_node_ids") or [])
                        for m in mids:
                            if (
                                m in by_id
                                and m not in removed_node_ids
                                and m not in seen_lt
                                and not is_group_node(by_id[m])
                            ):
                                seen_lt.add(m)
                                target_nodes.append(by_id[m])
                        origin_x = grp.position_x + GROUP_PAD_X
                        origin_y = grp.position_y + GROUP_PAD_TOP
                elif raw_targets:
                    for tok in raw_targets:
                        nd = _resolve_node(tok)
                        if nd and not is_group_node(nd) and nd.id not in seen_lt:
                            seen_lt.add(nd.id)
                            target_nodes.append(nd)
                    if target_nodes:
                        origin_x = min(n.position_x for n in target_nodes)
                        origin_y = min(n.position_y for n in target_nodes)
                else:
                    for n in all_nodes:
                        if (
                            n.id not in removed_node_ids
                            and not is_group_node(n)
                            and n.id not in seen_lt
                        ):
                            seen_lt.add(n.id)
                            target_nodes.append(n)
                    if target_nodes:
                        origin_x = min(n.position_x for n in target_nodes)
                        origin_y = min(n.position_y for n in target_nodes)

                movable: list[CanvasNode] = []
                for nd in target_nodes:
                    if await _check_node_writable(nd, deps) is None:
                        movable.append(nd)

                if not movable:
                    results_lines.append(f"#{idx + 1} auto_layout 跳过: 无可排版的未锁定节点")
                    continue

                m_set = {n.id for n in movable}
                affected_group_ids = {
                    g.id
                    for g in all_nodes
                    if g.id not in removed_node_ids
                    and is_group_node(g)
                    and (set(dict(g.config or {}).get("member_node_ids") or []) & m_set)
                }
                layout_obstacles: list[CanvasNode] = [
                    n
                    for n in all_nodes
                    if n.id not in removed_node_ids
                    and n.id not in m_set
                    and n.id not in affected_group_ids
                ]
                layout_grp_id = grp.id if (grp_tok and grp and is_group_node(grp)) else None

                before_positions = apply_auto_layout(
                    mode=mode,
                    movable=movable,
                    all_edges=all_edges,
                    removed_edge_ids=removed_edge_ids,
                    by_id=by_id,
                    origin_x=origin_x,
                    origin_y=origin_y,
                    layout_obstacles=layout_obstacles,
                    layout_grp_id=layout_grp_id,
                )
                for nd in movable:
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)

                for g in all_nodes:
                    if g.id not in removed_node_ids and is_group_node(g):
                        mids_set = set(dict(g.config or {}).get("member_node_ids") or [])
                        if mids_set & m_set:
                            _record_group_before_once(g)
                            _recompute_group_bounds(g, by_id)
                            upserted_nodes[g.id] = g

                new_changeset_entries.append({"kind": "layout", "before_positions": before_positions})
                results_lines.append(f"#{idx + 1} 已按 {mode} 模式排版 {len(movable)} 个节点")
                summary_tags.append("自动排版")

            elif op_name == "set_active_version":
                target = _resolve_node(str(raw_op.get("target") or ""))
                ver_num = _safe_int(raw_op.get("version"), 1)
                if target is None or is_group_node(target):
                    results_lines.append(f"#{idx + 1} set_active_version 失败: 未找到目标节点")
                    continue
                err = await _check_node_writable(target, deps)
                if err:
                    results_lines.append(f"#{idx + 1} set_active_version 拒绝: {err}")
                    continue
                out = dict(target.output or {})
                versions = list(out.get("versions") or [])
                chosen = next(
                    (v for v in versions if _safe_int(v.get("version"), 0) == ver_num), None
                )
                if chosen is None:
                    results_lines.append(f"#{idx + 1} set_active_version 失败: 节点无 v{ver_num} 版本")
                    continue
                before = _node_snapshot(target)
                old_url = out.get("url")
                for k in (
                    "url",
                    "thumbnail_url",
                    "text",
                    "mime_type",
                    "model_id",
                    "ratio",
                    "resolution",
                ):
                    if k in chosen:
                        out[k] = chosen[k]
                out["active_version"] = ver_num
                out["error"] = None
                if out.get("url") != old_url:
                    out.pop("media_caption", None)
                    out.pop("media_caption_url", None)
                target.output = out
                target.version = ver_num
                target.status = "done"
                if target.node_type == "text" and chosen.get("text"):
                    target.summary = str(chosen["text"]).replace("\n", " ")[:110]
                elif chosen.get("prompt"):
                    target.summary = str(chosen["prompt"]).replace("\n", " ")[:110]
                flag_modified(target, "output")
                upserted_nodes[target.id] = target
                _touch(target.id)
                new_changeset_entries.append(
                    {
                        "kind": "set_version",
                        "node_id": target.id,
                        "title": target.title,
                        "before": before,
                    }
                )
                results_lines.append(f"#{idx + 1} 已将「{target.title}」切换至 v{ver_num}")
                summary_tags.append("切换版本")

            elif op_name == "split_version":
                target = _resolve_node(str(raw_op.get("target") or ""))
                ver_num = _safe_int(raw_op.get("version"), 1)
                if target is None or is_group_node(target):
                    results_lines.append(f"#{idx + 1} split_version 失败: 未找到目标节点")
                    continue
                versions = list(dict(target.output or {}).get("versions") or [])
                chosen = next(
                    (v for v in versions if _safe_int(v.get("version"), 0) == ver_num), None
                )
                if chosen is None:
                    results_lines.append(f"#{idx + 1} split_version 失败: 未找到 v{ver_num}")
                    continue
                ref = str(raw_op.get("ref") or "").strip() or None
                px, py = _compute_semantic_position(
                    placement="right_of",
                    anchor_node=target,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=deps.viewport_rect,
                )
                new_nd = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type=target.node_type,
                    title=str(raw_op.get("title") or f"{target.title} v{ver_num}")[:200],
                    status="done",
                    execution_mode="agent",
                    position_x=px,
                    position_y=py,
                    config={
                        **dict(target.config or {}),
                        "prompt": str(chosen.get("prompt") or ""),
                        "locked": False,
                    },
                    output={**chosen, "active_version": 1, "versions": [{**chosen, "version": 1}]},
                    summary=f"拆分自 {target.title} v{ver_num}",
                    version=1,
                )
                db.add(new_nd)
                await db.flush()
                all_nodes.append(new_nd)
                by_id[new_nd.id] = new_nd
                alias = deps.aliases.register_node(new_nd, ref=ref)
                upserted_nodes[new_nd.id] = new_nd
                _touch(new_nd.id)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": new_nd.id, "title": new_nd.title}
                )
                results_lines.append(
                    f"#{idx + 1} 已将 v{ver_num} 拆分为独立节点 {alias}「{new_nd.title}」"
                )
                summary_tags.append("拆分版本")

            elif op_name in ("lock", "unlock"):
                want_lock = (op_name == "lock") and (raw_op.get("locked") is not False)
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                if not want_lock:
                    results_lines.append(
                        f"#{idx + 1} unlock 拒绝: 用户锁定的节点需由用户在节点菜单中手动解锁"
                    )
                    continue
                changed_n = 0
                for tok in raw_targets:
                    nd = _resolve_node(tok)
                    if nd is None or is_group_node(nd):
                        continue
                    err = await _check_node_writable(nd, deps)
                    if err:
                        results_lines.append(f"#{idx + 1} lock 跳过: {err}")
                        continue
                    before = _node_snapshot(nd)
                    cfg = dict(nd.config or {})
                    cfg["locked"] = True
                    nd.config = cfg
                    flag_modified(nd, "config")
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)
                    changed_n += 1
                    new_changeset_entries.append(
                        {"kind": "node_flag", "node_id": nd.id, "title": nd.title, "before": before}
                    )
                results_lines.append(f"#{idx + 1} 已锁定 {changed_n} 个节点")
                summary_tags.append("锁定")

            elif op_name == "pin":
                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target):
                    results_lines.append(f"#{idx + 1} pin 失败: 未找到目标节点")
                    continue
                err = await _check_node_writable(target, deps)
                if err:
                    results_lines.append(f"#{idx + 1} pin 拒绝: {err}")
                    continue
                before = _node_snapshot(target)
                cfg = dict(target.config or {})
                colors = raw_op.get("colors")
                if isinstance(colors, list):
                    clean_colors = [str(c) for c in colors if c]
                    cfg["pin_colors"] = clean_colors
                    cfg["pin_color"] = clean_colors[0] if clean_colors else None
                else:
                    col = raw_op.get("color")
                    cfg["pin_color"] = str(col) if col else None
                    cfg["pin_colors"] = [str(col)] if col else []
                target.config = cfg
                flag_modified(target, "config")
                upserted_nodes[target.id] = target
                _touch(target.id)
                new_changeset_entries.append(
                    {
                        "kind": "node_flag",
                        "node_id": target.id,
                        "title": target.title,
                        "before": before,
                    }
                )
                results_lines.append(f"#{idx + 1} 已更新节点「{target.title}」的图钉标记")
                summary_tags.append("图钉标记")

            elif op_name == "add_comment":
                comment_text = str(raw_op.get("text") or "").strip()
                if not comment_text:
                    results_lines.append(f"#{idx + 1} add_comment 失败: 批注内容不能为空")
                    continue
                target = (
                    _resolve_node(str(raw_op.get("target") or "")) if raw_op.get("target") else None
                )
                cx = (
                    _safe_float(raw_op["x"], 220.0)
                    if raw_op.get("x") is not None
                    else (target.position_x + 20.0 if target else 220.0)
                )
                cy = (
                    _safe_float(raw_op["y"], 180.0)
                    if raw_op.get("y") is not None
                    else (target.position_y - 24.0 if target else 180.0)
                )
                c_settings = dict(canvas.settings or {})
                comments = [
                    dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)
                ]
                cid = generate_id("cmt")
                comment_obj = {
                    "id": cid,
                    "x": round(cx, 1),
                    "y": round(cy, 1),
                    "text": comment_text[:500],
                    "node_id": target.id if target else None,
                    "resolved": False,
                    "author": "Lumen Agent",
                    "author_id": None,
                    "replies": [],
                    "created_at": datetime.now(UTC).isoformat(),
                }
                comments.append(comment_obj)
                comments = comments[-100:]
                c_settings["comments"] = comments
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                deferred_sse_events = [
                    ev_pair
                    for ev_pair in deferred_sse_events
                    if ev_pair[1].type != "canvas.comments.updated"
                ]
                deferred_sse_events.append(
                    (
                        deps.canvas_id,
                        CanvasEvent(
                            type="canvas.comments.updated",
                            canvas_id=deps.canvas_id,
                            run_id=deps.run_id or None,
                            thread_id=deps.thread_id,
                            data={"items": comments},
                        ),
                    )
                )
                new_changeset_entries.append({"kind": "comment", "comment_id": cid, "action": "add"})
                results_lines.append(f"#{idx + 1} 已添加画布批注 ({cid})")
                summary_tags.append("添加批注")

            elif op_name == "resolve_comment":
                cid = str(raw_op.get("comment_id") or "").strip()
                c_settings = dict(canvas.settings or {})
                comments = [
                    dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)
                ]
                found = False
                for c in comments:
                    if c.get("id") == cid:
                        c["resolved"] = True
                        found = True
                        break
                if not found:
                    results_lines.append(f"#{idx + 1} resolve_comment 失败: 未找到批注 {cid}")
                    continue
                c_settings["comments"] = comments
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                deferred_sse_events = [
                    ev_pair
                    for ev_pair in deferred_sse_events
                    if ev_pair[1].type != "canvas.comments.updated"
                ]
                deferred_sse_events.append(
                    (
                        deps.canvas_id,
                        CanvasEvent(
                            type="canvas.comments.updated",
                            canvas_id=deps.canvas_id,
                            run_id=deps.run_id or None,
                            thread_id=deps.thread_id,
                            data={"items": comments},
                        ),
                    )
                )
                new_changeset_entries.append(
                    {"kind": "comment", "comment_id": cid, "action": "resolve"}
                )
                results_lines.append(f"#{idx + 1} 已标记批注 {cid} 为已解决")
                summary_tags.append("解决批注")

            elif op_name == "save_to_assets":
                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target):
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: 未找到目标节点")
                    continue
                out = dict(target.output or {})
                url = str(out.get("url") or "").strip()
                txt_body = str(out.get("text") or "").strip()
                if not url and not txt_body:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: 节点暂无可保存的内容")
                    continue
                storage_provider_name = "local"
                obj_key = str(out.get("object_key") or f"node/{target.id}")
                pub_url = url
                mime_val = str(
                    out.get("mime_type")
                    or ("text/markdown" if target.node_type == "text" else "application/octet-stream")
                )
                file_sz = int(out.get("size_bytes") or 0)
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
                asset = Asset(
                    id=generate_id("ast"),
                    canvas_id=deps.canvas_id,
                    media_type=target.node_type,
                    storage_provider=storage_provider_name,
                    object_key=obj_key,
                    public_url=pub_url or f"node://{target.id}",
                    thumbnail_url=str(out.get("thumbnail_url") or pub_url) or None,
                    mime_type=mime_val,
                    file_size=file_sz,
                    meta={
                        "title": str(raw_op.get("title") or target.title or target.node_type),
                        "user_id": deps.requester_user_id,
                        "space_type": canvas.space_type,
                        "saved": True,
                        "source_node_id": target.id,
                        "text": txt_body[:4000] if target.node_type == "text" else None,
                    },
                )
                db.add(asset)
                await db.flush()
                results_lines.append(f"#{idx + 1} 已将「{target.title}」存入素材库 ({asset.id})")
                summary_tags.append("存入素材库")

            elif op_name == "apply_template":
                from app.api.v1.teams import get_user_accessible_team_ids

                tpl_id = str(raw_op.get("template_id") or "").strip()
                tpl_query = str(raw_op.get("query") or "").strip()
                accessible_tids = await get_user_accessible_team_ids(db, deps.requester_user_id)
                tpl: WorkflowTemplate | None = None
                if tpl_id:
                    cand = await db.get(WorkflowTemplate, tpl_id)
                    if cand is not None and _is_template_authorized(
                        cand,
                        canvas=canvas,
                        requester_user_id=deps.requester_user_id,
                        accessible_team_ids=accessible_tids,
                    ):
                        tpl = cand
                if tpl is None and tpl_query:
                    candidates = list((await db.scalars(select(WorkflowTemplate))).all())
                    tpl = next(
                        (
                            t
                            for t in candidates
                            if _is_template_authorized(
                                t,
                                canvas=canvas,
                                requester_user_id=deps.requester_user_id,
                                accessible_team_ids=accessible_tids,
                            )
                            and tpl_query.lower() in f"{t.name} {t.description}".lower()
                        ),
                        None,
                    )
                if tpl is None:
                    results_lines.append(
                        f"#{idx + 1} apply_template 失败: 未找到匹配的可用工作流模板"
                    )
                    continue
                gdata = dict(tpl.graph_data or {})
                raw_tpl_nodes = list(gdata.get("nodes") or [])
                span_boxes: list[tuple[float, float, float, float]] = []
                for stn in raw_tpl_nodes:
                    if not isinstance(stn, dict):
                        continue
                    stcfg = dict(stn.get("config") or {})
                    s_is_grp = bool(stcfg.get("is_group") or stn.get("is_group"))
                    s_mod = (
                        str(stn.get("node_type") or stn.get("modality") or "text")
                        .strip()
                        .lower()
                    )
                    if s_mod not in VALID_MODALITIES:
                        s_mod = "text"
                    sdx = _safe_float(
                        stn.get("dx") if stn.get("dx") is not None else stn.get("position_x", 0.0),
                        0.0,
                    )
                    sdy = _safe_float(
                        stn.get("dy") if stn.get("dy") is not None else stn.get("position_y", 0.0),
                        0.0,
                    )
                    if s_is_grp:
                        sw = (
                            _safe_float(stn.get("width"), 420.0)
                            if stn.get("width") is not None
                            else 420.0
                        )
                        sh = (
                            _safe_float(stn.get("height"), 320.0)
                            if stn.get("height") is not None
                            else 320.0
                        )
                    else:
                        s_params = dict(stcfg.get("params") or {})
                        if isinstance(stn.get("params"), dict):
                            s_params.update(stn["params"])
                        s_out = stn.get("output") if isinstance(stn.get("output"), dict) else {}
                        s_text = str(stn.get("text") or s_out.get("text") or "")
                        sew, seh = _estimate_node_dimensions(s_mod, s_params, s_text)
                        sw = (
                            _safe_float(stn.get("width"), sew)
                            if stn.get("width") is not None
                            else sew
                        )
                        sh = (
                            _safe_float(stn.get("height"), seh)
                            if stn.get("height") is not None
                            else seh
                        )
                    span_boxes.append((sdx, sdy, sw, sh))

                if span_boxes:
                    min_dx = min(0.0, min(b[0] for b in span_boxes))
                    min_dy = min(0.0, min(b[1] for b in span_boxes))
                    max_rx = max(b[0] + b[2] for b in span_boxes)
                    max_by = max(b[1] + b[3] for b in span_boxes)
                    tpl_span_w = max(DEFAULT_NODE_W, max_rx - min_dx)
                    tpl_span_h = max(DEFAULT_NODE_H, max_by - min_dy)
                else:
                    tpl_span_w, tpl_span_h = DEFAULT_NODE_W, DEFAULT_NODE_H

                ox, oy = _compute_semantic_position(
                    placement="in_view",
                    anchor_node=None,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=deps.selected_node_ids,
                    point_anchor=deps.point_anchor,
                    viewport_rect=deps.viewport_rect,
                    node_w=tpl_span_w,
                    node_h=tpl_span_h,
                )
                tpl_id_map: dict[str, CanvasNode] = {}
                tpl_groups: list[CanvasNode] = []
                created_nodes: list[CanvasNode] = []
                created_media_nodes: list[CanvasNode] = []
                for tn in raw_tpl_nodes:
                    tcfg = dict(tn.get("config") or {})
                    is_grp = bool(tcfg.get("is_group") or tn.get("is_group"))
                    mod = str(tn.get("node_type") or tn.get("modality") or "text").strip().lower()
                    if mod not in VALID_MODALITIES:
                        mod = "text"
                    badge = MODALITY_BADGES[mod]
                    if is_grp:
                        raw_gcolor = (
                            str(
                                tn.get("group_color")
                                if tn.get("group_color") is not None
                                else (tcfg.get("group_color") or "slate")
                            )
                            .strip()
                            .lower()
                        )
                        if raw_gcolor not in VALID_GROUP_COLORS:
                            raw_gcolor = "slate"
                        nd_cfg: dict[str, Any] = {
                            **tcfg,
                            "is_group": True,
                            "group_color": raw_gcolor,
                            "locked": False,
                        }
                    else:
                        merged_params = dict(tcfg.get("params") or {})
                        if isinstance(tn.get("params"), dict):
                            merged_params.update(tn["params"])
                        prompt_val = (
                            str(tn["prompt"])
                            if tn.get("prompt") is not None
                            else str(tcfg.get("prompt") or "")
                        )
                        card_color_val = (
                            tn.get("card_color")
                            if tn.get("card_color") is not None
                            else tcfg.get("card_color")
                        )
                        model_val = (
                            tn.get("model") if tn.get("model") is not None else tcfg.get("model")
                        )
                        nd_cfg = {
                            **tcfg,
                            "prompt": prompt_val,
                            "params": merged_params,
                            "card_color": str(card_color_val) if card_color_val else None,
                            "locked": False,
                            "agent_name": tcfg.get("agent_name") or badge["name"],
                            "agent_color": tcfg.get("agent_color") or badge["color"],
                            "agent_role": tcfg.get("agent_role") or badge["role_label"],
                        }
                        if model_val is not None:
                            nd_cfg["model"] = str(model_val) or None

                    nd_out: dict[str, Any] = dict(tn.get("output") or {}) if not is_grp else {}
                    top_url = str(tn.get("url") or "").strip()
                    top_text = str(tn.get("text") or "").strip()
                    if not is_grp:
                        if top_url and not str(nd_out.get("url") or "").strip():
                            nd_out["url"] = top_url
                            nd_out.setdefault(
                                "thumbnail_url", str(tn.get("thumbnail_url") or top_url)
                            )
                        if top_text and not str(nd_out.get("text") or "").strip():
                            nd_out["text"] = top_text
                            if mod == "text":
                                nd_out.setdefault("mime_type", "text/markdown")
                    has_seed_output = bool(
                        not is_grp
                        and (
                            str(nd_out.get("url") or "").strip()
                            or str(nd_out.get("text") or "").strip()
                        )
                    )
                    if has_seed_output and not nd_out.get("versions"):
                        ver_entry: dict[str, Any] = {
                            "version": 1,
                            "prompt": str(nd_cfg.get("prompt") or tn.get("title") or mod),
                            "created_at": datetime.now(UTC).isoformat(),
                        }
                        if nd_out.get("url"):
                            ver_entry["url"] = nd_out["url"]
                        if nd_out.get("text"):
                            ver_entry["text"] = nd_out["text"]
                        nd_out["active_version"] = 1
                        nd_out["versions"] = [ver_entry]
                    nd_status = "done" if has_seed_output else "idle"
                    nd_summary = str(tn.get("summary") or "")
                    if not is_grp and not nd_summary and has_seed_output:
                        if nd_out.get("text"):
                            nd_summary = str(nd_out["text"]).replace("\n", " ")[:110]
                        elif nd_cfg.get("prompt"):
                            nd_summary = str(nd_cfg["prompt"]).replace("\n", " ")[:110]

                    dx_raw = (
                        tn.get("dx") if tn.get("dx") is not None else tn.get("position_x", 0.0)
                    )
                    dy_raw = (
                        tn.get("dy") if tn.get("dy") is not None else tn.get("position_y", 0.0)
                    )
                    if is_grp:
                        nd_w = (
                            _safe_float(tn.get("width"), 420.0)
                            if tn.get("width") is not None
                            else 420.0
                        )
                        nd_h = (
                            _safe_float(tn.get("height"), 320.0)
                            if tn.get("height") is not None
                            else 320.0
                        )
                    else:
                        est_w, est_h = _estimate_node_dimensions(
                            mod,
                            nd_cfg.get("params") if isinstance(nd_cfg.get("params"), dict) else None,
                            str(nd_out.get("text") or ""),
                        )
                        nd_w = (
                            _safe_float(tn.get("width"), est_w)
                            if tn.get("width") is not None
                            else est_w
                        )
                        nd_h = (
                            _safe_float(tn.get("height"), est_h)
                            if tn.get("height") is not None
                            else est_h
                        )
                    nd = CanvasNode(
                        id=generate_id("nod_grp" if is_grp else "nod"),
                        canvas_id=deps.canvas_id,
                        node_type=mod,
                        title=str(tn.get("title") or ("新建组" if is_grp else mod)),
                        status=nd_status,
                        execution_mode="agent",
                        position_x=round(ox + _safe_float(dx_raw, 0.0), 1),
                        position_y=round(oy + _safe_float(dy_raw, 0.0), 1),
                        width=nd_w,
                        height=nd_h,
                        config=nd_cfg,
                        output=nd_out,
                        summary=nd_summary,
                    )
                    db.add(nd)
                    await db.flush()
                    all_nodes.append(nd)
                    by_id[nd.id] = nd
                    deps.aliases.register_node(nd)
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)
                    created_nodes.append(nd)
                    if is_grp:
                        tpl_groups.append(nd)
                    else:
                        created_media_nodes.append(nd)
                    old_id = str(tn.get("key") or tn.get("id") or "")
                    if old_id:
                        tpl_id_map[old_id] = nd
                    new_changeset_entries.append(
                        {
                            "kind": "create_group" if is_grp else "create_node",
                            "node_id": nd.id,
                            "title": nd.title,
                        }
                    )
                for grp_nd in tpl_groups:
                    gcfg = dict(grp_nd.config or {})
                    old_mids = list(gcfg.get("member_node_ids") or [])
                    gcfg["member_node_ids"] = [
                        tpl_id_map[m].id for m in old_mids if m in tpl_id_map
                    ]
                    grp_nd.config = gcfg
                    flag_modified(grp_nd, "config")
                    _recompute_group_bounds(grp_nd, by_id)

                raw_grp_title = (
                    str(gdata.get("group_title") or tpl.name or "新建组").strip()[:120]
                    if gdata.get("wrap_group") is not False
                    else ""
                )
                wrap_grp: CanvasNode | None = None
                if raw_grp_title and not tpl_groups and created_media_nodes:
                    g_color = str(gdata.get("group_color") or "slate").strip().lower()
                    if g_color not in VALID_GROUP_COLORS:
                        g_color = "slate"
                    wrap_grp = CanvasNode(
                        id=generate_id("nod_grp"),
                        canvas_id=deps.canvas_id,
                        node_type="text",
                        title=raw_grp_title,
                        status="idle",
                        execution_mode="agent",
                        position_x=0.0,
                        position_y=0.0,
                        width=420.0,
                        height=320.0,
                        config={
                            "is_group": True,
                            "group_color": g_color,
                            "member_node_ids": [m.id for m in created_media_nodes],
                        },
                    )
                    _recompute_group_bounds(wrap_grp, by_id)
                    db.add(wrap_grp)
                    await db.flush()
                    all_nodes.append(wrap_grp)
                    by_id[wrap_grp.id] = wrap_grp
                    deps.aliases.register_node(wrap_grp)
                    upserted_nodes[wrap_grp.id] = wrap_grp
                    _touch(wrap_grp.id)
                    new_changeset_entries.append(
                        {"kind": "create_group", "node_id": wrap_grp.id, "title": wrap_grp.title}
                    )

                for te in list(gdata.get("edges") or []):
                    s_nd = tpl_id_map.get(str(te.get("source") or te.get("source_node_id") or ""))
                    d_nd = tpl_id_map.get(str(te.get("target") or te.get("target_node_id") or ""))
                    if s_nd and d_nd and s_nd.id != d_nd.id:
                        ed = CanvasEdge(
                            id=generate_id("edg"),
                            canvas_id=deps.canvas_id,
                            source_node_id=s_nd.id,
                            target_node_id=d_nd.id,
                        )
                        db.add(ed)
                        await db.flush()
                        all_edges.append(ed)
                        edge_by_id[ed.id] = ed
                        upserted_edges[ed.id] = ed
                        new_changeset_entries.append({"kind": "create_edge", "edge_id": ed.id})
                grp_note = f"，含分组「{wrap_grp.title}」" if wrap_grp is not None else ""
                results_lines.append(
                    f"#{idx + 1} 已套用模板「{tpl.name}」（新建 {len(created_nodes)} 项{grp_note}）"
                )
                summary_tags.append("套用模板")

            elif op_name == "rename_canvas":
                new_title = str(raw_op.get("title") or "").strip()[:200]
                if not new_title:
                    results_lines.append(f"#{idx + 1} rename_canvas 失败: 画布标题不能为空")
                    continue
                prev_title = canvas.title
                canvas.title = new_title
                renamed_canvas_title = new_title
                new_changeset_entries.append(
                    {"kind": "rename_canvas", "before_title": prev_title, "after_title": new_title}
                )
                results_lines.append(f"#{idx + 1} 已将画布重命名为「{new_title}」")
                summary_tags.append("重命名画布")

            elif op_name == "upsert_character_card":
                import copy
                import re as _re

                from app.agents.character_cards import MAX_CHARACTER_CARDS, sanitize_character_cards
                from app.api.deps import resolve_folder_access
                from app.models.folder import CanvasFolder

                clean_name = (
                    _re.sub(r"\s+", " ", str(raw_op.get("name") or "").strip())
                    .lstrip("@")
                    .strip()[:48]
                )
                if not clean_name:
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 失败: 角色名称不能为空"
                    )
                    continue

                req_scope = str(raw_op.get("scope") or "canvas").strip().lower()
                is_folder = False
                target_folder: CanvasFolder | None = None
                if req_scope in ("project", "folder") and canvas.folder_id:
                    fld_cand = await db.scalar(
                        select(CanvasFolder)
                        .where(CanvasFolder.id == canvas.folder_id)
                        .execution_options(populate_existing=True)
                    )
                    if fld_cand is not None:
                        if deps.requester_user_id:
                            can_edit_fld, _ = await resolve_folder_access(
                                db, fld_cand, deps.requester_user_id
                            )
                        else:
                            can_edit_fld = True
                        if can_edit_fld:
                            is_folder = True
                            target_folder = fld_cand

                src_node_tokens = _as_str_list(
                    raw_op.get("source_nodes")
                    if "source_nodes" in raw_op
                    else raw_op.get("source_node")
                )
                source_node_urls: list[str] = []
                for stok in src_node_tokens:
                    snd = _resolve_node(stok)
                    if snd is not None and not is_group_node(snd):
                        surl = str((snd.output or {}).get("url") or "").strip()
                        if surl:
                            source_node_urls.append(surl)
                            _touch(snd.id)

                explicit_ref_urls = [
                    u for u in _as_str_list(raw_op.get("reference_image_urls")) if u
                ]
                combined_ref_urls = list(dict.fromkeys([*source_node_urls, *explicit_ref_urls]))

                if is_folder and target_folder is not None:
                    prev_cards = copy.deepcopy(
                        [
                            dict(c)
                            for c in list(
                                (target_folder.settings or {}).get("character_cards") or []
                            )
                            if isinstance(c, dict)
                        ]
                    )
                else:
                    prev_cards = copy.deepcopy(
                        [
                            dict(c)
                            for c in list((canvas.settings or {}).get("character_cards") or [])
                            if isinstance(c, dict)
                        ]
                    )

                existing_card = next(
                    (
                        c
                        for c in prev_cards
                        if str(c.get("name") or "").strip().lstrip("@").strip().lower()
                        == clean_name.lower()
                    ),
                    None,
                )
                merged_card: dict[str, Any] = dict(existing_card) if existing_card else {}
                merged_card["name"] = clean_name
                for field_key in ("role_tag", "description", "negative_prompt", "voice_id"):
                    if raw_op.get(field_key) is not None:
                        merged_card[field_key] = raw_op.get(field_key)
                if combined_ref_urls:
                    merged_card["reference_image_urls"] = combined_ref_urls
                    if raw_op.get("avatar_url") is None:
                        merged_card["avatar_url"] = combined_ref_urls[0]
                elif "reference_image_urls" in raw_op and raw_op.get("reference_image_urls") == []:
                    merged_card["reference_image_urls"] = []
                    if raw_op.get("avatar_url") is None:
                        merged_card["avatar_url"] = None
                if raw_op.get("avatar_url") is not None:
                    merged_card["avatar_url"] = raw_op.get("avatar_url")

                sanitized = sanitize_character_cards(
                    [*prev_cards, merged_card], max_items=MAX_CHARACTER_CARDS
                )
                saved_entry = next(
                    (
                        c
                        for c in sanitized
                        if str(c.get("name") or "").strip().lower() == clean_name.lower()
                    ),
                    merged_card,
                )
                ref_cnt = len(list(saved_entry.get("reference_image_urls") or []))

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
                        "folder_id": target_folder.id
                        if (is_folder and target_folder is not None)
                        else None,
                        "before_cards": prev_cards,
                    }
                )
                scope_label = "项目角色库" if is_folder else "当前画布角色库"
                results_lines.append(
                    f"#{idx + 1} 已保存角色卡 @{clean_name} 至{scope_label}（参考图 {ref_cnt} 张）"
                )
                summary_tags.append("保存角色卡")

            elif op_name == "export_rough_cut":
                from fastapi import HTTPException as _HTTPExc

                from app.services.rough_cut import (
                    RoughCutExportRequest,
                    _is_svg_output,
                    export_storyboard_rough_cut,
                )

                ref = str(raw_op.get("ref") or "").strip() or None
                raw_vid_tokens = _as_str_list(
                    raw_op.get("video_targets")
                    if "video_targets" in raw_op
                    else raw_op.get("targets")
                )
                if not raw_vid_tokens and raw_op.get("group"):
                    raw_vid_tokens = _as_str_list(raw_op.get("group"))

                resolved_vid_ids: list[str] = []
                for vtok in raw_vid_tokens:
                    vnd = _resolve_node(vtok)
                    if vnd is None:
                        continue
                    if is_group_node(vnd):
                        grp_members: list[CanvasNode] = []
                        for mid in list((vnd.config or {}).get("member_node_ids") or []):
                            mnd = by_id.get(str(mid))
                            if (
                                mnd is not None
                                and mnd.id not in removed_node_ids
                                and not is_group_node(mnd)
                                and mnd.node_type == "video"
                                and str((mnd.output or {}).get("url") or "").strip()
                                and not _is_svg_output(dict(mnd.output or {}))
                            ):
                                grp_members.append(mnd)
                        grp_members.sort(
                            key=lambda x: (float(x.position_x), float(x.position_y), x.id)
                        )
                        for gm in grp_members:
                            if gm.id not in resolved_vid_ids:
                                resolved_vid_ids.append(gm.id)
                    elif vnd.id not in resolved_vid_ids:
                        resolved_vid_ids.append(vnd.id)

                if not resolved_vid_ids:
                    results_lines.append(
                        f"#{idx + 1} export_rough_cut 失败: 未找到可合成的已生成视频分镜节点"
                    )
                    continue

                aud_tok = str(raw_op.get("audio_target") or "").strip()
                aud_nd = _resolve_node(aud_tok) if aud_tok else None
                if aud_tok and (aud_nd is None or aud_nd.node_type != "audio"):
                    results_lines.append(
                        f"#{idx + 1} export_rough_cut 失败: 未找到有效的配音/配乐音频节点 ({aud_tok})"
                    )
                    continue

                sub_tok = str(raw_op.get("subtitle_target") or "").strip()
                sub_nd = _resolve_node(sub_tok) if sub_tok else None
                if sub_tok and (sub_nd is None or is_group_node(sub_nd)):
                    results_lines.append(
                        f"#{idx + 1} export_rough_cut 失败: 未找到有效的字幕节点 ({sub_tok})"
                    )
                    continue
                sub_srt_raw = str(raw_op.get("subtitle_srt") or "").strip() or None

                res_str = str(raw_op.get("resolution") or "720p").strip().lower()
                cut_res_mode: Any = "1080p" if res_str == "1080p" else "720p"
                cut_title = (
                    str(raw_op.get("title") or "分镜粗剪成片").strip()[:200] or "分镜粗剪成片"
                )

                await db.flush()
                try:
                    cut_res = await export_storyboard_rough_cut(
                        db=db,
                        canvas=canvas,
                        payload=RoughCutExportRequest(
                            video_node_ids=resolved_vid_ids[:24],
                            audio_node_id=aud_nd.id if aud_nd is not None else None,
                            subtitle_node_id=sub_nd.id if sub_nd is not None else None,
                            subtitle_srt=sub_srt_raw,
                            resolution=cut_res_mode,
                            save_to_canvas=True,
                            title=cut_title,
                        ),
                        requester_user_id=str(deps.requester_user_id or canvas.user_id or ""),
                        storage=deps.storage,
                        commit=False,
                    )
                except _HTTPExc as exc:
                    results_lines.append(f"#{idx + 1} export_rough_cut 失败: {exc.detail}")
                    continue

                cut_nid = str(cut_res.get("node_id") or "")
                cut_node = await db.get(CanvasNode, cut_nid) if cut_nid else None
                if cut_node is None:
                    results_lines.append(
                        f"#{idx + 1} export_rough_cut 失败: 未能创建粗剪视频节点"
                    )
                    continue

                cut_edges = list(
                    (
                        await db.scalars(
                            select(CanvasEdge).where(
                                CanvasEdge.canvas_id == deps.canvas_id,
                                CanvasEdge.target_node_id == cut_node.id,
                            )
                        )
                    ).all()
                )
                all_nodes.append(cut_node)
                by_id[cut_node.id] = cut_node
                al = deps.aliases.register_node(cut_node, ref=ref)
                if ref:
                    deps.aliases.bind_ref(ref, cut_node.id)
                upserted_nodes[cut_node.id] = cut_node
                _touch(cut_node.id)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": cut_node.id, "title": cut_node.title}
                )
                for ced in cut_edges:
                    if ced.id not in edge_by_id:
                        all_edges.append(ced)
                        edge_by_id[ced.id] = ced
                        upserted_edges[ced.id] = ced
                        new_changeset_entries.append({"kind": "create_edge", "edge_id": ced.id})

                results_lines.append(
                    f"#{idx + 1} 已合成粗剪成片 {al}「{cut_title}」"
                    f"（{cut_res['clip_count']} 镜 · {cut_res['duration_seconds']}s）"
                )
                summary_tags.append("合成粗剪成片")

            else:
                results_lines.append(f"#{idx + 1} 未知操作类型: {op_name}")

        canvas.updated_at = datetime.now(UTC)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        deps.aliases.restore(alias_snap)
        return {"ok": False, "error": f"批量画布操作异常已安全回滚: {exc}"}

    for sse_cid, sse_ev in deferred_sse_events:
        await _safe_publish(sse_cid, sse_ev)

    # Record post-commit `updated_at` & `version` on ALL touched changeset entries (including layout!)
    for entry in new_changeset_entries:
        nid = entry.get("node_id")
        if nid and nid in by_id and nid not in removed_node_ids:
            nd = by_id[nid]
            entry["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
            entry["after_version"] = int(nd.version or 1)
        elif entry.get("kind") == "layout":
            for pos in list(entry.get("before_positions") or []):
                lnid = str(pos.get("node_id") or "")
                if lnid and lnid in by_id and lnid not in removed_node_ids:
                    nd = by_id[lnid]
                    pos["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
                    pos["after_version"] = int(nd.version or 1)
        if tool_call_id:
            entry["tool_call_id"] = tool_call_id
    deps.changeset.extend(new_changeset_entries)

    if new_confirmations:
        deps.pending_confirmations.extend(new_confirmations)
    compact_summary = " · ".join(dict.fromkeys(summary_tags)) or "画布操作"
    joined_result = "\n".join(results_lines) if results_lines else "无操作执行"
    if tool_call_id:
        deps.executed_tool_calls[tool_call_id] = joined_result
    if deps.run_id:
        from app.orchestration.lease import _persist_run_state

        await _persist_run_state(deps.run_id, deps)

    if upserted_nodes or upserted_edges or renamed_canvas_title is not None:
        patch_data: dict[str, Any] = {
            "actor": "agent",
            "run_id": deps.run_id,
            "nodes": [serialize_node_for_sse(n) for n in upserted_nodes.values()],
            "edges": [serialize_edge_for_sse(e) for e in upserted_edges.values()],
        }
        if renamed_canvas_title is not None:
            patch_data["canvas_title"] = renamed_canvas_title
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=patch_data,
            ),
        )

    if removed_node_ids or removed_edge_ids:
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="canvas.remove",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={
                    "actor": "agent",
                    "run_id": deps.run_id,
                    "node_ids": list(removed_node_ids),
                    "edge_ids": list(removed_edge_ids),
                },
            ),
        )

    for cfm in new_confirmations:
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.confirm.request",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=cfm,
            ),
        )

    cursor_pos = None
    if touched_node_ids:
        first_nd = by_id.get(touched_node_ids[0])
        if first_nd is not None:
            cursor_pos = {"x": float(first_nd.position_x), "y": float(first_nd.position_y)}

    return {
        "ok": True,
        "summary": compact_summary,
        "node_ids": touched_node_ids,
        "cursor_pos": cursor_pos,
        "results_text": joined_result,
    }
