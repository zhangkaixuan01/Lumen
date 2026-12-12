"""Periodic and startup crash-recovery sweep (`recover_orphaned_work`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.core.config import get_settings
from app.core.events import CanvasEvent
from app.core.redis import (
    get_arq_pool,
    get_redis,
    is_node_locked,
    is_run_lease_held,
    set_run_cancelled,
)
from app.models.audit import UsageAuditLog
from app.models.canvas import CanvasNode
from app.models.evals import EvalRun
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.orchestration.approvals import _refresh_changeset_node_timestamps
from app.orchestration.lease import (
    _recompute_task_costs_ssot,
    _safe_publish,
)
from app.orchestration.task_executor import (
    _cascade_cancel_dependents_and_sync_cost,
    _try_wake_run_if_ready,
)

MAX_CRASH_RECOVERY_ATTEMPTS = 3
WAITING_APPROVAL_TTL_HOURS = 24


def _reset_cancelled_node_status(nd: CanvasNode) -> str:
    out = dict(nd.output or {})
    return "done" if bool(out.get("url") or str(out.get("text") or "").strip()) else "idle"


async def _check_node_locked_fail_closed(node_id: str) -> bool:
    try:
        return await is_node_locked(node_id, default_on_error=True)
    except TypeError:
        return await is_node_locked(node_id)


async def _check_run_lease_fail_closed(run_id: str) -> bool:
    try:
        return await is_run_lease_held(run_id, default_on_error=True)
    except TypeError:
        return await is_run_lease_held(run_id)


async def _is_eval_lease_held_fail_closed(eval_run_id: str) -> bool:
    try:
        return bool(await get_redis().exists(f"lumen:lease:eval_run:{eval_run_id}"))
    except Exception:
        return True


async def _is_eval_job_queued_fail_closed(eval_run_id: str) -> bool:
    try:
        return bool(await get_redis().exists(f"arq:job:eval_{eval_run_id}"))
    except Exception:
        return True


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def recover_orphaned_work() -> dict[str, int]:
    """Periodic & startup crash-recovery sweep:
    1. Heal orphaned `running` generation TaskItems (>30s old without Redis node lock).
    2. Re-enqueue stranded `ready` generation TaskItems (>60s old).
    3. Wake `waiting_generation` AgentRuns whose tasks are all terminal.
    4. Resume stale `running` or `planning` AgentRuns (>90s old without Redis lease).
    """
    import app.orchestration.agent_runner as _ar

    factory = _ar.get_session_factory()
    healed_tasks = 0
    resumed_runs = 0
    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(seconds=90)
    ready_cutoff = now - timedelta(seconds=60)
    running_cutoff = now - timedelta(seconds=30)
    done_grace_cutoff = now - timedelta(seconds=60)
    approval_expiry_cutoff = now - timedelta(hours=WAITING_APPROVAL_TTL_HOURS)

    async with factory() as db:
        running_tasks = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.status == "running")
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        orphaned_by_run: dict[tuple[str, str], set[str]] = {}
        healed_task_rows: list[TaskItem] = []
        healed_completed_rows: list[tuple[TaskItem, CanvasNode]] = []
        healed_node_events: list[tuple[str, str | None, str, str]] = []
        for t in running_tasks:
            ts = t.updated_at or t.created_at
            ts_utc = _as_utc(ts) if ts is not None else None
            if ts_utc is not None and ts_utc >= running_cutoff:
                continue
            nd = await db.get(CanvasNode, t.target_node_id) if t.target_node_id else None
            locked = (
                await _check_node_locked_fail_closed(t.target_node_id)
                if t.target_node_id
                else False
            )
            if not locked:
                if nd is not None:
                    await db.refresh(nd)
                    if (
                        nd.status == "done"
                        and nd.updated_at is not None
                        and t.created_at is not None
                        and _as_utc(nd.updated_at) >= _as_utc(t.created_at)
                    ):
                        # If the worker crashed after `execute_node_directly` committed `done`
                        # and released the lock (past the 60s grace window), finalize TaskItem as `completed`
                        # instead of deadlocking forever!
                        if _as_utc(nd.updated_at) >= done_grace_cutoff:
                            continue
                        upd_done = await db.execute(
                            update(TaskItem)
                            .where(TaskItem.id == t.id, TaskItem.status == "running")
                            .values(status="completed", progress=100)
                        )
                        if (upd_done.rowcount or 0) == 1:
                            t.status = "completed"
                            t.progress = 100
                            healed_tasks += 1
                            healed_completed_rows.append((t, nd))
                        continue
                err_msg = "服务中断导致生成任务异常终止"
                upd = await db.execute(
                    update(TaskItem)
                    .where(TaskItem.id == t.id, TaskItem.status == "running")
                    .values(status="failed", error_message=err_msg)
                )
                if (upd.rowcount or 0) == 0:
                    continue
                t.status = "failed"
                t.error_message = err_msg
                healed_tasks += 1
                healed_task_rows.append(t)
                orphaned_by_run.setdefault((t.run_id, t.canvas_id), set()).add(t.id)
                if nd is not None and nd.status in ("generating", "queued"):
                    nd.status = "failed"
                    nd.output = {**dict(nd.output or {}), "error": err_msg}
                    flag_modified(nd, "output")
                    healed_node_events.append((t.canvas_id, t.run_id, nd.id, err_msg))
        if healed_completed_rows:
            await db.commit()
            woke_completed_runs: set[str] = set()
            for ct, cnd in healed_completed_rows:
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=ct.run_id,
                    canvas_id=ct.canvas_id,
                    failed_or_cancelled_ids=set(),
                    reason_prefix="",
                    completed_node_update=(
                        cnd.id,
                        cnd.updated_at.isoformat() if cnd.updated_at else "",
                        int(cnd.version or 1),
                    ),
                )
                await _safe_publish(
                    ct.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=ct.canvas_id,
                        run_id=ct.run_id,
                        node_id=ct.target_node_id,
                        data={
                            "task_id": ct.id,
                            "status": "completed",
                            "progress": 100,
                            "error": None,
                            "agent_name": (ct.result_payload or {}).get("agent_name", "Agent"),
                        },
                    ),
                )
                # Fan-out dependent `pending` tasks now unblocked by this completed task
                run_tasks_all = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(TaskItem.run_id == ct.run_id)
                            .order_by(TaskItem.id.asc())
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                done_ids_run = {x.id for x in run_tasks_all if x.status == "completed"}
                fanout_ids: list[str] = []
                for dep_t in run_tasks_all:
                    if (
                        dep_t.status == "pending"
                        and dep_t.depends_on
                        and ct.id in dep_t.depends_on
                        and all(d in done_ids_run for d in dep_t.depends_on)
                        and not bool((dep_t.result_payload or {}).get("awaiting_approval"))
                    ):
                        prom = await db.execute(
                            update(TaskItem)
                            .where(TaskItem.id == dep_t.id, TaskItem.status == "pending")
                            .values(status="ready")
                        )
                        if (prom.rowcount or 0) == 1:
                            fanout_ids.append(dep_t.id)
                if fanout_ids:
                    await db.commit()
                    try:
                        pool = await get_arq_pool()
                        for fid in fanout_ids:
                            await pool.enqueue_job(
                                "job_execute_generation_task", fid, _job_id=f"gen_{fid}"
                            )
                    except Exception:
                        pass
                if ct.run_id and ct.run_id not in woke_completed_runs:
                    woke_completed_runs.add(ct.run_id)
                    if await _try_wake_run_if_ready(ct.run_id):
                        resumed_runs += 1
        if orphaned_by_run:
            await db.commit()
            for cid, rid, nid, err_msg in healed_node_events:
                await _safe_publish(
                    cid,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=cid,
                        run_id=rid,
                        node_id=nid,
                        data={"status": "failed", "error": err_msg},
                    ),
                )
            for t in healed_task_rows:
                await _safe_publish(
                    t.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=t.canvas_id,
                        run_id=t.run_id,
                        node_id=t.target_node_id,
                        data={
                            "task_id": t.id,
                            "status": "failed",
                            "progress": 0,
                            "error": t.error_message,
                            "agent_name": (t.result_payload or {}).get("agent_name", "Agent"),
                        },
                    ),
                )
            for (rid, cid), bad_tids in orphaned_by_run.items():
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=rid,
                    canvas_id=cid,
                    failed_or_cancelled_ids=bad_tids,
                    reason_prefix="前置任务因服务重启中断",
                )

        # Re-enqueue stranded `ready` tasks whose ARQ job may have been lost (verifying parent Run is alive!)
        ready_tasks = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.status == "ready")
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        cancelled_ready_tasks: list[TaskItem] = []
        cancelled_ready_nodes: list[tuple[str, str, str, str]] = []
        for rt in ready_tasks:
            ts = rt.updated_at or rt.created_at
            if ts is not None and _as_utc(ts) >= ready_cutoff:
                continue
            parent_run = await db.get(AgentRun, rt.run_id) if rt.run_id else None
            if (
                parent_run is None
                or parent_run.status in ("failed", "cancelled")
                or await _ar.is_run_cancelled(rt.run_id)
            ):
                rt.status = "cancelled"
                rt.error_message = "父任务已结束或取消，自动清理排队任务"
                cancelled_ready_tasks.append(rt)
                healed_tasks += 1
                if rt.target_node_id:
                    rnd = await db.get(CanvasNode, rt.target_node_id)
                    if rnd is not None and rnd.status in ("queued", "needs_review"):
                        rnd.status = _reset_cancelled_node_status(rnd)
                        cancelled_ready_nodes.append((rt.canvas_id, rt.run_id, rnd.id, rnd.status))
                continue
            try:
                r_cli = get_redis()
                if not await r_cli.exists(f"arq:job:gen_{rt.id}"):
                    await r_cli.delete(f"arq:retry:gen_{rt.id}")
            except Exception:
                pass
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job(
                    "job_execute_generation_task", rt.id, _job_id=f"gen_{rt.id}"
                )
            except Exception:
                pass
        if cancelled_ready_tasks:
            await db.commit()
            for cid, rid, nid, nst in cancelled_ready_nodes:
                await _safe_publish(
                    cid,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=cid,
                        run_id=rid,
                        node_id=nid,
                        data={"status": nst, "progress": 0, "message": "已自动清理残留排队状态"},
                    ),
                )
            for crt in cancelled_ready_tasks:
                await _safe_publish(
                    crt.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=crt.canvas_id,
                        run_id=crt.run_id,
                        node_id=crt.target_node_id,
                        data={"task_id": crt.id, "status": "cancelled", "progress": 0},
                    ),
                )

        # Unblock `waiting_generation` Runs' fan-in `pending` tasks & wake Runs whose tasks finished
        waiting_runs = list(
            (
                await db.scalars(
                    select(AgentRun)
                    .where(AgentRun.status == "waiting_generation")
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for wr in waiting_runs:
            if await _ar.is_run_cancelled(wr.id):
                continue
            wr_tasks = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.run_id == wr.id)
                        .order_by(TaskItem.id.asc())
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            bad_ids = {t.id for t in wr_tasks if t.status in ("failed", "cancelled")}
            if bad_ids and any(
                t.status in ("pending", "ready")
                and any(dep in bad_ids for dep in list(t.depends_on or []))
                for t in wr_tasks
            ):
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=wr.id,
                    canvas_id=wr.canvas_id,
                    failed_or_cancelled_ids=bad_ids,
                    reason_prefix="前置依赖任务失败或已取消",
                )
                wr_tasks = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(TaskItem.run_id == wr.id)
                            .order_by(TaskItem.id.asc())
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )

            done_ids = {t.id for t in wr_tasks if t.status == "completed"}
            promoted_ids: list[str] = []
            for t in wr_tasks:
                if (
                    t.status == "pending"
                    and not bool((t.result_payload or {}).get("awaiting_approval"))
                    and all(dep in done_ids for dep in list(t.depends_on or []))
                ):
                    prom_res = await db.execute(
                        update(TaskItem)
                        .where(TaskItem.id == t.id, TaskItem.status == "pending")
                        .values(status="ready")
                    )
                    if (prom_res.rowcount or 0) == 1:
                        promoted_ids.append(t.id)
                        healed_tasks += 1
            if promoted_ids:
                await db.commit()
                try:
                    pool = await get_arq_pool()
                    for tid in promoted_ids:
                        await pool.enqueue_job(
                            "job_execute_generation_task", tid, _job_id=f"gen_{tid}"
                        )
                except Exception:
                    pass

            if await _try_wake_run_if_ready(wr.id):
                resumed_runs += 1
            elif (wr.state or {}).get("queued_steers") and not await _check_run_lease_fail_closed(
                wr.id
            ):
                # Recover queued steers left behind on a `waiting_generation` Run (e.g., after a Redis blip)
                is_pg_wr = (
                    db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
                )
                wr_stmt = (
                    select(AgentRun)
                    .where(AgentRun.id == wr.id)
                    .execution_options(populate_existing=True)
                )
                if is_pg_wr:
                    wr_stmt = wr_stmt.with_for_update()
                wr_locked = await db.scalar(wr_stmt)
                if (
                    wr_locked is not None
                    and wr_locked.status == "waiting_generation"
                    and (wr_locked.state or {}).get("queued_steers")
                    and not await _ar.is_run_cancelled(wr_locked.id)
                    and not await _check_run_lease_fail_closed(wr_locked.id)
                ):
                    wr_st = dict(wr_locked.state or {})
                    wr_st["pending_wake_reason"] = "user_steer"
                    wr_locked.status = "running"
                    wr_locked.state = wr_st
                    flag_modified(wr_locked, "state")
                    await db.commit()
                    wr_uid = (wr_st.get("run_config") or {}).get("requester_user_id")
                    try:
                        pool = await get_arq_pool()
                        await pool.enqueue_job("job_run_reception", wr_locked.id, wr_uid, "user_steer")
                        resumed_runs += 1
                    except Exception:
                        pass

        # Heal orphan `CanvasNode.status == "generating"` (>10 min old, no active TaskItem, no Redis lock)
        orphan_node_cutoff = now - timedelta(minutes=10)
        generating_nodes = list(
            (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.status == "generating")
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        orphan_node_events: list[tuple[str, str, str, str]] = []
        for gnd in generating_nodes:
            gts = gnd.updated_at or gnd.created_at
            if gts is not None and _as_utc(gts) >= orphan_node_cutoff:
                continue
            if await _check_node_locked_fail_closed(gnd.id):
                continue
            active_ti = await db.scalar(
                select(TaskItem.id)
                .where(
                    TaskItem.target_node_id == gnd.id,
                    TaskItem.status.in_(("pending", "ready", "running")),
                )
                .limit(1)
            )
            if active_ti is not None:
                continue
            gout = dict(gnd.output or {})
            orphan_err = "后台任务异常中断，已自动解除占用"
            gnd.status = "failed"
            gnd.output = {**gout, "error": orphan_err}
            flag_modified(gnd, "output")
            healed_tasks += 1
            orphan_node_events.append((gnd.canvas_id, gnd.id, gnd.status, orphan_err))
        if orphan_node_events:
            await db.commit()
            for cid, nid, nst, orphan_err in orphan_node_events:
                await _safe_publish(
                    cid,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=cid,
                        node_id=nid,
                        data={
                            "status": nst,
                            "progress": 0,
                            "error": orphan_err,
                            "message": orphan_err,
                        },
                    ),
                )

        # Expire abandoned `waiting_approval` AgentRuns past 24h TTL
        stale_approval_runs = list(
            (
                await db.scalars(
                    select(AgentRun)
                    .where(AgentRun.status == "waiting_approval")
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for ar in stale_approval_runs:
            is_pg_ar = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            ar_stmt = (
                select(AgentRun)
                .where(AgentRun.id == ar.id)
                .execution_options(populate_existing=True)
            )
            if is_pg_ar:
                ar_stmt = ar_stmt.with_for_update()
            ar = await db.scalar(ar_stmt)
            if ar is None or ar.status != "waiting_approval":
                continue
            ar_st = dict(ar.state or {})
            ar_ts_candidates: list[datetime] = []
            ar_hb_raw = str(ar_st.get("heartbeat_at") or "").strip()
            if ar_hb_raw:
                try:
                    ar_ts_candidates.append(_as_utc(datetime.fromisoformat(ar_hb_raw.replace("Z", "+00:00"))))
                except ValueError:
                    pass
            ar_row_ts = ar.updated_at or ar.created_at
            if ar_row_ts is not None:
                ar_ts_candidates.append(_as_utc(ar_row_ts))
            if not ar_ts_candidates or max(ar_ts_candidates) >= approval_expiry_cutoff:
                continue

            exp_msg = f"待审批任务超过 {WAITING_APPROVAL_TTL_HOURS} 小时未确认，已自动过期取消"
            exp_tasks = list(
                (
                    await db.scalars(
                        select(TaskItem).where(
                            TaskItem.run_id == ar.id,
                            TaskItem.status.in_(("pending", "ready")),
                        )
                    )
                ).all()
            )
            exp_reset_nodes: list[CanvasNode] = []
            for et in exp_tasks:
                et.status = "cancelled"
                et.error_message = exp_msg
                healed_tasks += 1
                if et.target_node_id:
                    end = await db.get(CanvasNode, et.target_node_id)
                    if end is not None and end.status in ("queued", "needs_review", "planning"):
                        end.status = _reset_cancelled_node_status(end)
                        exp_reset_nodes.append(end)
            await db.flush()
            _refresh_changeset_node_timestamps(ar_st, exp_reset_nodes)
            ar_st["waiting_approval_task_ids"] = []
            ar_st["queued_steers"] = []
            ar_st["lease_epoch"] = int(ar_st.get("lease_epoch") or 0) + 1
            ar_cost = RunCostTracker.from_dict(ar_st.get("cost"))
            exp_gen, exp_res = await _recompute_task_costs_ssot(db, ar.id)
            ar_cost.generation_cny = exp_gen
            ar_cost.reserved_cny = exp_res
            ar_st["cost"] = ar_cost.to_dict()
            ar.state = ar_st
            ar.status = "cancelled"
            ar.summary = exp_msg
            flag_modified(ar, "state")
            await db.commit()
            try:
                await set_run_cancelled(ar.id)
            except Exception:
                pass
            for et in exp_tasks:
                await _safe_publish(
                    ar.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=ar.canvas_id,
                        run_id=ar.id,
                        node_id=et.target_node_id,
                        data={"task_id": et.id, "status": "cancelled", "progress": 0, "error": exp_msg},
                    ),
                )
            for end in exp_reset_nodes:
                await _safe_publish(
                    ar.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=ar.canvas_id,
                        run_id=ar.id,
                        node_id=end.id,
                        data={"status": end.status, "progress": 0, "message": exp_msg},
                    ),
                )
            await _safe_publish(
                ar.canvas_id,
                CanvasEvent(
                    type="run.cost",
                    canvas_id=ar.canvas_id,
                    run_id=ar.id,
                    thread_id=ar.thread_id,
                    data={"run_id": ar.id, **ar_cost.to_dict()},
                ),
            )
            await _safe_publish(
                ar.canvas_id,
                CanvasEvent(
                    type="run.stopped",
                    canvas_id=ar.canvas_id,
                    run_id=ar.id,
                    thread_id=ar.thread_id,
                    data={
                        "status": "cancelled",
                        "run_id": ar.id,
                        "requester_user_id": (ar_st.get("run_config") or {}).get("requester_user_id"),
                        "reason": "waiting_approval_expired",
                    },
                ),
            )

        # Resume stale `running`/`planning`/`queued` AgentRuns without an active Redis lease (<= 3 retries)
        is_pg_rec = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
        active_run_ids = list(
            (
                await db.scalars(
                    select(AgentRun.id).where(AgentRun.status.in_(("running", "planning", "queued")))
                )
            ).all()
        )
        for cand_rid in active_run_ids:
            if await _ar.is_run_cancelled(cand_rid) or await _check_run_lease_fail_closed(cand_rid):
                continue
            r_stmt = (
                select(AgentRun)
                .where(AgentRun.id == cand_rid)
                .execution_options(populate_existing=True)
            )
            if is_pg_rec:
                r_stmt = r_stmt.with_for_update()
            r = await db.scalar(r_stmt)
            if (
                r is None
                or r.status not in ("running", "planning", "queued")
                or await _ar.is_run_cancelled(r.id)
                or await _check_run_lease_fail_closed(r.id)
            ):
                continue
            st = dict(r.state or {})
            hb_raw = str(st.get("heartbeat_at") or "").strip()
            is_stale = False
            if hb_raw:
                try:
                    hb_dt = datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))
                    is_stale = _as_utc(hb_dt) < stale_cutoff
                except ValueError:
                    is_stale = True
            else:
                row_ts = r.updated_at or r.created_at
                if row_ts is not None:
                    is_stale = _as_utc(row_ts) < stale_cutoff
            if not is_stale:
                continue

            req_uid = (st.get("run_config") or {}).get("requester_user_id")
            epoch = int(st.get("lease_epoch") or 0)
            recovery_count = int(st.get("crash_recovery_count") or 0) + 1
            st["crash_recovery_count"] = recovery_count

            if recovery_count > MAX_CRASH_RECOVERY_ATTEMPTS:
                cap_err = f"任务因连续服务异常中断超过自动恢复上限（{MAX_CRASH_RECOVERY_ATTEMPTS}次），已自动终止。"
                stale_pending = list(
                    (
                        await db.scalars(
                            select(TaskItem).where(
                                TaskItem.run_id == r.id,
                                TaskItem.status.in_(("pending", "ready")),
                            )
                        )
                    ).all()
                )
                cap_reset_nodes: list[CanvasNode] = []
                for spt in stale_pending:
                    spt.status = "cancelled"
                    spt.error_message = cap_err
                    if spt.target_node_id:
                        snd = await db.get(CanvasNode, spt.target_node_id)
                        if snd is not None and snd.status in ("queued", "needs_review"):
                            snd.status = _reset_cancelled_node_status(snd)
                            cap_reset_nodes.append(snd)
                await db.flush()
                _refresh_changeset_node_timestamps(st, cap_reset_nodes)
                cost_obj = RunCostTracker.from_dict(st.get("cost"))
                gen_cny, res_cny = await _recompute_task_costs_ssot(db, r.id)
                cost_obj.generation_cny = gen_cny
                cost_obj.reserved_cny = res_cny
                cost_dict = cost_obj.to_dict()
                st["cost"] = cost_dict
                r.state = st
                r.status = "failed"
                r.summary = cap_err
                flag_modified(r, "state")

                can_insert_msg = bool(r.thread_id) and (
                    await db.scalar(
                        select(Thread.id)
                        .where(Thread.id == r.thread_id)
                        .execution_options(populate_existing=True)
                    )
                ) is not None
                cap_msg_id: str | None = None
                if can_insert_msg and r.thread_id:
                    err_msg_row = Message(
                        thread_id=r.thread_id,
                        sender_role="assistant",
                        content=cap_err,
                        metadata_json={
                            "run_id": r.id,
                            "is_error": True,
                            "error_code": "crash_recovery_limit_exceeded",
                            "steps": list(st.get("steps") or []),
                            "cost_cny": cost_dict["spent_cny"],
                            "cost_breakdown": cost_dict["breakdown"],
                            "budget_cny": cost_obj.budget_cny,
                            "has_unpriced": cost_obj.has_unpriced,
                        },
                    )
                    db.add(err_msg_row)
                    await db.flush()
                    cap_msg_id = err_msg_row.id

                await db.commit()
                for spt in stale_pending:
                    await _safe_publish(
                        r.canvas_id,
                        CanvasEvent(
                            type="task.item.updated",
                            canvas_id=r.canvas_id,
                            run_id=r.id,
                            node_id=spt.target_node_id,
                            data={"task_id": spt.id, "status": "cancelled", "progress": 0},
                        ),
                    )
                for snd in cap_reset_nodes:
                    await _safe_publish(
                        r.canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=r.canvas_id,
                            run_id=r.id,
                            node_id=snd.id,
                            data={"status": snd.status, "progress": 0, "message": cap_err},
                        ),
                    )
                if cap_msg_id and r.thread_id:
                    await _safe_publish(
                        r.canvas_id,
                        CanvasEvent(
                            type="reception.message.done",
                            canvas_id=r.canvas_id,
                            run_id=r.id,
                            thread_id=r.thread_id,
                            data={
                                "id": cap_msg_id,
                                "run_id": r.id,
                                "requester_user_id": req_uid,
                                "reply": cap_err,
                                "entity_links": [],
                                "is_error": True,
                                "error_code": "crash_recovery_limit_exceeded",
                                "steps": list(st.get("steps") or []),
                                "cost_cny": cost_dict["spent_cny"],
                                "cost_breakdown": cost_dict["breakdown"],
                                "budget_cny": cost_obj.budget_cny,
                                "has_unpriced": cost_obj.has_unpriced,
                            },
                        ),
                    )
                await _safe_publish(
                    r.canvas_id,
                    CanvasEvent(
                        type="run.failed",
                        canvas_id=r.canvas_id,
                        run_id=r.id,
                        thread_id=r.thread_id,
                        data={
                            "status": "failed",
                            "run_id": r.id,
                            "requester_user_id": req_uid,
                            "error": cap_err,
                            "error_code": "crash_recovery_limit_exceeded",
                            "message_id": cap_msg_id,
                        },
                    ),
                )
                continue

            r.state = st
            flag_modified(r, "state")
            await db.commit()
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job(
                    "job_run_reception",
                    r.id,
                    req_uid,
                    "crash_recovery",
                    _job_id=f"recover_{r.id}_{epoch}_{recovery_count}",
                )
                resumed_runs += 1
            except Exception:
                pass

        # Sweep stale `running` UsageAuditLog rows left orphaned by worker crashes/OOM kills
        healed_audits = 0
        raw_job_timeout = getattr(get_settings(), "arq_job_timeout_seconds", 2100)
        if (
            isinstance(raw_job_timeout, (int, float))
            and not isinstance(raw_job_timeout, bool)
            and raw_job_timeout > 0
        ):
            job_timeout = int(raw_job_timeout)
        else:
            job_timeout = 2100
        audit_orphan_ttl_sec = max(2400, job_timeout + 300)
        audit_orphan_cutoff = now - timedelta(seconds=audit_orphan_ttl_sec)
        try:
            audit_candidates = list(
                (
                    await db.scalars(
                        select(UsageAuditLog)
                        .where(
                            UsageAuditLog.status == "running",
                            func.coalesce(UsageAuditLog.updated_at, UsageAuditLog.started_at)
                            < audit_orphan_cutoff,
                        )
                        .order_by(UsageAuditLog.started_at.asc())
                        .limit(200)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for a_row in audit_candidates:
                if a_row.node_id and await _check_node_locked_fail_closed(a_row.node_id):
                    continue
                if a_row.run_id and await _check_run_lease_fail_closed(a_row.run_id):
                    continue
                audit_upd = await db.execute(
                    update(UsageAuditLog)
                    .where(
                        UsageAuditLog.id == a_row.id,
                        UsageAuditLog.status == "running",
                    )
                    .values(
                        status="failed",
                        error_code="worker_crash_orphan",
                        error_message="Worker interrupted before completing audit record",
                        completed_at=now,
                    )
                )
                if (audit_upd.rowcount or 0) == 1:
                    healed_audits += 1
            if healed_audits > 0:
                await db.commit()
        except Exception:
            await db.rollback()

        # Sweep orphaned `running`/`cancelling` and stranded `queued` EvalRuns
        healed_eval_runs = 0
        eval_running_cutoff = now - timedelta(seconds=90)
        eval_queued_cutoff = now - timedelta(seconds=120)
        try:
            stale_running_evals = list(
                (
                    await db.scalars(
                        select(EvalRun)
                        .where(
                            EvalRun.status.in_(("running", "cancelling")),
                            func.coalesce(
                                EvalRun.heartbeat_at, EvalRun.updated_at, EvalRun.created_at
                            )
                            < eval_running_cutoff,
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for er in stale_running_evals:
                if await _is_eval_lease_held_fail_closed(er.id):
                    continue
                if er.status == "cancelling":
                    ev_upd = await db.execute(
                        update(EvalRun)
                        .where(
                            EvalRun.id == er.id,
                            EvalRun.status == "cancelling",
                        )
                        .values(
                            status="cancelled",
                            error_message="Eval run cancelled (orphaned cancelling lease)",
                            completed_at=now,
                        )
                    )
                else:
                    ev_upd = await db.execute(
                        update(EvalRun)
                        .where(
                            EvalRun.id == er.id,
                            EvalRun.status == "running",
                        )
                        .values(
                            status="failed",
                            error_message="Eval runner interrupted (orphaned lease)",
                            completed_at=now,
                        )
                    )
                if (ev_upd.rowcount or 0) == 1:
                    healed_eval_runs += 1

            stale_queued_evals = list(
                (
                    await db.scalars(
                        select(EvalRun)
                        .where(
                            EvalRun.status == "queued",
                            func.coalesce(EvalRun.updated_at, EvalRun.created_at)
                            < eval_queued_cutoff,
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for qer in stale_queued_evals:
                if await _is_eval_job_queued_fail_closed(qer.id):
                    continue
                q_upd = await db.execute(
                    update(EvalRun)
                    .where(
                        EvalRun.id == qer.id,
                        EvalRun.status == "queued",
                    )
                    .values(
                        status="failed",
                        error_message="Queued eval job lost before worker pickup",
                        completed_at=now,
                    )
                )
                if (q_upd.rowcount or 0) == 1:
                    healed_eval_runs += 1

            if healed_eval_runs > 0:
                await db.commit()
        except Exception:
            await db.rollback()

    return {
        "healed_tasks": healed_tasks,
        "resumed_runs": resumed_runs,
        "healed_audits": healed_audits,
        "healed_eval_runs": healed_eval_runs,
    }
