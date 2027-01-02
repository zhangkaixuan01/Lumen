"""Build transient quote inputs from video source edges without forwarding them to providers."""

from collections.abc import Iterable
from math import fsum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.edge_rules import normalize_edge_slot
from app.core.canvas_values import _safe_float
from app.models.canvas import CanvasEdge, CanvasNode


class VideoQuoteChangedError(RuntimeError):
    """The media about to be encoded differs from the reserved price inputs."""


def reference_video_context(
    rows: Iterable[tuple[str, str, Any, Any] | tuple[str, str, Any, Any, str]],
) -> dict[str, dict[str, Any]]:
    """Transient inputs for generation, approval and dispatch. Legacy four-tuples are videos."""
    refs: dict[str, dict[str, float]] = {}
    audio: dict[str, float] = {}
    audio_refs: set[str] = set()
    for target_id, source_id, metadata, raw_duration, *kind in rows:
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
        if kind and kind[0] == "audio":
            if slot == "audio_drive":
                audio[target_id] = max(audio.get(target_id, 0.0), duration)
            else:
                audio_refs.add(target_id)
            continue
        refs.setdefault(target_id, {})[source_id] = max(0.0, duration)

    result: dict[str, dict[str, Any]] = {}
    for target, durations in refs.items():
        result[target] = {"video_input": True}
        if all(durations.values()):
            result[target]["reference_video_duration"] = fsum(durations.values())
    for target, duration in audio.items():
        # A zero marks an unresolved driver, distinct from an absent edge.
        result.setdefault(target, {})["audio_drive_duration"] = duration
    # Unslotted audio is also sent to Seedance but must not set a billing duration.
    for target in audio_refs.difference(audio):
        result.setdefault(target, {})["has_audio_reference"] = True
    return result


async def load_video_quote_context(
    db: AsyncSession, canvas_id: str, target_ids: list[str]
) -> dict[str, dict[str, Any]]:
    if not target_ids:
        return {}
    rows = await db.execute(
        select(
            CanvasEdge.target_node_id,
            CanvasNode.id,
            CanvasEdge.edge_meta,
            CanvasNode.output["duration"].as_string(),
            CanvasNode.node_type,
        )
        .join(CanvasNode, CanvasNode.id == CanvasEdge.source_node_id)
        .where(
            CanvasEdge.canvas_id == canvas_id,
            CanvasNode.canvas_id == canvas_id,
            CanvasEdge.target_node_id.in_(target_ids),
            CanvasNode.node_type.in_(("audio", "video")),
        )
    )
    return reference_video_context(rows)
