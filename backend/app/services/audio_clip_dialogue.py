"""Caption metadata for destructive edits and derived audio clips."""

from __future__ import annotations

from typing import Any

from app.orchestration.audio_subtitles import _build_subtitle_markdown, has_timed_raw_subtitle
from app.services.subtitle_timing import (
    SubtitleTimingError,
    has_timing,
    insert_timed_gap,
    slice_timed_track,
    timed_cues,
)

DIALOGUE_FIELDS = (
    "transcript",
    "text",
    "subtitle",
    "subtitle_text",
    "subtitle_srt",
    "subtitle_source_srt",
    "subtitle_srt_url",
    "subtitle_source_srt_url",
    "audio_clip_processed",
    "transcript_reference",
    "subtitle_error",
)


def is_uploaded_audio(output: dict[str, Any], config: dict[str, Any]) -> bool:
    # A file replacement can leave the previous generation prompt in config.
    if str(output.get("source") or "").strip().lower() == "generated":
        return False
    return any(
        isinstance(row, dict) and (row.get("is_uploaded") or str(row.get("source") or "").strip().lower() == "upload")
        for row in (output, config, config.get("params"))
    )


def edited_dialogue(
    output: dict[str, Any],
    *,
    start: float,
    end: float | None,
    duration: float,
    speed: float,
    output_duration: float,
    gap: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Only carry known words. Preserve raw tracks on gain-only edits; remap timed ones on cuts."""
    if abs(speed - 1) < 0.01:  # Same threshold as _run_audio_process_sync.
        speed = 1
    full = start == 0 and (end is None or (duration > 0 and end >= duration - 0.0005))
    result: dict[str, Any] = {"audio_clip_processed": True}
    if full and speed == 1 and gap is None:
        return {**{k: output[k] for k in DIALOGUE_FIELDS if k in output}, **result}

    transcript = str(output.get("transcript") or output.get("text") or "").strip()
    timed_transcript = has_timing(transcript)
    if full and transcript and not timed_transcript:
        result["transcript"] = transcript
    elif transcript:
        # No guessed word offsets. The original text is reference-only, never an ASR hint.
        result["transcript_reference"] = transcript
    elif output.get("transcript_reference"):
        result["transcript_reference"] = output["transcript_reference"]

    for key in ("subtitle_srt", "subtitle_source_srt"):
        track = str(output.get(key) or "").strip()
        try:
            if not track and key == "subtitle_srt":
                if has_timed_raw_subtitle(output.get("subtitle")):
                    track = _build_subtitle_markdown("", raw_subtitle=output["subtitle"], total_duration=duration)
                elif timed_transcript:
                    track = transcript
            if not track or not has_timing(track):
                continue
            shifted = (
                insert_timed_gap(track, duration, *gap)
                if gap
                else slice_timed_track(
                    track, start=start, end=end, speed=speed, duration=duration, output_duration=output_duration
                )
            )
        except SubtitleTimingError:
            # Do not fail the edit or carry corrupt timestamps into the derived node.
            if gap:
                result["subtitle_error"] = "原时间码无法可靠移动，需重新核对字幕。"
            continue
        if shifted:
            result[key] = shifted
            if key == "subtitle_srt" and not result.get("transcript"):
                result["transcript"] = "\n".join(c.text for c in timed_cues(shifted, output_duration))
    return result
