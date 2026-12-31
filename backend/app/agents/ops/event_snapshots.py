"""Node and edge representations for stream events and undo snapshots."""

from __future__ import annotations

from typing import Any

from app.core.canvas_values import _safe_float, _safe_int, _safe_opt_float
from app.models.canvas import CanvasEdge, CanvasNode
from app.services.timeline_spec import strip_timeline_snapshots


def serialize_node_for_sse(n: CanvasNode, *, output: dict[str, Any] | None = None) -> dict[str, Any]:
    updated_at = getattr(n, "updated_at", None)
    return {
        "id": n.id,
        **({"updated_at": updated_at.isoformat()} if updated_at is not None else {}),
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": _safe_float(n.position_x, 0.0),
        "position_y": _safe_float(n.position_y, 0.0),
        "width": _safe_opt_float(n.width),
        "height": _safe_opt_float(n.height),
        "config": dict(n.config or {}),
        "output": strip_timeline_snapshots(dict(n.output or {}) if output is None else output),
        "summary": n.summary or "",
        "version": _safe_int(n.version, 1),
    }


def serialize_edge_for_sse(e: CanvasEdge) -> dict[str, Any]:
    created_at_val = getattr(e, "created_at", None)
    return {
        "id": e.id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
        "created_at": created_at_val.isoformat() if created_at_val is not None else None,
    }


def _node_snapshot(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "canvas_id": n.canvas_id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": _safe_float(n.position_x, 0.0),
        "position_y": _safe_float(n.position_y, 0.0),
        "width": _safe_opt_float(n.width),
        "height": _safe_opt_float(n.height),
        "config": dict(n.config or {}),
        "output": dict(n.output or {}),
        "summary": n.summary or "",
        "version": _safe_int(n.version, 1),
        "updated_at": n.updated_at.isoformat() if n.updated_at else "",
    }


def _edge_snapshot(e: CanvasEdge) -> dict[str, Any]:
    return {
        "id": e.id,
        "canvas_id": e.canvas_id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
    }
