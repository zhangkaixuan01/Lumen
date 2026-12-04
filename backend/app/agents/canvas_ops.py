"""Public facade for Canvas Operations, Spatial Layout, and Conflict-Aware Changeset Revert.

Preserves all public & test import paths as well as `is_node_locked` and
`publish_canvas_event` monkeypatch targets while delegating implementation to
`app.agents.ops.*`.
"""

from __future__ import annotations

from app.agents.ops import (
    MODALITY_BADGES,
    _as_str_list,
    _compute_semantic_position,
    _find_containing_group,
    _is_template_authorized,
    _recompute_group_bounds,
    execute_canvas_ops_batch,
    execute_confirmed_delete,
    revert_run_changeset,
    serialize_edge_for_sse,
    serialize_node_for_sse,
    summarize_changeset,
)
from app.core.redis import is_node_locked, publish_canvas_event

__all__ = [
    "MODALITY_BADGES",
    "_as_str_list",
    "_compute_semantic_position",
    "_find_containing_group",
    "_is_template_authorized",
    "_recompute_group_bounds",
    "execute_canvas_ops_batch",
    "execute_confirmed_delete",
    "is_node_locked",
    "publish_canvas_event",
    "revert_run_changeset",
    "serialize_edge_for_sse",
    "serialize_node_for_sse",
    "summarize_changeset",
]
