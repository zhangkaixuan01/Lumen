"""Time-based mix decisions shared by timeline rendering and project export."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.timeline_spec import TimelineSpec, TimelineVoiceClip


def native_duck_filter(voices: Iterable[TimelineVoiceClip], duration: float) -> str | None:
    """Mirror browser preview. Merge adjacent spans so overlapping voices never compound gain."""
    return duck_envelope(
        (max(0.0, clip.start_sec), min(duration, clip.start_sec + clip.out_sec - clip.in_sec))
        for clip in voices
        if not clip.muted
    )


def duck_envelope(voices: Iterable[tuple[float, float]], *, offset: float = 0) -> str | None:
    """Build the native-audio filter for a timeline, or for a shot starting at offset."""
    spans: list[tuple[float, float]] = []
    for start, end in sorted(voices):
        if end <= start or end <= offset:
            continue
        if spans and start <= spans[-1][1] + 1e-6:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    if not spans:
        return None
    # Evaluate after PTS reset. Apply 40 ms attack and 80 ms release *inside* each span.
    clock = f"(t+{offset:.6f})" if offset else "t"
    ramps = [f"clip(min(({clock}-{start:.6f})/0.04,({end:.6f}-{clock})/0.08),0,1)" for start, end in spans]
    return "volume='1-0.7*(" + "+".join(ramps) + ")':eval=frame"


def tail_warnings(spec: TimelineSpec, duration: float) -> list[str]:
    warnings: list[str] = []
    for track, clips in (("配音", spec.voice_clips), ("音效", spec.sfx_clips)):
        for c in clips:
            if c.muted:
                continue
            lost = c.out_sec - c.in_sec - max(0.0, duration - c.start_sec)
            if lost >= 0.0005:
                warnings.append(f"{track}「{c.title or c.clip_id}」超出画面，{lost:.3f} 秒未导出")
    return warnings


def music_segments(
    total: float, media: float, source_in: float, fps: int, loop: bool
) -> Iterator[tuple[float, float, float]]:
    """Quantize absolute loop boundaries instead of accumulating rounded durations.

    Every emitted segment advances by at least one frame, bounded by the project's
    600 s × 30 fps. No fixed repeat count that can truncate a short music bed.
    """
    if media * fps < 1:
        raise ValueError("配乐素材不足一帧，无法导出 FCPXML，请更换较长的配乐")
    frames = round(total * fps)
    cursor = iteration = 0
    while cursor < frames:
        iteration += 1
        boundary = min(frames, round((iteration * media - source_in) * fps))
        if boundary > cursor:
            yield cursor / fps, (boundary - cursor) / fps, source_in if iteration == 1 else 0.0
            cursor = boundary
        if not loop:
            break
