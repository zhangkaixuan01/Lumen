"""Stage cancellation and edits without committing or signalling a worker early."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.events import CanvasEvent
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.services.canvas_access import invalidate_perm_cache
from app.services.post_commit import queue_cancellation, queue_run_checkpoint_cleanup, queue_user_revocation


async def lock_active_runs(
    db: AsyncSession, canvas_ids: Sequence[str], *, thread_id: str | None = None
) -> Sequence[AgentRun]:
    """Lock runs before reading ownership or locking tasks, even for cached instances."""
    stmt = select(AgentRun).where(
        AgentRun.canvas_id.in_(canvas_ids),
        AgentRun.status.in_(("planning", "running", "waiting_generation", "waiting_approval")),
    )
    if thread_id is not None:
        stmt = stmt.where(AgentRun.thread_id == thread_id)
    return (
        await db.scalars(stmt.order_by(AgentRun.id).with_for_update().execution_options(populate_existing=True))
    ).all()


async def cancel_agent_run_in_tx(
    db: AsyncSession,
    run: AgentRun,
    *,
    reason: str = "cancelled",
    actor_user_id: str | None = None,
    task_error_message: str | None = None,
    graceful_land_running: bool = False,
    defer_run_cancel_redis: bool = False,
) -> list[CanvasEvent]:
    """Completely cancel an active AgentRun inside the caller's DB transaction.

    The caller holds the run lock from lock_active_runs or the manual stop
    query through commit. Check the requester only after acquiring that lock.

    Cancels active TaskItems unless `graceful_land_running=True`, in which case running
    calls and accepted jobs between polling attempts are marked `stop_after_land=True` so
    their already-paid output still lands on the canvas node without triggering downstream tasks
    or waking the stopped Agent. Clears queued steers & pending approvals, increments
    `lease_epoch`, recomputes SSOT task costs, and returns SSE events for post-commit publication.

    After commit the caller drains pending effects, including task cancellation markers.
    When `defer_run_cancel_redis=True`, the caller MUST invoke `await set_run_cancelled(run.id)`
    strictly AFTER `await db.commit()` succeeds so workers observing the Redis cancellation flag
    are guaranteed to read committed `stop_after_land=True` rows from PostgreSQL.
    """
    if run.status in ("completed", "failed", "cancelled"):
        return []

    from app.agents.deps import RunCostTracker
    from app.agents.ops.changeset import is_mcp_confirm_executing_stale
    from app.orchestration.approvals import (
        _refresh_changeset_node_timestamps,
        _rollback_rejected_auto_edges,
    )
    from app.orchestration.lease import (
        _recompute_task_costs_ssot,
        pop_run_messages_checkpoint_meta,
    )

    if not defer_run_cancel_redis:
        queue_cancellation(db, "run", run.id)

    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    active_tasks_stmt = (
        select(TaskItem)
        .where(
            TaskItem.run_id == run.id,
            TaskItem.status.in_(("pending", "ready", "running")),
        )
        .order_by(TaskItem.id.asc())
        .execution_options(populate_existing=True)
    )
    if is_pg:
        active_tasks_stmt = active_tasks_stmt.with_for_update()
    active_tasks = list((await db.scalars(active_tasks_stmt)).all())
    reset_nodes: list[CanvasNode] = []
    seen_node_ids: set[str] = set()
    landing_node_ids: set[str] = set()
    cancelled_tasks: list[TaskItem] = []
    unapproved_cancelled_tasks: list[TaskItem] = []
    landing_tasks: dict[str, TaskItem] = {}
    landing_node_events: list[tuple[CanvasNode, int, str]] = []
    # Pass 1: mark in-flight calls (including polling backoff) FIRST so any sibling
    # `pending`/`ready` task for the same node never resets the landing node to `idle`.
    if graceful_land_running:
        for pt in active_tasks:
            pl_land = dict(pt.result_payload or {})
            if pt.status != "running" and not (
                pt.status == "ready"
                and str(pl_land.get("provider_task_id") or "").strip()
                and not pl_land.get("force_abandoned")
                and not pl_land.get("awaiting_approval")
            ):
                continue
            pl_land["stop_after_land"] = True
            pt.result_payload = pl_land
            flag_modified(pt, "result_payload")
            landing_tasks[pt.id] = pt
            if pt.target_node_id and pt.target_node_id not in landing_node_ids:
                nd_land = await db.get(CanvasNode, pt.target_node_id)
                if nd_land is not None:
                    landing_node_ids.add(nd_land.id)
                    seen_node_ids.add(nd_land.id)
                    if nd_land.status in ("generating", "queued"):
                        status = nd_land.status if pt.status == "ready" else "generating"
                        landing_node_events.append((nd_land, int(pt.progress or 50), status))
    # Pass 2: cancel all remaining tasks; skip resetting any node already marked for landing.
    for pt in active_tasks:
        if pt.id in landing_tasks:
            continue
        if bool((pt.result_payload or {}).get("awaiting_approval")):
            unapproved_cancelled_tasks.append(pt)
            pl_c = dict(pt.result_payload or {})
            pl_c["awaiting_approval"] = False
            pt.result_payload = pl_c
            flag_modified(pt, "result_payload")
        pt.status = "cancelled"
        cancelled_tasks.append(pt)
        queue_cancellation(db, "task", pt.id)
        if task_error_message:
            pt.error_message = pt.error_message or task_error_message
        if pt.target_node_id and pt.target_node_id not in seen_node_ids:
            nd = await db.get(CanvasNode, pt.target_node_id)
            if nd is not None and nd.status in (
                "queued",
                "planning",
                "needs_review",
                "generating",
            ):
                nd.status = _reset_cancelled_node_status(nd)
                if nd.status == "idle":
                    nd_cfg = dict(nd.config or {})
                    nd_cfg["last_skip_reason"] = "cancelled"
                    nd.config = nd_cfg
                    flag_modified(nd, "config")
                reset_nodes.append(nd)
                seen_node_ids.add(nd.id)
    await db.flush()

    st = dict(run.state or {})
    _refresh_changeset_node_timestamps(st, reset_nodes)
    cp_targets = pop_run_messages_checkpoint_meta(st)
    st["lease_epoch"] = int(st.get("lease_epoch") or 0) + 1
    st["queued_steers"] = []
    st["waiting_approval_task_ids"] = []
    st["approval_plan_note"] = ""
    removed_auto_edge_ids: list[str] = []
    if unapproved_cancelled_tasks:
        unapproved_tids = {pt.id for pt in unapproved_cancelled_tasks}
        unapproved_nids = {
            str(pt.target_node_id)
            for pt in unapproved_cancelled_tasks
            if pt.target_node_id and pt.target_node_id not in landing_node_ids
        }
        if st.get("changeset"):
            st["changeset"] = [
                cs
                for cs in list(st.get("changeset") or [])
                if not (
                    isinstance(cs, dict)
                    and cs.get("kind") == "generate"
                    and (
                        cs.get("task_id") in unapproved_tids
                        if cs.get("task_id")
                        else cs.get("node_id") in unapproved_nids
                    )
                )
            ]
        removed_auto_edge_ids = await _rollback_rejected_auto_edges(
            db,
            canvas_id=run.canvas_id,
            state=st,
            cancelled_tasks=unapproved_cancelled_tasks,
            cancelled_task_ids=unapproved_tids,
            cancelled_node_ids=unapproved_nids,
        )
        if removed_auto_edge_ids:
            await db.flush()
    run_req_uid_default = str((st.get("run_config") or {}).get("requester_user_id") or "").strip() or None
    pending_cfms: list[dict[str, Any]] = list(st.get("pending_confirmations") or [])
    cancelled_cfms: list[dict[str, Any]] = []
    for cfm in pending_cfms:
        if not isinstance(cfm, dict):
            continue
        cfm_status = str(cfm.get("status") or "").strip().lower()
        if cfm_status == "pending" or (cfm_status == "executing" and is_mcp_confirm_executing_stale(cfm)):
            cfm["status"] = "cancelled"
            cfm.pop("executing_started_at", None)
            cancelled_cfms.append(
                {
                    "request_id": str(cfm.get("request_id") or ""),
                    "kind": str(cfm.get("kind") or "delete_nodes").strip() or "delete_nodes",
                    "requester_user_id": (str(cfm.get("requester_user_id") or "").strip() or run_req_uid_default),
                    "titles": list(cfm.get("titles") or []),
                }
            )
    if cancelled_cfms:
        st["pending_confirmations"] = pending_cfms
    cost_obj = RunCostTracker.from_dict(st.get("cost"))
    await _recompute_task_costs_ssot(db, run.id, cost_obj)
    st["cost"] = cost_obj.to_dict()
    if reason == "manual_stop":
        from app.orchestration.generation_outcomes import generation_outcomes

        st["generation_outcomes"] = await generation_outcomes(db, run.id)
    run.state = st
    run.status = "cancelled"
    flag_modified(run, "state")
    queue_run_checkpoint_cleanup(db, run.id, cp_targets)

    events: list[CanvasEvent] = []
    if removed_auto_edge_ids:
        events.append(
            CanvasEvent(
                type="canvas.remove",
                canvas_id=run.canvas_id,
                run_id=run.id,
                thread_id=run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": run.id,
                    "node_ids": [],
                    "edge_ids": removed_auto_edge_ids,
                },
            )
        )
    for pt in cancelled_tasks:
        events.append(
            CanvasEvent(
                type="task.item.updated",
                canvas_id=run.canvas_id,
                run_id=run.id,
                node_id=pt.target_node_id,
                data={"task_id": pt.id, "status": "cancelled", "progress": 0},
            )
        )
    for lt in landing_tasks.values():
        events.append(
            CanvasEvent(
                type="task.item.updated",
                canvas_id=run.canvas_id,
                run_id=run.id,
                node_id=lt.target_node_id,
                data={
                    "task_id": lt.id,
                    "status": lt.status,
                    "progress": int(lt.progress or 50),
                    "graceful_landing": True,
                },
            )
        )
    for nd in reset_nodes:
        nd_skip_rsn = (nd.config or {}).get("last_skip_reason")
        events.append(
            CanvasEvent(
                type="node.status",
                canvas_id=run.canvas_id,
                run_id=run.id,
                node_id=nd.id,
                data={
                    "status": nd.status,
                    "progress": 0,
                    "message": "已停止",
                    **({"last_skip_reason": nd_skip_rsn} if nd_skip_rsn else {}),
                },
            )
        )
    for nd_land, land_prog, land_status in landing_node_events:
        events.append(
            CanvasEvent(
                type="node.status",
                canvas_id=run.canvas_id,
                run_id=run.id,
                node_id=nd_land.id,
                data={
                    "status": land_status,
                    "progress": land_prog,
                    "message": "已停止后续步骤，正在核对当前任务的提交与结算状态…",
                    "graceful_landing": True,
                },
            )
        )
    for c_cfm in cancelled_cfms:
        if c_cfm["request_id"]:
            events.append(
                CanvasEvent(
                    type="agent.confirm.resolved",
                    canvas_id=run.canvas_id,
                    run_id=run.id,
                    thread_id=run.thread_id,
                    data={
                        "run_id": run.id,
                        "thread_id": run.thread_id,
                        "request_id": c_cfm["request_id"],
                        "kind": c_cfm["kind"],
                        "requester_user_id": c_cfm.get("requester_user_id"),
                        "approved": False,
                        "cancelled": True,
                        "deleted_count": 0,
                        "deleted_ids": [],
                        "deleted_node_ids": [],
                        "titles": c_cfm["titles"],
                    },
                )
            )
    events.append(
        CanvasEvent(
            type="run.cost",
            canvas_id=run.canvas_id,
            run_id=run.id,
            thread_id=run.thread_id,
            data={"run_id": run.id, **cost_obj.to_dict(), "generation_outcomes": st.get("generation_outcomes")},
        )
    )
    req_uid = actor_user_id or (st.get("run_config") or {}).get("requester_user_id")
    stopped_data: dict[str, Any] = {
        "status": "cancelled",
        "run_id": run.id,
    }
    if reason == "manual_stop" and run.thread_id:
        from app.agents.ops.changeset import summarize_changeset

        # A dispatched generation is not proof of a finished write. Its settlement is separate.
        writes = [
            item for item in st.get("changeset") or [] if isinstance(item, dict) and item.get("kind") != "generate"
        ]
        summary = summarize_changeset(writes)
        targets = list(dict.fromkeys(str(item["node_id"]) for item in writes if item.get("node_id")))
        parts = ["已停止后续步骤"]
        if summary["total"]:
            parts.append(f"保留 {summary['total']} 项已写入的改动")
        else:
            parts.append("没有记录到已写入的画布改动")
        if done := st["generation_outcomes"].get("completed"):
            from app.services.run_costs import settled_generation_targets

            completed, versions = await settled_generation_targets(db, run.id, st)
            targets = list(dict.fromkeys([*targets, *completed]))
            summary["changed_node_ids"] = sorted(set(summary["changed_node_ids"]) | set(targets))
            if versions:
                summary.setdefault("changed_node_versions", {}).update(versions)
            parts.append(f"已完成生成 {done} 项")
        if landing_tasks:
            payloads = [t.result_payload or {} for t in landing_tasks.values()]
            accepted = sum(bool(p.get("provider_task_id")) for p in payloads)
            submitting = sum(bool(p.get("submission_started")) and not p.get("provider_task_id") for p in payloads)
            if accepted:
                parts.append(f"{accepted} 项已获供应商受理，继续查询结果，可能计费")
            if submitting:
                parts.append(f"{submitting} 项正在提交或等待响应，可能计费，受理及结算以供应商为准")
            if unconfirmed := len(payloads) - accepted - submitting:
                parts.append(f"{unconfirmed} 项正在停止，提交状态待核对")
        if cancelled_tasks:
            parts.append(f"取消 {len(cancelled_tasks)} 项后续任务")
        if unapproved_cancelled_tasks:
            parts.append(f"其中 {len(unapproved_cancelled_tasks)} 项未批准，未提交")
        content = "。".join(parts) + "。"
        receipt = {
            "changeset_summary": summary,
            "selected_node_ids": targets,
            "run_id": run.id,
            "cost_cny": cost_obj.spent_cny,
            "cost_breakdown": st["cost"]["breakdown"],
            "cost_basis": cost_obj.cost_basis,
            "has_unpriced": cost_obj.has_unpriced,
            "generation_outcomes": st["generation_outcomes"],
        }
        stopped_data.update(receipt, stop_content=content)
        db.add(
            Message(
                id=f"msg_stop_{run.id}"[:64],
                thread_id=run.thread_id,
                sender_role="system_stopped",
                content=content,
                metadata_json=receipt,
            )
        )
    if req_uid:
        stopped_data["requester_user_id"] = req_uid
    if reason and reason != "cancelled":
        stopped_data["reason"] = reason
    if landing_tasks:
        stopped_data["landing_count"] = len(landing_tasks)
        stopped_data["landing_titles"] = [str(lt.title or "生成任务") for lt in list(landing_tasks.values())[:6]]
    events.append(
        CanvasEvent(
            type="run.stopped",
            canvas_id=run.canvas_id,
            run_id=run.id,
            thread_id=run.thread_id,
            data=stopped_data,
        )
    )
    return events


async def cancel_user_runs_on_canvases(
    db: AsyncSession,
    *,
    user_id: str,
    canvas_ids: Sequence[str],
) -> list[CanvasEvent]:
    """Auto-cancel active/`waiting_approval` AgentRuns initiated by `user_id` on `canvas_ids`."""
    cids = [c for c in set(canvas_ids) if c]
    if not user_id or not cids:
        return []

    active_runs = await lock_active_runs(db, cids)
    events: list[CanvasEvent] = []
    for run in active_runs:
        req_uid = ((run.state or {}).get("run_config") or {}).get("requester_user_id")
        if req_uid != user_id:
            continue
        events.extend(
            await cancel_agent_run_in_tx(
                db,
                run,
                reason="access_revoked",
                actor_user_id=user_id,
            )
        )
    queue_user_revocation(db, user_id, "access_revoked")
    invalidate_perm_cache(db)
    return events
