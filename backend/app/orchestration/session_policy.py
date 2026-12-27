"""Read-only decisions about tool completion, task review, and confirmation."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from app.core.pricing import HIGH_COST_APPROVAL_THRESHOLD_CNY


class TaskView(Protocol):
    id: str
    status: str
    target_node_id: str | None
    result_payload: dict[str, Any]
    depends_on: list[str]


def requires_high_cost_approval(estimated_cny: float | int | None) -> bool:
    """Return True when a single generation task exceeds `HIGH_COST_APPROVAL_THRESHOLD_CNY` (¥10.0)."""
    try:
        return float(estimated_cny or 0.0) > float(HIGH_COST_APPROVAL_THRESHOLD_CNY)
    except (TypeError, ValueError):
        return False


def after_tools(reason: str | None, loop_breaker: bool) -> str:
    if reason in ("waiting_generation", "waiting_approval", "cancelled", "budget_exhausted"):
        return reason
    return "loop_breaker" if loop_breaker else "continue"


def should_lower_effort(returns: Iterable[Any]) -> bool:
    texts = [str(item or "") for item in returns]
    return bool(texts) and all(
        not text.startswith(("无法派发生成", "画布操作失败", "预算不足", "派发生成任务")) and "尚未派发" not in text
        for text in texts
    )


def needs_generation_review(
    bg_rows: Sequence[TaskView],
    perceived: Iterable[str],
    steps: Sequence[dict[str, Any]],
    bg_terminal_at_start: set[str],
) -> bool:
    has_in_flight = any(r.status in ("pending", "ready", "running") for r in bg_rows)
    inspected_in_turn = set(perceived)
    for st_item in steps:
        if st_item.get("tool") in ("inspect", "perceive"):
            for nid_s in list(st_item.get("node_ids") or []):
                if nid_s:
                    inspected_in_turn.add(str(nid_s))
    has_unperceived_completed = any(
        r.status == "completed" and (not r.target_node_id or r.target_node_id not in inspected_in_turn) for r in bg_rows
    )
    has_newly_failed = any(r.status == "failed" and r.id not in bg_terminal_at_start for r in bg_rows)

    return has_in_flight or has_unperceived_completed or has_newly_failed


def high_cost_scope(cand_act_rows: Sequence[TaskView]) -> tuple[set[str], set[str]]:
    """Gate seeds and all their downstream dependents, never unrelated tasks."""
    high_cost_seed_ids: set[str] = set()
    for r_act in cand_act_rows:
        if r_act.status not in ("pending", "ready"):
            continue
        pl_act = dict(r_act.result_payload or {})
        if (
            not pl_act.get("provider_task_id")
            and not pl_act.get("explicitly_approved")
            and not pl_act.get("high_cost_approved")
            and (bool(pl_act.get("high_cost_guard")) or requires_high_cost_approval(pl_act.get("estimated_cny")))
        ):
            high_cost_seed_ids.add(r_act.id)

    return high_cost_seed_ids, dependent_scope(cand_act_rows, high_cost_seed_ids)


def dependent_scope(rows: Sequence[TaskView], seeds: set[str]) -> set[str]:
    """Include pending descendants regardless of task order, tolerating repeated edges and cycles."""
    if not seeds:
        return set()
    children: dict[str, list[str]] = {}
    for row in rows:
        if row.status in ("pending", "ready"):
            for parent in row.depends_on or ():
                children.setdefault(parent, []).append(row.id)
    scope = set(seeds)
    stack = list(seeds)
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in scope:
                scope.add(child)
                stack.append(child)
    return scope


def should_resume_review(reason: str | None, active_ids: list[str], promised_ids: list[str]) -> bool:
    """Replacing another approval must honor explicit await_generations commitments."""
    return bool(active_ids) and (
        reason in ("user_steer", "approval_rejected")
        or (reason == "approval_replaced" and not set(active_ids).isdisjoint(promised_ids))
    )


def can_consume_wake(status: str, state: dict[str, Any], reason: str | None, expected_epoch: int) -> bool:
    """Fence duplicates after another initial job, wake, recovery or lease handoff."""
    if status not in ("planning", "running", "queued") or int(state.get("lease_epoch") or 0) != expected_epoch:
        return False
    if reason == "crash_recovery":
        return True
    if reason is None:
        return expected_epoch == 0 and not state.get("pending_wake_reason")
    return status == "running" and state.get("pending_wake_reason") == reason
