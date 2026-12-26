"""Load live dependency edges for cancellation, rejection and queue failure."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.event_snapshots import _edge_snapshot
from app.models.canvas import CanvasEdge
from app.services.canvas_lock import begin_sqlite_canvas_write


async def remove_auto_edges(
    db: AsyncSession,
    canvas_id: str,
    entries: list[dict[str, Any]],
    edge_ids: set[str],
    cancelled_nodes: set[str] | None = None,
) -> list[str]:
    """Discard task-owned edges only if still unchanged. Legacy records may only identify the target."""
    created = {
        entry["edge_id"]: entry for entry in entries if entry.get("kind") == "create_edge" and entry.get("edge_id")
    }
    candidates = set(edge_ids)
    if cancelled_nodes:
        candidates.update(created)
    if not candidates:
        return []
    await begin_sqlite_canvas_write(db, canvas_id)
    edges = await db.scalars(
        select(CanvasEdge)
        .where(CanvasEdge.canvas_id == canvas_id, CanvasEdge.id.in_(candidates))
        .order_by(CanvasEdge.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    removed = []
    for edge in edges:
        entry = created.get(edge.id, {})
        if edge.id not in edge_ids and not (
            cancelled_nodes
            and edge.target_node_id in cancelled_nodes
            and ((edge.edge_meta or {}).get("auto_dependency") or entry.get("auto_dependency"))
        ):
            continue
        expected = entry.get("after_edge")
        if isinstance(expected, dict) and _edge_snapshot(edge) != expected:
            continue
        await db.delete(edge)
        removed.append(edge.id)
    return removed
