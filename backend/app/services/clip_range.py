"""Validate the same integer millisecond range that FFmpeg receives."""

from __future__ import annotations

import math


def valid_clip_span(start: float, end: float, *, count: int = 1) -> bool:
    if not math.isfinite(start * 1000) or not math.isfinite(end * 1000):
        return False
    # Match Python's .3f formatting before converting to integer units. For
    # half-milliseconds, rounding only after scaling can change an endpoint.
    return round(round(end, 3) * 1000) - round(round(start, 3) * 1000) >= 200 * count


def clip_window(start: float, end: float | None, duration: float) -> tuple[float, float]:
    stop = duration if end is None else min(duration, end)
    if start < 0 or not valid_clip_span(start, stop):
        raise ValueError("裁剪片段有效时长不能少于 0.2 秒，请检查起止时间范围")
    return round(start, 3), round(stop, 3)
