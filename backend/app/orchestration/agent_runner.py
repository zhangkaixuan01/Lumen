"""Public facade for the Unified Canvas Agent Orchestrator (`app.orchestration.*`).

Preserves all public & test import paths as well as `acquire_run_lease`,
`renew_run_lease`, `release_run_lease`, `is_run_cancelled`,
`get_canvas_presence_entries`, `get_session_factory`, `MAX_AGENT_STEPS`,
and `publish_canvas_event` monkeypatch targets on this module.
"""

from __future__ import annotations

from app.core.database import get_session_factory
from app.core.redis import (
    acquire_run_lease,
    get_canvas_presence_entries,
    is_run_cancelled,
    publish_canvas_event,
    release_run_lease,
    renew_run_lease,
)
from app.orchestration.approvals import (
    approve_run_pending_generations,
    reject_run_pending_generations,
)
from app.orchestration.lease import (
    MAX_WALL_CLOCK_SECONDS,
    TERMINAL_RUN_STATUSES,
    _recompute_task_costs_ssot,
)
from app.orchestration.recovery import recover_orphaned_work
from app.orchestration.session_runner import run_canvas_agent_session
from app.orchestration.task_executor import execute_generation_task

MAX_AGENT_STEPS = 25

__all__ = [
    "MAX_AGENT_STEPS",
    "MAX_WALL_CLOCK_SECONDS",
    "TERMINAL_RUN_STATUSES",
    "_recompute_task_costs_ssot",
    "acquire_run_lease",
    "approve_run_pending_generations",
    "execute_generation_task",
    "get_canvas_presence_entries",
    "get_session_factory",
    "is_run_cancelled",
    "publish_canvas_event",
    "recover_orphaned_work",
    "reject_run_pending_generations",
    "release_run_lease",
    "renew_run_lease",
    "run_canvas_agent_session",
]
