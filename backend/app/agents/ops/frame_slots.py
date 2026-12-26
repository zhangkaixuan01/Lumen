"""Shared frame-slot check for interactive edits and Agent undo."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.models.canvas import CanvasEdge


def _frame_slot(edge: CanvasEdge) -> tuple[str, str] | None:
    slot, _ = normalize_edge_slot((edge.edge_meta or {}).get("slot"))
    if slot in ("first_frame", "last_frame") and not _is_derived_provenance_edge(edge):
        return edge.target_node_id, slot
    return None


async def frame_slots_conflict(db: AsyncSession, canvas_id: str, edges: list[CanvasEdge]) -> bool:
    # While holding the canvas lock, check the final slots of all affected
    # edges together. Exclude their old rows so atomic swaps remain valid.
    incoming = [key for edge in edges if (key := _frame_slot(edge))]
    if not incoming:
        return False
    slots = set(incoming)
    existing = await db.scalars(
        select(CanvasEdge).where(
            CanvasEdge.canvas_id == canvas_id,
            CanvasEdge.target_node_id.in_({target for target, _ in slots}),
            CanvasEdge.id.not_in([edge.id for edge in edges]),
        )
    )
    return len(incoming) != len(slots) or any(_frame_slot(edge) in slots for edge in existing)
