"""Normalize canvas coordinates, timestamps and loosely typed model parameters."""

import math
import re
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


def _as_str_list(val: Any) -> list[str]:
    """Normalize scalar string or iterable to a clean `list[str]` (never iterating string chars!)."""
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, (list, tuple, set)):
        out: list[str] = []
        for item in val:
            if item is None:
                continue
            s = str(item).strip()
            if s:
                out.append(s)
        return out
    s = str(val).strip()
    return [s] if s else []


_safe_float = finite_coordinate


def _safe_int(val: Any, default: int = 1) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        m = re.search(r"-?\d+", val)
        if m:
            try:
                return int(m.group(0))
            except (ValueError, TypeError):
                return default
    return default


def _safe_opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError, OverflowError):
        return None
