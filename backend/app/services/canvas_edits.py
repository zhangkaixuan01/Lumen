"""Atomic manual graph edits, recovery of full snapshots and durable resync requests."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.agents.ops.event_snapshots import serialize_edge_for_sse, serialize_node_for_sse
from app.core.events import CanvasEvent
from app.core.redis import publish_canvas_event
from app.models.canvas import Canvas, CanvasDeletion, CanvasEdge, CanvasNode, CanvasSyncRequest
from app.services.canvas_delivery import acknowledge_sync, reserve_sync

logger = logging.getLogger(__name__)
UNDO_WINDOW = timedelta(hours=24)


def assert_expected_fields(node: CanvasNode, expected: dict[str, Any]) -> None:
    """Compare only fields edited by this client. Disjoint stale edits may still merge."""
    defaults = {
        "prompt": "",
        "params": {},
        "locked": False,
        "pin_colors": [],
        "card_color": "default",
        "member_node_ids": [],
        "group_color": "slate",
    }
    for key, old in expected.items():
        if key == "config" and isinstance(old, dict):
            config = node.config or {}
            if "pin_colors" in old and not config.get("pin_colors") and config.get("pin_color"):
                config = {**config, "pin_colors": [config["pin_color"]]}
            if all((config.get(k) if config.get(k) is not None else defaults.get(k)) == v for k, v in old.items()):
                continue
        elif key == "title" and not node.title:
            # The editor displays a modality label for untitled legacy nodes.
            labels = {"text": "文本", "image": "图片", "video": "视频", "audio": "音频"}
            label = "新建组" if (node.config or {}).get("is_group") else labels.get(node.node_type)
            if old == node.title or old == label:
                continue
        elif key in {"title", "execution_mode", "width", "height", "position_x", "position_y", "summary"}:
            if getattr(node, key) == old:
                continue
        elif key == "timeline_revision":
            spec = (node.config or {}).get("timeline_spec")
            if (spec.get("revision", 0) if isinstance(spec, dict) else 0) == old:
                continue
        elif key == "output_text" and node.node_type == "text":
            if ((node.output or {}).get("text") or "") == old:
                continue
        elif key in {"active_version", "active_version_id"}:
            if (node.output or {}).get(key) == old:
                continue
        raise HTTPException(409, "节点已被其他编辑修改，请同步最新内容后重试")


def trim_output_versions(raw_out: dict[str, Any]) -> dict[str, Any]:
    """Keep one displayed version and counters without modifying the full database history."""
    raw_versions = raw_out.get("versions")
    if not isinstance(raw_versions, list):
        return raw_out
    total_versions = len(raw_versions)
    trimmed_out = dict(raw_out)
    trimmed_out["versions_count"] = total_versions
    trimmed_out["versions_max_version"] = max(
        (
            v["version"]
            for v in raw_versions
            if isinstance(v, dict) and isinstance(v.get("version"), int) and not isinstance(v.get("version"), bool)
        ),
        default=total_versions,
    )
    if total_versions > 1:
        active_vid = trimmed_out.get("active_version_id")
        active_ver = trimmed_out.get("active_version")
        cur_url = str(trimmed_out.get("url") or "").strip()
        chosen: Any = None
        if active_vid is not None and str(active_vid).strip():
            active_vid_str = str(active_vid).strip()
            for v in raw_versions:
                if (
                    isinstance(v, dict)
                    and str(v.get("id") or "").strip() == active_vid_str
                    and (
                        active_ver is None
                        or isinstance(active_ver, bool)
                        or (not isinstance(v.get("version"), bool) and v.get("version") in (None, active_ver))
                    )
                ):
                    chosen = v
                    break
        if chosen is None and active_ver is not None and not isinstance(active_ver, bool):
            for v in raw_versions:
                if isinstance(v, dict) and not isinstance(v.get("version"), bool) and v.get("version") == active_ver:
                    chosen = v
                    break
        if chosen is None and cur_url:
            for v in reversed(raw_versions):
                if isinstance(v, dict) and str(v.get("url") or "").strip() == cur_url:
                    chosen = v
                    break
        if chosen is None:
            chosen = raw_versions[-1]
        trimmed_out["versions"] = [chosen]
        trimmed_out["versions_trimmed"] = True
    return trimmed_out


def _node_event(node: CanvasNode) -> dict[str, Any]:
    data = serialize_node_for_sse(node)
    data["output"] = trim_output_versions(data["output"])
    return data


async def commit_edit(
    db: AsyncSession, canvas_id: str, *, nodes=(), edges=(), removed_nodes=(), removed_edges=()
) -> None:
    # A crash between SQL commit and Stream delivery leaves a small, retryable invalidation.
    pending = reserve_sync(db, canvas_id)
    await db.flush()
    removing = bool(removed_nodes or removed_edges)
    data = {"actor": "user", "origin": db.info.get("canvas_origin"), "operation_id": pending.id}
    if removing:
        data.update(node_ids=list(removed_nodes), edge_ids=list(removed_edges))
    else:
        data.update(nodes=[_node_event(n) for n in nodes], edges=[serialize_edge_for_sse(e) for e in edges])
    event = CanvasEvent(type="canvas.remove" if removing else "canvas.patch", canvas_id=canvas_id, data=data)
    await db.commit()
    try:
        await publish_canvas_event(canvas_id, event)
        await acknowledge_sync(db, pending)
    except Exception:
        await db.rollback()
        logger.exception("Manual edit committed, scheduling canvas resync %s", canvas_id)


async def sweep_canvas_edits(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    await db.execute(delete(CanvasDeletion).where(CanvasDeletion.created_at < now - UNDO_WINDOW))
    cutoff = now - timedelta(seconds=30)
    canvas_ids = (
        await db.scalars(
            select(CanvasSyncRequest.canvas_id)
            .where(CanvasSyncRequest.created_at < cutoff)
            .group_by(CanvasSyncRequest.canvas_id)
            .order_by(func.min(CanvasSyncRequest.created_at))
            .limit(500)
        )
    ).all()
    await db.commit()
    # Snapshot IDs before sending. A later commit must retain its own receipt.
    for canvas_id in canvas_ids:
        try:
            ids = (
                await db.scalars(
                    select(CanvasSyncRequest.id)
                    .where(CanvasSyncRequest.canvas_id == canvas_id, CanvasSyncRequest.created_at < cutoff)
                    .limit(500)
                )
            ).all()
            await db.commit()
            if not ids:
                continue
            await publish_canvas_event(
                canvas_id,
                CanvasEvent(type="canvas.patch", canvas_id=canvas_id, data={"resync": True, "nodes": [], "edges": []}),
            )
            await db.execute(delete(CanvasSyncRequest).where(CanvasSyncRequest.id.in_(ids)))
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("Failed to resync canvas %s", canvas_id)


def _snapshot(row: CanvasNode | CanvasEdge) -> dict[str, Any]:
    return {
        col.name: getattr(row, col.name)
        for col in row.__table__.columns
        if col.name not in ("updated_at", "created_at")
    } | {"created_at": row.created_at.isoformat()}


def archive_deletion(
    db: AsyncSession,
    operation_id: str | None,
    canvas_id: str,
    user_id: str,
    nodes: Sequence[CanvasNode],
    edges: Sequence[CanvasEdge],
    groups: dict[str, list[str]],
) -> None:
    if operation_id:
        db.add(
            CanvasDeletion(
                id=operation_id,
                canvas_id=canvas_id,
                user_id=user_id,
                snapshot={
                    "nodes": [_snapshot(node) for node in nodes],
                    "edges": [_snapshot(edge) for edge in edges],
                    "groups": groups,
                },
            )
        )


def _frame_slot(edge: CanvasEdge) -> tuple[str, str] | None:
    slot, _ = normalize_edge_slot((edge.edge_meta or {}).get("slot"))
    if slot in ("first_frame", "last_frame") and not _is_derived_provenance_edge(edge):
        return edge.target_node_id, slot
    return None


async def check_frame_slots(db: AsyncSession, canvas_id: str, edges: list[CanvasEdge]) -> None:
    # While holding the canvas lock, check the final slots of all affected
    # edges together. Exclude their old rows so atomic swaps remain valid.
    incoming = [key for edge in edges if (key := _frame_slot(edge))]
    if not incoming:
        return
    slots = set(incoming)
    existing = await db.scalars(
        select(CanvasEdge).where(
            CanvasEdge.canvas_id == canvas_id,
            CanvasEdge.target_node_id.in_({target for target, _ in slots}),
            CanvasEdge.id.not_in([edge.id for edge in edges]),
        )
    )
    if len(incoming) != len(slots) or any(_frame_slot(edge) in slots for edge in existing):
        raise HTTPException(409, "首帧或尾帧已被占用，请核对连线后重试")


async def restore_deletions(db: AsyncSession, canvas: Canvas, user_id: str, operation_ids: list[str]) -> dict[str, Any]:
    # SQLite ignores FOR UPDATE and may defer the write transaction until
    # flush. Acquire it before reading the snapshots and checking live slots.
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        await db.execute(
            update(Canvas)
            .where(Canvas.id == canvas.id)
            .values(updated_at=Canvas.updated_at)
            .execution_options(synchronize_session=False)
        )
    rows = (
        await db.scalars(
            select(CanvasDeletion)
            .where(
                CanvasDeletion.id.in_(operation_ids),
                CanvasDeletion.canvas_id == canvas.id,
                CanvasDeletion.user_id == user_id,
                CanvasDeletion.created_at >= datetime.now(UTC) - UNDO_WINDOW,
            )
            .order_by(CanvasDeletion.created_at.desc())
            .with_for_update()
        )
    ).all()
    if len(rows) != len(set(operation_ids)):
        raise HTTPException(409, "删除记录已过期或不可用，无法恢复")
    snapshots = [row.snapshot for row in rows if not row.restored]
    if not snapshots:
        return {"restored": [], "edge_ids": [e for row in rows for e in row.snapshot.get("edge_ids", [])]}
    nodes: list[CanvasNode] = []
    edges: list[CanvasEdge] = []
    groups: dict[str, list[str]] = {}
    for snap in snapshots:
        for data in snap["nodes"]:
            node = CanvasNode(**{**data, "created_at": datetime.fromisoformat(data["created_at"])})
            if node.status in ("queued", "planning", "generating"):
                node.status = "done" if node.output else "idle"
            nodes.append(node)
        for data in snap["edges"]:
            edges.append(CanvasEdge(**{**data, "created_at": datetime.fromisoformat(data["created_at"])}))
        groups.update(snap["groups"])
    ids = {n.id for n in nodes}
    linked = {x for e in edges for x in (e.source_node_id, e.target_node_id)} | set(groups)
    existing = {
        n.id: n
        for n in (
            await db.scalars(
                select(CanvasNode).where(CanvasNode.id.in_(linked | ids)).order_by(CanvasNode.id).with_for_update()
            )
        ).all()
    }
    if (
        len(ids) != len(nodes)
        or len({e.id for e in edges}) != len(edges)
        or ids.intersection(existing)
        or any(nid not in existing or existing[nid].canvas_id != canvas.id for nid in linked - ids)
        or (edges and await db.scalar(select(CanvasEdge.id).where(CanvasEdge.id.in_([e.id for e in edges]))))
    ):
        raise HTTPException(409, "节点或连线已变更，请刷新画布")
    await check_frame_slots(db, canvas.id, edges)
    by_id = existing | {n.id: n for n in nodes}
    for group_id, members in groups.items():
        group = by_id[group_id]
        current = (group.config or {}).get("member_node_ids") or []
        if current != [m for m in members if m not in ids]:
            raise HTTPException(409, "分组成员已变更，无法安全恢复")
        group.config = {**group.config, "member_node_ids": members}
    db.add_all([*nodes, *edges])
    for row in rows:
        if not row.restored:
            row.restored = True
            row.snapshot = {"edge_ids": [e["id"] for e in row.snapshot["edges"]]}
    canvas.updated_at = datetime.now(UTC)
    result = {"restored": [serialize_node_for_sse(n) for n in nodes], "edge_ids": [e.id for e in edges]}
    await commit_edit(db, canvas.id, nodes=[*nodes, *(existing[k] for k in groups if k in existing)], edges=edges)
    return result
