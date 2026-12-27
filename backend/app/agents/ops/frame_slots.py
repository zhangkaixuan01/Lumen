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


def template_edges_error(graph: dict) -> str | None:
    """Validate a template before inserting anything, including legacy imports."""
    nodes, edges = graph.get("nodes") or [], graph.get("edges") or []
    if not isinstance(edges, list) or not isinstance(nodes, list):
        return "模板节点或连线格式无效"
    ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            return "模板节点格式无效"
        key = str(node.get("key") or node.get("id") or "")
        if key and key in ids:
            return "模板节点标识重复"
        if key:
            ids.add(key)
    occupied: set[tuple[str, str]] = set()
    for i, edge in enumerate(edges, 1):
        prefix = f"模板第 {i} 条连线"
        if not isinstance(edge, dict) or not isinstance(edge.get("edge_meta") or {}, dict):
            return f"{prefix}格式无效"
        source = str(edge.get("source") or edge.get("source_node_id") or "")
        target = str(edge.get("target") or edge.get("target_node_id") or "")
        if source not in ids or target not in ids or source == target:
            return f"{prefix}端点无效"
        for name in ("source_handle", "target_handle"):
            handle = edge.get(name)
            if handle is not None and (not isinstance(handle, str) or len(handle) > 64):
                return f"{prefix}端口无效"
        meta = dict(edge.get("edge_meta") or {})
        slot, error = normalize_edge_slot(edge.get("slot") or meta.get("slot"))
        if error:
            return f"{prefix}槽位无效"
        key_slot = _frame_slot(CanvasEdge(target_node_id=target, edge_meta={**meta, "slot": slot}))
        if key_slot:
            if key_slot in occupied:
                return f"{prefix}与其他连线占用同一首帧或尾帧"
            occupied.add(key_slot)
    return None
