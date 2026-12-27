"""Task cancellation under a run lock, without commit or external effects."""

from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import CanvasEvent
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.node_status_utils import reset_cancelled_node_status
from app.orchestration.session_policy import dependent_scope
from app.services.run_termination import sync_cancelled_run


def prune_cancelled_approval(
    parent_run: AgentRun, st: dict[str, Any], all_tasks: Sequence[TaskItem], bad_ids: set[str]
) -> CanvasEvent | None:
    run_id, canvas_id = parent_run.id, parent_run.canvas_id
    run_transition_event = None
    # Authoritative pruning of `waiting_approval_task_ids` under `AgentRun FOR UPDATE`
    # (removing ALL cascade-cancelled `bad_ids`, not just the root task) and safe exit
    # from `waiting_approval` when zero approval tasks remain.
    prev_wait_ids = [str(wid) for wid in list(st.get("waiting_approval_task_ids") or []) if str(wid or "").strip()]
    active_waiting_approval_set = {
        t.id
        for t in all_tasks
        if t.id not in bad_ids and t.status == "pending" and bool((t.result_payload or {}).get("awaiting_approval"))
    }
    remaining_wait_ids = [wid for wid in prev_wait_ids if wid not in bad_ids and wid in active_waiting_approval_set]
    if bad_ids and (prev_wait_ids or parent_run.status == "waiting_approval"):
        # Repair legacy incomplete lists without disturbing the approval order.
        remaining_wait_ids.extend(sorted(active_waiting_approval_set.difference(remaining_wait_ids)))
        st["waiting_approval_task_ids"] = remaining_wait_ids
        if parent_run.status == "waiting_approval" and not remaining_wait_ids and not active_waiting_approval_set:
            st["approval_plan_note"] = ""
            remaining_active_tasks = [
                t for t in all_tasks if t.id not in bad_ids and t.status in ("pending", "ready", "running")
            ]
            req_uid_tr = (st.get("run_config") or {}).get("requester_user_id")
            if remaining_active_tasks:
                live_ids = [t.id for t in remaining_active_tasks]
                st["active_generation_task_ids"] = list(
                    dict.fromkeys([*list(st.get("active_generation_task_ids") or []), *live_ids])
                )
                parent_run.status = "waiting_generation"
                run_transition_event = CanvasEvent(
                    type="run.waiting_generation",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    thread_id=parent_run.thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": parent_run.thread_id,
                        "pending_task_ids": live_ids,
                        "titles": [t.title for t in remaining_active_tasks],
                    },
                )
            else:
                has_completed_task = any(t.id not in bad_ids and t.status == "completed" for t in all_tasks)
                if has_completed_task:
                    parent_run.status = "completed"
                    run_transition_event = CanvasEvent(
                        type="run.completed",
                        canvas_id=canvas_id,
                        run_id=run_id,
                        thread_id=parent_run.thread_id,
                        data={
                            "status": "completed",
                            "run_id": run_id,
                            "thread_id": parent_run.thread_id,
                            "requester_user_id": req_uid_tr,
                        },
                    )
                else:
                    parent_run.status = "cancelled"
                    run_transition_event = CanvasEvent(
                        type="run.stopped",
                        canvas_id=canvas_id,
                        run_id=run_id,
                        thread_id=parent_run.thread_id,
                        data={
                            "status": "cancelled",
                            "run_id": run_id,
                            "thread_id": parent_run.thread_id,
                            "requester_user_id": req_uid_tr,
                            "reason": "approval_tasks_cancelled",
                        },
                    )
    return run_transition_event


async def prune_task_journal(
    db: AsyncSession,
    canvas_id: str,
    run_id: str,
    st: dict[str, Any],
    all_tasks: list[TaskItem],
    bad_ids: set[str],
    pending_sse: list[tuple[str, CanvasEvent]],
) -> None:
    """Only roll back unchanged automatic links. Fence stale checkpoint merges."""
    from app.agents.ops.edge_rollback import rollback_cancelled_task_edges

    await rollback_cancelled_task_edges(db, canvas_id, run_id, st, all_tasks, bad_ids, pending_sse)
    if st.get("changeset"):
        st["changeset"] = [
            cs
            for cs in list(st.get("changeset") or [])
            if not (
                isinstance(cs, dict) and cs.get("kind") in ("generate", "create_edge") and cs.get("task_id") in bad_ids
            )
        ]
    prev_pruned = [str(t) for t in list(st.get("pruned_changeset_task_ids") or []) if str(t or "").strip()]
    st["pruned_changeset_task_ids"] = list(dict.fromkeys([*prev_pruned, *bad_ids]))[-256:]


