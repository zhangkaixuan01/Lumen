"""Load live dependency edges for cancellation, rejection and queue failure."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.event_snapshots import _edge_snapshot
from app.core.events import CanvasEvent
from app.models.canvas import CanvasEdge
from app.models.task import TaskItem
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
        candidates.update(eid for eid, entry in created.items() if not entry.get("task_id"))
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


async def rollback_rejected_auto_edges(
    db: AsyncSession,
    *,
    canvas_id: str,
    state: dict[str, object],
    cancelled_tasks: list[TaskItem],
    cancelled_task_ids: set[str],
    cancelled_node_ids: set[str],
) -> list[str]:
    """Delete auto-created dependency edges belonging to rejected/skipped tasks and prune them from changeset."""
    explicit_edge_ids: set[str] = set()
    for ct in cancelled_tasks:
        for raw_eid in list((ct.result_payload or {}).get("created_edge_ids") or []):
            eid_s = str(raw_eid or "").strip()
            if eid_s:
                explicit_edge_ids.add(eid_s)

    raw_cs = list(state.get("changeset") or [])  # type: ignore[arg-type]
    entries = [entry for entry in raw_cs if isinstance(entry, dict)]
    for entry in entries:
        if entry.get("task_id") not in cancelled_task_ids:
            continue
        if entry.get("kind") == "create_edge" and entry.get("edge_id"):
            explicit_edge_ids.add(entry["edge_id"])
        elif entry.get("kind") == "generate":
            explicit_edge_ids.update(eid for eid in entry.get("created_edge_ids") or [] if eid)
    # Ownership wins over both a copied payload and a copied generation journal.
    explicit_edge_ids.difference_update(
        entry.get("edge_id")
        for entry in entries
        if entry.get("kind") == "create_edge" and entry.get("task_id") and entry["task_id"] not in cancelled_task_ids
    )
    removed = await remove_auto_edges(db, canvas_id, entries, explicit_edge_ids, cancelled_node_ids)
    # Detach cancelled tasks from the undo journal even when a user now owns the edge.
    detached = explicit_edge_ids.union(removed)
    if detached and raw_cs:
        state["changeset"] = [
            cs
            for cs in raw_cs
            if not (isinstance(cs, dict) and cs.get("kind") == "create_edge" and cs.get("edge_id") in detached)
        ]
    return removed


async def rollback_cancelled_task_edges(
    db: AsyncSession,
    canvas_id: str,
    run_id: str,
    state: dict[str, Any],
    tasks: list[TaskItem],
    cancelled_ids: set[str],
    pending_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Undo dependencies before the cascade drops its journal. Defer delivery until commit."""
    cancelled = [t for t in tasks if t.id in cancelled_ids and t.status == "cancelled"]
    if not cancelled:
        return
    removed = await rollback_rejected_auto_edges(
        db,
        canvas_id=canvas_id,
        state=state,
        cancelled_tasks=cancelled,
        cancelled_task_ids={t.id for t in cancelled},
        cancelled_node_ids={t.target_node_id for t in cancelled if t.target_node_id},
    )
    if removed:
        pending_events.append(
            (
                canvas_id,
                CanvasEvent(
                    type="canvas.remove",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    data={"actor": "agent", "run_id": run_id, "node_ids": [], "edge_ids": removed},
                ),
            )
        )
