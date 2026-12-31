"""Reconcile per-run budgets with invocation-level usage, independently of task results."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from app.core.events import CanvasEvent
from app.models.audit import UsageAuditLog
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message

if TYPE_CHECKING:
    from app.agents.deps import RunCostTracker


async def refresh_run_cost(
    db: AsyncSession, run_id: str, cost: RunCostTracker, *, replacing_task_id: str | None = None
) -> None:
    """Replace, never increment, audited amounts. A retry resumes the same audit primary key.

    Distinct invocations of a task can each incur charges (including failed/cancelled
    deliveries). Only a successful media invocation supersedes that task's estimate.
    Pending approval cards do not reserve budget.
    """
    usage = UsageAuditLog
    calls = await db.execute(
        select(
            usage.task_item_id,
            usage.category,
            usage.status,
            usage.cost_basis,
            usage.cost_cny,
            usage.pricing_detail["meter"].as_string(),
        ).where(usage.run_id == run_id)
    )
    settled_tasks: set[str] = set()
    generation = reserved = chat = search = auxiliary = Decimal(0)
    chat_done = chat_open = search_done = pending = estimated = unpriced = False
    chat_incomplete = search_incomplete = False
    for task_id, category, status, basis, amount, meter in calls:
        if status == "running":
            pending = True
            if category == "agent_chat":
                chat_open = True
            # Resuming a vendor poll reopens its original audit. Any charge
            # already metered on that same request is still committed.
            if basis != "exact_usage" or amount <= 0:
                continue
        unknown = basis == "unknown" or meter == "unknown"
        if unknown:
            unpriced = True
        elif basis == "estimated":
            estimated = True
        if category == "agent_chat":
            chat += amount
            chat_done = True
            chat_incomplete |= unknown
        elif category == "web_search":
            search += amount
            search_done = True
            search_incomplete |= unknown
        elif task_id and category in {"image", "video", "audio", "text_gen"}:
            generation += amount
            if status in {"success", "running"} and not unknown:
                settled_tasks.add(task_id)
        else:
            # Includes title generation, VLM inspection and ASR fallback. A task
            # context on an ancillary audit does not settle the media itself.
            auxiliary += amount

    tasks = await db.execute(
        select(
            TaskItem.id,
            TaskItem.status,
            TaskItem.result_payload["estimated_cny"].as_string(),
            TaskItem.result_payload["awaiting_approval"].as_boolean(),
        ).where(TaskItem.run_id == run_id, TaskItem.status.notin_(("failed", "cancelled")))
    )
    unresolved_tasks = False
    for task_id, status, raw_estimate, awaiting_approval in tasks:
        if task_id in settled_tasks:
            continue
        unresolved_tasks = True
        estimate = Decimal(str(raw_estimate or 0))
        if status == "completed":
            generation += estimate
            estimated |= estimate > 0
        elif status in ("pending", "ready", "running") and not awaiting_approval and task_id != replacing_task_id:
            reserved += estimate

    # The main turn writes its audit in finally, AFTER the completion message.
    # Keep streamed token accounting until the final audit can replace it.
    if chat_done:
        # A crashed worker can leave a streamed subtotal but no final usage.
        # Keep the higher subtotal, never add two overlapping measurements.
        logged_chat = round(float(chat) + cost.unaudited_llm_cny, 6)
        cost.llm_cny = max(cost.llm_cny, logged_chat) if chat_incomplete or chat_open else logged_chat
        estimated |= cost.unaudited_llm_cny > 0
    elif not chat_open and cost.llm_cny:
        estimated = True
    # Search is also tracked live by the search tools (and offline eval stubs).
    # Isolate its fallback so reloading a checkpoint never adds VLM cost twice.
    tracked_search = Decimal(str(round(cost.tools_cny - cost.auxiliary_cny, 6)))
    if (not search_done or search_incomplete) and tracked_search > search:
        search = tracked_search
        estimated = True
    cost.auxiliary_cny = float(auxiliary)
    cost.tools_cny = float(search + auxiliary)
    cost.generation_cny = float(generation)
    cost.reserved_cny = float(reserved)
    # A provisional unpriced warning expires when its tasks are settled or skipped.
    cost.has_unpriced = unpriced or (unresolved_tasks and cost.has_unpriced)
    cost.cost_basis = (
        "unpriced" if cost.has_unpriced else "pending" if pending else "estimated" if estimated else "exact_usage"
    )


async def settled_generation_targets(
    db: AsyncSession, run_id: str, state: dict[str, Any]
) -> tuple[list[str], dict[str, int]]:
    """Pair a successful task with its own journal entry, never the current canvas version."""
    successful = await db.execute(
        select(TaskItem.id, TaskItem.target_node_id)
        .where(TaskItem.run_id == run_id, TaskItem.status == "completed", TaskItem.target_node_id.is_not(None))
        .order_by(TaskItem.created_at, TaskItem.id)
    )
    completed = {task_id: node_id for task_id, node_id in successful}
    versions: dict[str, int] = {}
    for entry in state.get("changeset") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "generate":
            continue
        node_id = completed.get(entry.get("task_id"))
        if not node_id or node_id != entry.get("node_id"):
            continue
        version = entry.get("after_version")
        if type(version) is int and version > 0:
            versions[node_id] = version
    return list(dict.fromkeys(completed.values())), versions


async def sync_run_reply_cost(
    db: AsyncSession, run: AgentRun, snapshot: dict[str, Any], *, settlement: dict[str, Any] | None = None
) -> tuple[str | None, bool]:
    """Synchronize the reply under the caller's run lock, even after newer turns."""
    if not run.thread_id:
        return None, False
    interim = Message.metadata_json["interim_steer_reply"].as_boolean()
    reply = await db.scalar(
        select(Message)
        .where(
            Message.thread_id == run.thread_id,
            Message.sender_role.in_(("assistant", "system_stopped")),
            Message.metadata_json["run_id"].as_string() == run.id,
        )
        .order_by(case((interim.is_(True), 1), else_=0), Message.created_at.desc(), Message.id.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if reply is None:
        return None, False
    metadata = {
        **reply.metadata_json,
        "cost_cny": snapshot["spent_cny"],
        "cost_breakdown": snapshot["breakdown"],
        "cost_basis": snapshot["cost_basis"],
        "has_unpriced": snapshot["has_unpriced"],
    }
    state = run.state or {}
    outcomes = state.get("generation_outcomes")
    if outcomes and outcomes != metadata.get("generation_outcomes") and not metadata.get("interim_steer_reply"):
        from app.orchestration.lease import _build_folded_action_log

        metadata["generation_outcomes"] = outcomes
        metadata["folded_action_log"] = _build_folded_action_log(
            state.get("changeset") or [], metadata.get("steps") or [], state.get("pending_confirmations"), outcomes
        )
    if not metadata.get("interim_steer_reply"):
        stopped = reply.sender_role == "system_stopped"
        if (
            outcomes
            and outcomes.get("completed")
            and (stopped or outcomes != reply.metadata_json.get("generation_outcomes"))
        ):
            completed, versions = await settled_generation_targets(db, run.id, state)
            if stopped:
                metadata["selected_node_ids"] = list(
                    dict.fromkeys([*(metadata.get("selected_node_ids") or []), *completed])
                )
            summary = metadata.get("changeset_summary")
            if isinstance(summary, dict):
                ids = sorted(set(summary.get("changed_node_ids") or []) | set(completed))
                metadata["changeset_summary"] = {**summary, "changed_node_ids": ids}
                if versions:
                    metadata["changeset_summary"]["changed_node_versions"] = {
                        **(summary.get("changed_node_versions") or {}),
                        **versions,
                    }
            if settlement is not None and not stopped:
                settlement["settled_node_ids"] = completed
        if settlement is not None:
            if stopped:
                settlement["settled_node_ids"] = metadata.get("selected_node_ids") or []
            summary = metadata.get("changeset_summary")
            if isinstance(summary, dict) and summary.get("changed_node_versions"):
                settlement["settled_node_versions"] = summary["changed_node_versions"]
    if metadata == reply.metadata_json:
        return reply.id, False
    flag_modified(reply, "updated_at")
    reply.metadata_json = metadata
    return reply.id, True


async def reconcile_finished_run(factory: async_sessionmaker[AsyncSession], run_id: str) -> None:
    """Fold a late audit into a finished run and its reply after the audit commit.

    Serialize against the normal writer under the run lock. Active runs are
    reconciled by their own checkpoints and approval gates.
    """
    from app.agents.deps import RunCostTracker
    from app.orchestration.lease import TERMINAL_RUN_STATUSES, _safe_publish

    async with factory() as db:
        status = await db.scalar(select(AgentRun.status).where(AgentRun.id == run_id).with_for_update())
        if status not in TERMINAL_RUN_STATUSES:
            return
        run = await db.get(AgentRun, run_id)
        if run is None:
            return
        state = dict(run.state or {})
        cost = RunCostTracker.from_dict(state.get("cost"))
        await refresh_run_cost(db, run_id, cost)
        snapshot = cost.to_dict()
        settlement: dict[str, Any] = {}
        reply_id, reply_changed = await sync_run_reply_cost(db, run, snapshot, settlement=settlement)
        if state.get("cost") != snapshot:
            run.state = {**state, "cost": snapshot}
            # A delayed bill must not extend the measured runtime or reorder history.
            flag_modified(run, "updated_at")
        elif not reply_changed:
            return
        event = CanvasEvent(
            type="run.cost",
            run_id=run_id,
            canvas_id=run.canvas_id,
            thread_id=run.thread_id,
            data={
                "run_id": run_id,
                "reconciled": True,
                **snapshot,
                "reply_id": reply_id,
                **settlement,
                "generation_outcomes": state.get("generation_outcomes"),
            },
        )
        await db.commit()
    await _safe_publish(event.canvas_id, event)
