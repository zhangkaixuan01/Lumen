"""Modular Canvas Operations package (`serializers`, `spatial`, `changeset`, `batch_executor`)."""

from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.ops.changeset import (
    execute_confirmed_delete,
    revert_run_changeset,
    summarize_changeset,
)
from app.agents.ops.event_snapshots import serialize_edge_for_sse, serialize_node_for_sse
from app.agents.ops.serializers import MODALITY_BADGES, _is_template_authorized
from app.agents.ops.spatial import (
    _compute_semantic_position,
    _find_containing_group,
    _recompute_group_bounds,
)
from app.core.canvas_values import _as_str_list

__all__ = [
    "MODALITY_BADGES",
    "_as_str_list",
    "_compute_semantic_position",
    "_find_containing_group",
    "_is_template_authorized",
    "_recompute_group_bounds",
    "execute_canvas_ops_batch",
    "execute_confirmed_delete",
    "revert_run_changeset",
    "serialize_edge_for_sse",
    "serialize_node_for_sse",
    "summarize_changeset",
]
