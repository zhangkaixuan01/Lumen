"""Zero-dependency single-source-of-truth helper for resetting cancelled/reverted node status."""

from __future__ import annotations

from typing import Any


def reset_cancelled_node_status(nd: Any) -> str:
    """Return `'done'` if `nd.output` already holds media/text (including historical versions), else `'idle'`."""
    raw_out = getattr(nd, "output", None)
    out = dict(raw_out) if isinstance(raw_out, dict) else {}
    versions = out.get("versions")
    has_output = bool(
        out.get("url")
        or str(out.get("text") or "").strip()
        or (
            isinstance(versions, list)
            and any(
                isinstance(v, dict) and (v.get("url") or str(v.get("text") or "").strip())
                for v in versions
            )
        )
    )
    return "done" if has_output else "idle"