_ACTIVE = ("pending", "ready", "running")


def _target_runs(canvas_id: str, targets: Sequence[str]):
    return select(TaskItem.run_id).where(
        TaskItem.canvas_id == canvas_id, TaskItem.target_node_id.in_(targets), TaskItem.status.in_(_ACTIVE)
    )


async def lock_target_runs(db: AsyncSession, canvas_id: str, targets: Sequence[str]) -> Sequence[AgentRun]:
    # A completed run can still own queued background tasks. Acquire the same
    # run lock as settlement *before* canvas/node locks, including those runs.
    return (
        await db.scalars(
            select(AgentRun)
            .where(AgentRun.canvas_id == canvas_id, AgentRun.id.in_(_target_runs(canvas_id, targets)))
            .order_by(AgentRun.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()


async def cancel_deleted_targets(
    db: AsyncSession, canvas_id: str, targets: list[str], runs: Sequence[AgentRun]
) -> tuple[list[str], list[CanvasEvent], list[str]]:
    """Cancel roots, pending descendants and approvals in the graph transaction."""
    from app.orchestration.approvals import _refresh_changeset_node_timestamps

    # A task could be added before we got the canvas lock. Never acquire
    # another run lock in reverse order or cancel an unprotected task.
    affected = set(await db.scalars(_target_runs(canvas_id, targets)))
    if affected.difference(run.id for run in runs):
        raise HTTPException(409, "节点已新增生成任务，请同步后重新确认")
    cancelled: list[str] = []
    events: list[CanvasEvent] = []
    wake: list[str] = []
    for run in runs:
        if run.id not in affected:
            continue
        tasks = (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.canvas_id == canvas_id, TaskItem.run_id == run.id)
                .order_by(TaskItem.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        roots = {t.id for t in tasks if t.target_node_id in targets and t.status in _ACTIVE}
        if not roots:
            continue
        scope = dependent_scope(tasks, roots)
        downstream = set()
        for task in tasks:
            if task.id not in scope:
                continue
            task.status = "cancelled"
            task.progress = 0
            task.error_message = "目标节点已删除" if task.id in roots else "上游节点已删除，已自动取消下游任务"
            if (task.result_payload or {}).get("awaiting_approval"):
                task.result_payload = {**task.result_payload, "awaiting_approval": False}
            if task.target_node_id and task.target_node_id not in targets:
                downstream.add(task.target_node_id)
            cancelled.append(task.id)
            events.append(
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=canvas_id,
                    run_id=run.id,
                    node_id=task.target_node_id,
                    data={"task_id": task.id, "status": "cancelled", "progress": 0, "error": task.error_message},
                )
            )
        await db.flush()
        reset: list[CanvasNode] = []
        if downstream:
            # Leave nodes with another active task alone, including other runs.
            busy = select(TaskItem.target_node_id).where(
                TaskItem.canvas_id == canvas_id, TaskItem.target_node_id.in_(downstream), TaskItem.status.in_(_ACTIVE)
            )
            nodes = await db.scalars(
                select(CanvasNode)
                .where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(downstream),
                    CanvasNode.id.not_in(busy),
                    CanvasNode.status.in_(("queued", "planning", "needs_review")),
                )
                .order_by(CanvasNode.id)
                .with_for_update()
            )
            for nd in nodes:
                nd.status = reset_cancelled_node_status(nd)
                if nd.status == "idle":
                    nd.config = {**(nd.config or {}), "last_skip_reason": "cancelled"}
                reset.append(nd)
                events.append(
                    CanvasEvent(
                        type="node.status",
                        canvas_id=canvas_id,
                        run_id=run.id,
                        node_id=nd.id,
                        data={"status": nd.status, "progress": 0, "message": "上游节点已删除，已取消生成"},
                    )
                )
            await db.flush()
        st = dict(run.state or {})
        _refresh_changeset_node_timestamps(st, reset)
        transition = prune_cancelled_approval(run, st, tasks, scope)
        pending: list[tuple[str, CanvasEvent]] = []
        await prune_task_journal(db, canvas_id, run.id, st, list(tasks), scope, pending)
        events.extend(event for _, event in pending)
        run.state = st
        cost = await sync_cancelled_run(db, run)
        events.append(
            CanvasEvent(type="run.cost", canvas_id=canvas_id, run_id=run.id, thread_id=run.thread_id, data=cost)
        )
        if transition is not None:
            events.append(transition)
        if run.status == "waiting_generation":
            wake.append(run.id)
    return cancelled, events, wake
