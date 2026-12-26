"""Canvas coordinate and timestamp normalization shared by API and agent sessions."""

import math
from datetime import UTC, datetime
from typing import Any


def utc_timestamp(dt: datetime | None) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).timestamp()
    return dt.astimezone(UTC).timestamp()


def finite_coordinate(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val if val is not None else default)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError, OverflowError):
        return default


_MAX_VIEWPORT_DIM = 20000.0
_MAX_VIEWPORT_COORD = 1_000_000.0


def _is_finite_center(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(finite_coordinate(value, math.nan))
    )


def sanitize_viewport_rect(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    raw_x = raw.get("x", 0.0)
    raw_y = raw.get("y", 0.0)
    raw_w = raw.get("w", raw.get("width", 0.0))
    raw_h = raw.get("h", raw.get("height", 0.0))
    if any(isinstance(v, bool) for v in (raw_x, raw_y, raw_w, raw_h)):
        return None
    try:
        x = float(raw_x)
        y = float(raw_y)
        w = float(raw_w)
        h = float(raw_h)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(w) and math.isfinite(h)):
        return None
    if w <= 0.0 or h <= 0.0:
        return None
    clamped_w = min(w, _MAX_VIEWPORT_DIM)
    clamped_h = min(h, _MAX_VIEWPORT_DIM)
    raw_cx = raw.get("cx")
    raw_cy = raw.get("cy")
    has_cx = _is_finite_center(raw_cx)
    has_cy = _is_finite_center(raw_cy)
    x = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, x))
    y = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, y))
    if has_cx:
        cx = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, float(raw_cx)))
        if clamped_w < w:
            x = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, cx - clamped_w / 2.0))
    else:
        cx = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, x + clamped_w / 2.0))
    if has_cy:
        cy = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, float(raw_cy)))
        if clamped_h < h:
            y = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, cy - clamped_h / 2.0))
    else:
        cy = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, y + clamped_h / 2.0))
    return {"x": x, "y": y, "w": clamped_w, "h": clamped_h, "cx": cx, "cy": cy}
