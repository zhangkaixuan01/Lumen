"""Build transient quote inputs from video source edges without forwarding them to providers."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.edge_rules import normalize_edge_slot
from app.core.canvas_values import _safe_float
from app.models.canvas import CanvasEdge, CanvasNode


def reference_video_context(rows: Iterable[tuple[str, str, Any, Any]]) -> dict[str, dict[str, Any]]:
    """Rows are (target id, source id, edge metadata, source output duration)."""
    refs: dict[str, dict[str, float]] = {}
    for target_id, source_id, metadata, raw_duration in rows:
        meta = metadata if isinstance(metadata, dict) else {}
        if str(meta.get("relation") or "").strip().lower() == "derived":
            continue
        slot, _ = normalize_edge_slot(meta.get("slot"))
        if slot in ("first_frame", "last_frame"):
            continue
        duration = 0.0 if isinstance(raw_duration, bool) else _safe_float(raw_duration)
        # Same unit normalization as direct_video._prepare_video.
        if duration > 3600:
            duration /= 1000
        refs.setdefault(target_id, {})[source_id] = max(0.0, duration)

    result: dict[str, dict[str, Any]] = {}
    for target, durations in refs.items():
        result[target] = {"video_input": True}
        if all(durations.values()):
            result[target]["reference_video_duration"] = sum(durations.values())
    return result


async def load_video_quote_context(
    db: AsyncSession, canvas_id: str, target_ids: list[str]
) -> dict[str, dict[str, Any]]:
    if not target_ids:
        return {}
    rows = await db.execute(
        select(
            CanvasEdge.target_node_id, CanvasNode.id, CanvasEdge.edge_meta, CanvasNode.output["duration"].as_string()
        )
        .join(CanvasNode, CanvasNode.id == CanvasEdge.source_node_id)
        .where(
            CanvasEdge.canvas_id == canvas_id,
            CanvasNode.canvas_id == canvas_id,
            CanvasEdge.target_node_id.in_(target_ids),
            CanvasNode.node_type == "video",
        )
    )
    return reference_video_context(rows)
