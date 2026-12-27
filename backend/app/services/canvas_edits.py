"""Atomic manual graph edits, recovery of full snapshots and durable resync requests."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.event_snapshots import serialize_edge_for_sse, serialize_node_for_sse
from app.agents.ops.frame_slots import frame_slots_conflict
from app.core.events import CanvasEvent
from app.core.redis import publish_canvas_event
from app.models.canvas import Canvas, CanvasDeletion, CanvasEdge, CanvasEditRevision, CanvasNode, CanvasSyncRequest
from app.orchestration.node_status_utils import reset_cancelled_node_status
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
    return serialize_node_for_sse(node, output=trim_output_versions(node.output or {}))


async def _next_revision(db: AsyncSession, canvas_id: str) -> int:
    # Acquire the revision row only after the canvas lock. Allocation rolls back
    # with the graph mutation and doesn't require a read followed by a write.
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    revisions = CanvasEditRevision.__table__
    stmt = insert(revisions).values(canvas_id=canvas_id, revision=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[revisions.c.canvas_id], set_={"revision": revisions.c.revision + 1}
    )
    return (await db.execute(stmt.returning(revisions.c.revision))).scalar_one()


async def commit_edit(
    db: AsyncSession, canvas_id: str, *, nodes=(), edges=(), removed_nodes=(), removed_edges=(), task_events=()
) -> None:
    # A crash between SQL commit and Stream delivery leaves a small, retryable invalidation.
    pending = reserve_sync(db, canvas_id)
    await db.flush()
    removing = bool(removed_nodes or removed_edges)
    data = {"actor": "user", "origin": db.info.get("canvas_origin"), "operation_id": pending.id}
    data["edit_revision"] = await _next_revision(db, canvas_id)
    if removing:
        if nodes:
            data["nodes"] = [_node_event(n) for n in nodes]
        data.update(node_ids=list(removed_nodes), edge_ids=list(removed_edges))
    else:
        data.update(nodes=[_node_event(n) for n in nodes], edges=[serialize_edge_for_sse(e) for e in edges])
    event = CanvasEvent(type="canvas.remove" if removing else "canvas.patch", canvas_id=canvas_id, data=data)
    await db.commit()
    try:
        await publish_canvas_event(canvas_id, event)
        for task_event in task_events:
            await publish_canvas_event(canvas_id, task_event)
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
    frame_urls: dict[str, dict[str, str]],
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
                    "frame_urls": frame_urls,
                },
            )
        )


async def check_frame_slots(db: AsyncSession, canvas_id: str, edges: list[CanvasEdge]) -> None:
    if await frame_slots_conflict(db, canvas_id, edges):
        raise HTTPException(409, "首帧或尾帧已被占用，请核对连线后重试")


async def _check_restored_groups(
    db: AsyncSession, canvas_id: str, nodes: list[CanvasNode], groups: dict[str, list[str]]
) -> None:
    # Only restored groups and groups whose membership changes must be valid.
    # An unrelated legacy group must not block an otherwise safe undo.
    restored = {n.id: n for n in nodes}
    affected = set(groups) | {n.id for n in nodes if n.node_type == "group" or (n.config or {}).get("is_group")}
    if not affected:
        return
    rows = await db.execute(
        select(
            CanvasNode.id, CanvasNode.node_type, CanvasNode.config["is_group"], CanvasNode.config["member_node_ids"]
        ).where(CanvasNode.canvas_id == canvas_id)
    )
    existing: set[str] = set(restored)
    group_members: dict[str, Any] = {}
    for nid, kind, is_group, members in rows:
        existing.add(nid)
        if kind == "group" or is_group:
            group_members[nid] = members or []
    for gid, n in restored.items():
        if gid in affected and (n.node_type == "group" or (n.config or {}).get("is_group")):
            group_members[gid] = (n.config or {}).get("member_node_ids") or []
    claimed: set[str] = set()
    for gid in affected:
        if gid not in group_members:
            raise HTTPException(409, "分组已变更，无法安全恢复")
        members = groups.get(gid, group_members[gid])
        if not isinstance(members, list):
            raise HTTPException(409, "分组成员无效，无法安全恢复")
        for mid in members:
            if not isinstance(mid, str) or mid in claimed or mid not in existing or mid in group_members:
                raise HTTPException(409, "分组成员已变更，无法安全恢复")
            claimed.add(mid)
    protected = claimed | affected
    for gid, members in group_members.items():
        if gid not in affected and isinstance(members, list):
            if any(isinstance(mid, str) and mid in protected for mid in members):
                raise HTTPException(409, "节点已加入其他分组，无法安全恢复")


async def restore_deletions(db: AsyncSession, canvas: Canvas, user_id: str, operation_ids: list[str]) -> dict[str, Any]:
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
            if node.status in ("queued", "planning", "generating", "needs_review"):
                node.status = reset_cancelled_node_status(node)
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
    await _check_restored_groups(db, canvas.id, nodes, groups)
    by_id = existing | {n.id: n for n in nodes}
    restored_frames: set[str] = set()
    for snap in snapshots:
        for nid, frames in snap.get("frame_urls", {}).items():
            video = by_id[nid]
            cfg = video.config or {}
            params = cfg.get("params") or {}
            if (
                cfg.get("locked")
                or video.status in {"planning", "queued", "generating"}
                or not isinstance(params, dict)
                or any(params.get(key) not in (None, "", url) for key, url in frames.items())
            ):
                raise HTTPException(409, "视频首尾帧已变更，无法安全恢复")
            video.config = {**cfg, "params": {**params, **frames}}
            restored_frames.add(nid)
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
    neighbours = [existing[k] for k in sorted(set(groups) | restored_frames) if k in existing]
    await commit_edit(db, canvas.id, nodes=[*nodes, *neighbours], edges=edges)
    return result
