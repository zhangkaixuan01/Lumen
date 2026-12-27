"""Periodic and startup crash-recovery sweep (`recover_orphaned_work`)."""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, case, cast, func, select, update
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.agents.ops.changeset import is_mcp_confirm_executing_stale
from app.core.config import get_settings
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.redis import (
    _get_eval_redis_sandbox,
    get_arq_pool,
    get_redis,
    is_node_locked,
    is_nodes_locked_batch,
    is_run_cancelled,
    is_run_lease_held,
    is_task_cancelled,
    run_cancel_key,
    run_lease_key,
    set_run_cancelled,
    set_task_cancelled,
)
from app.models.audit import UsageAuditLog
from app.models.canvas import CanvasNode
from app.models.direct_job import DirectJob
from app.models.evals import EvalRun
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.orchestration.approvals import (
    _refresh_changeset_node_timestamps,
    _rollback_rejected_auto_edges,
)
from app.orchestration.lease import (
    _recompute_task_costs_ssot,
    _safe_publish,
    cleanup_run_messages_checkpoints,
    pop_run_messages_checkpoint_meta,
)
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.orchestration.recovery_tasks import stage_video_poll, task_probes, waiting_batches
from app.orchestration.task_executor import (
    MAX_TRANSIENT_GENERATION_RETRIES,
    _cascade_cancel_dependents_and_sync_cost,
    _try_wake_run_if_ready,
)
from app.services.run_costs import reconcile_finished_run

MAX_CRASH_RECOVERY_ATTEMPTS = 3
WAITING_APPROVAL_TTL_HOURS = 24

logger = logging.getLogger(__name__)

_ORIG_IS_NODE_LOCKED = is_node_locked
_ORIG_IS_RUN_LEASE_HELD = is_run_lease_held
_ORIG_IS_RUN_CANCELLED = is_run_cancelled


async def _safe_set_task_cancelled(task_id: str) -> None:
    try:
        await set_task_cancelled(task_id)
    except Exception:
        pass


async def _check_node_locked_fail_closed(node_id: str) -> bool:
    try:
        return await is_node_locked(node_id, default_on_error=True)
    except TypeError:
        return await is_node_locked(node_id)


async def _check_nodes_locked_batch_fail_closed(node_ids: list[str]) -> set[str]:
    """Batch-check Redis node locks in 1 MGET RTT (fail-closed on error); honors monkeypatches."""
    uniq = list(dict.fromkeys(nid for nid in node_ids if nid))
    if not uniq:
        return set()
    if is_node_locked is _ORIG_IS_NODE_LOCKED:
        try:
            return await is_nodes_locked_batch(uniq, default_on_error=True)
        except Exception:
            return set(uniq)
    locked: set[str] = set()
    for nid in uniq:
        if await _check_node_locked_fail_closed(nid):
            locked.add(nid)
    return locked


async def _check_run_lease_fail_closed(run_id: str) -> bool:
    try:
        return await is_run_lease_held(run_id, default_on_error=True)
    except TypeError:
        return await is_run_lease_held(run_id)


async def _filter_active_runs_needing_recovery(
    run_ids: list[str],
    ar_mod: Any,
) -> list[str]:
    """Pipeline Redis cancel + lease checks across candidate active runs in 1 RTT (fail-closed)."""
    uniq = list(dict.fromkeys(rid for rid in run_ids if rid))
    if not uniq:
        return []
    ar_is_cancelled = getattr(ar_mod, "is_run_cancelled", None)
    if (
        _get_eval_redis_sandbox() is None
        and is_run_lease_held is _ORIG_IS_RUN_LEASE_HELD
        and ar_is_cancelled is _ORIG_IS_RUN_CANCELLED
    ):
        try:
            r_cli = get_redis()
            if hasattr(r_cli, "pipeline"):
                async with r_cli.pipeline(transaction=False) as pipe:
                    for rid in uniq:
                        pipe.get(run_cancel_key(rid))
                        pipe.exists(run_lease_key(rid))
                    raw_res = await pipe.execute()
                candidates: list[str] = []
                for idx, rid in enumerate(uniq):
                    cancelled_val = raw_res[idx * 2]
                    lease_exists = raw_res[idx * 2 + 1]
                    if cancelled_val == "1" or bool(lease_exists):
                        continue
                    candidates.append(rid)
                return candidates
        except Exception:
            # Fail-closed on Redis error: do not falsely recover live runs.
            return []
    candidates = []
    for rid in uniq:
        if await ar_mod.is_run_cancelled(rid) or await _check_run_lease_fail_closed(rid):
            continue
        candidates.append(rid)
    return candidates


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


def _cancel_unresolved_confirmations_in_state(
    state: dict[str, Any],
    *,
    now: datetime,
    fallback_requester_user_id: str | None = None,
) -> list[dict[str, Any]]:
    """Transition `pending` and stale `>=45s` `executing` confirmations to `cancelled`."""
    raw_list = list(state.get("pending_confirmations") or [])
    cancelled: list[dict[str, Any]] = []
    for cfm in raw_list:
        if not isinstance(cfm, dict):
            continue
        st_val = str(cfm.get("status") or "").strip().lower()
        if st_val == "pending" or (st_val == "executing" and is_mcp_confirm_executing_stale(cfm, now=now)):
            cfm["status"] = "cancelled"
            cfm.pop("executing_started_at", None)
            cancelled.append(
                {
                    "request_id": str(cfm.get("request_id") or ""),
                    "kind": str(cfm.get("kind") or "delete_nodes").strip() or "delete_nodes",
                    "requester_user_id": (
                        str(cfm.get("requester_user_id") or "").strip() or fallback_requester_user_id
                    ),
                    "titles": list(cfm.get("titles") or []),
                }
            )
    if cancelled:
        state["pending_confirmations"] = raw_list
    return cancelled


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
        running_tasks = await db.execute(
            select(
                TaskItem.id,
                TaskItem.run_id,
                TaskItem.canvas_id,
                TaskItem.target_node_id,
                TaskItem.created_at,
                TaskItem.result_payload["agent_name"].as_string(),
                TaskItem.result_payload["provider_task_id"].as_string(),
            ).where(TaskItem.status == "running", TaskItem.updated_at < running_cutoff)
        )
        poll_candidates: set[str] = set()
        stale_running_snapshots: list[tuple[str, str, str, str | None, datetime | None, str]] = []
        for tid, rid, cid, nid, created, name, provider_id in running_tasks:
            stale_running_snapshots.append((tid, rid, cid, nid, created, name or "Agent"))
            if provider_id:
                poll_candidates.add(tid)
        await release_readonly_tx(db)
        locked_running_nids = await _check_nodes_locked_batch_fail_closed(
            [target_nid for _, _, _, target_nid, _, _ in stale_running_snapshots if target_nid]
        )
        unlocked_running_nids = list(
            dict.fromkeys(
                target_nid
                for _, _, _, target_nid, _, _ in stale_running_snapshots
                if target_nid and target_nid not in locked_running_nids
            )
        )
        running_nodes_by_id: dict[str, CanvasNode] = {}
        if unlocked_running_nids:
            rn_rows = (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.id.in_(unlocked_running_nids))
                    .execution_options(populate_existing=True)
                )
            ).all()
            running_nodes_by_id = {n.id: n for n in rn_rows}
        completed_cand_info: list[tuple[str, str, str, str | None, str, str, str, int]] = []
        failed_cand_info: list[tuple[str, str, str, str | None, str]] = []
        for tid, rid, cid, target_nid, t_created_at, agent_name in stale_running_snapshots:
            locked = target_nid in locked_running_nids if target_nid else False
            if not locked:
                nd = running_nodes_by_id.get(target_nid) if target_nid else None
                if nd is not None:
                    if (
                        nd.status == "done"
                        and nd.updated_at is not None
                        and t_created_at is not None
                        and _as_utc(nd.updated_at) >= _as_utc(t_created_at)
                    ):
                        # If the worker crashed after `execute_node_directly` committed `done`
                        # and released the lock (past the 60s grace window), finalize TaskItem as `completed`
                        # instead of deadlocking forever!
                        if _as_utc(nd.updated_at) >= done_grace_cutoff:
                            continue
                        completed_cand_info.append(
                            (
                                tid,
                                rid,
                                cid,
                                target_nid,
                                agent_name,
                                nd.id,
                                nd.updated_at.isoformat() if nd.updated_at else "",
                                int(nd.version or 1),
                            )
                        )
                        continue
                    if (
                        nd.status == "failed"
                        and nd.updated_at is not None
                        and _as_utc(nd.updated_at) >= done_grace_cutoff
                    ):
                        # Honor the 60s grace window after `direct_runner` commits `failed` and
                        # releases the node lock so `task_executor` can run automatic transient retry.
                        continue
                failed_cand_info.append((tid, rid, cid, target_nid, agent_name))

        # Phase 1a: Commit and handle `healed_completed_rows` in isolation from failed orphans
        healed_completed_rows: list[tuple[str, str, str, str | None, str, str, str, int]] = []
        for item in completed_cand_info:
            tid, rid, cid, target_nid, agent_name, nd_id, nd_ts, nd_ver = item
            upd_done = await db.execute(
                update(TaskItem)
                .where(TaskItem.id == tid, TaskItem.status == "running", TaskItem.updated_at < running_cutoff)
                .values(status="completed", progress=100)
            )
            if (upd_done.rowcount or 0) == 1:
                healed_tasks += 1
                healed_completed_rows.append(item)
        if healed_completed_rows:
            await db.commit()
            woke_completed_runs: set[str] = set()
            for tid, rid, cid, target_nid, agent_name, nd_id, nd_ts, nd_ver in healed_completed_rows:
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=rid,
                    canvas_id=cid,
                    failed_or_cancelled_ids=set(),
                    reason_prefix="",
                    completed_node_update=(nd_id, nd_ts, nd_ver),
                )
                await _safe_publish(
                    cid,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=cid,
                        run_id=rid,
                        node_id=target_nid,
                        data={
                            "task_id": tid,
                            "status": "completed",
                            "progress": 100,
                            "error": None,
                            "agent_name": agent_name,
                        },
                    ),
                )
                # Fan-out dependent `pending` tasks now unblocked by this completed task
                run_tasks_all = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(TaskItem.run_id == rid)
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
                        and tid in dep_t.depends_on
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
                            await pool.enqueue_job("job_execute_generation_task", fid, _job_id=f"gen_{fid}")
                    except Exception:
                        pass
                else:
                    await db.rollback()
                if rid and rid not in woke_completed_runs:
                    woke_completed_runs.add(rid)
                    if await _try_wake_run_if_ready(rid):
                        resumed_runs += 1
        elif db.in_transaction():
            await db.rollback()

        # Only requeue an accepted job with a stable provider identity. The executor requires
        # resume_provider_task_id and never falls back to another vendor submission.
        recovered_polls: set[str] = set()
        for tid, rid, cid, target_nid, _ in failed_cand_info:
            if tid not in poll_candidates or not target_nid or await is_task_cancelled(tid):
                continue
            if not await stage_video_poll(
                db,
                rid,
                tid,
                target_nid,
                running_cutoff,
                max_retries=MAX_TRANSIENT_GENERATION_RETRIES,
                cancelled=await _ar.is_run_cancelled(rid),
            ):
                await db.rollback()
                continue
            await db.commit()
            recovered_polls.add(tid)
            healed_tasks += 1
            await _safe_publish(
                cid,
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=cid,
                    run_id=rid,
                    node_id=target_nid,
                    data={"task_id": tid, "status": "ready", "message": "服务已恢复，正在续查原视频任务"},
                ),
            )
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job("job_execute_generation_task", tid, _job_id=f"gen_{tid}")
            except Exception:
                # The durable ready row is retried by the stranded-job sweep.
                pass

        # Phase 1b: Commit and handle failed orphaned `TaskItem`s in their own transaction
        orphaned_by_run: dict[tuple[str, str], set[str]] = {}
        healed_failed_task_events: list[tuple[str, str, str | None, str, str, str]] = []
        healed_node_events: list[tuple[str, str | None, str, str]] = []
        healed_failed_nodes_by_run: dict[tuple[str, str], list[CanvasNode]] = {}
        err_msg = "服务中断导致生成任务异常终止"
        for tid, rid, cid, target_nid, agent_name in failed_cand_info:
            if tid in recovered_polls:
                continue
            upd = await db.execute(
                update(TaskItem)
                .where(TaskItem.id == tid, TaskItem.status == "running", TaskItem.updated_at < running_cutoff)
                .values(status="failed", error_message=err_msg)
            )
            if (upd.rowcount or 0) == 0:
                continue
            healed_tasks += 1
            healed_failed_task_events.append((cid, rid, target_nid, tid, err_msg, agent_name))
            orphaned_by_run.setdefault((rid, cid), set()).add(tid)
            if target_nid:
                nd_fail = await db.scalar(
                    select(CanvasNode).where(CanvasNode.id == target_nid).execution_options(populate_existing=True)
                )
                if nd_fail is not None and nd_fail.status in ("generating", "queued"):
                    nd_fail.status = "failed"
                    nd_fail.output = {**dict(nd_fail.output or {}), "error": err_msg}
                    flag_modified(nd_fail, "output")
                    healed_node_events.append((cid, rid, nd_fail.id, err_msg))
                    healed_failed_nodes_by_run.setdefault((rid, cid), []).append(nd_fail)
        if orphaned_by_run:
            await db.commit()
            for cid, rid, nid, fail_err in healed_node_events:
                await _safe_publish(
                    cid,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=cid,
                        run_id=rid,
                        node_id=nid,
                        data={"status": "failed", "error": fail_err},
                    ),
                )
            for cid, rid, target_nid, tid, fail_err, agent_name in healed_failed_task_events:
                await _safe_publish(
                    cid,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=cid,
                        run_id=rid,
                        node_id=target_nid,
                        data={
                            "task_id": tid,
                            "status": "failed",
                            "progress": 0,
                            "error": fail_err,
                            "agent_name": agent_name,
                        },
                    ),
                )
            for (rid, cid), bad_tids in orphaned_by_run.items():
                failed_nd_upds = [
                    (
                        fnd.id,
                        fnd.updated_at.isoformat() if fnd.updated_at else "",
                        int(fnd.version or 1),
                    )
                    for fnd in healed_failed_nodes_by_run.get((rid, cid), ())
                ]
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=rid,
                    canvas_id=cid,
                    failed_or_cancelled_ids=bad_tids,
                    reason_prefix="前置任务因服务重启中断",
                    extra_node_updates=failed_nd_upds or None,
                )
        elif db.in_transaction():
            await db.rollback()

        # Re-enqueue stranded `ready` tasks whose ARQ job may have been lost (verifying parent Run is alive!)
        stale_ready_tasks = (
            await db.execute(
                select(
                    TaskItem.id,
                    TaskItem.run_id,
                    TaskItem.updated_at,
                    AgentRun.status.label("parent_status"),
                    TaskItem.result_payload["stop_after_land"].as_boolean().label("stop_after_land"),
                    TaskItem.result_payload["provider_task_id"].as_string().label("provider_task_id"),
                )
                .outerjoin(AgentRun, TaskItem.run_id == AgentRun.id)
                .where(TaskItem.status == "ready", TaskItem.updated_at < ready_cutoff)
                .order_by(TaskItem.id)
            )
        ).all()
        await release_readonly_tx(db)
        cancel_candidates: dict[str, datetime] = {}
        cancelled_ready_nodes: list[tuple[str, str, str, str]] = []
        for rt in stale_ready_tasks:
            parent_status = rt.parent_status
            task_cancelled_rt = await is_task_cancelled(rt.id)
            allow_graceful_resume_rt = (
                parent_status is not None
                and parent_status != "failed"
                and not task_cancelled_rt
                and bool(rt.stop_after_land)
                and bool(str(rt.provider_task_id or "").strip())
            )
            if (
                parent_status is None
                or parent_status == "failed"
                or task_cancelled_rt
                or (
                    (parent_status == "cancelled" or await _ar.is_run_cancelled(rt.run_id))
                    and not allow_graceful_resume_rt
                )
            ):
                cancel_candidates[rt.id] = rt.updated_at
                continue
            try:
                r_cli = get_redis()
                if not await r_cli.exists(f"arq:job:gen_{rt.id}"):
                    await r_cli.delete(f"arq:retry:gen_{rt.id}")
            except Exception:
                pass
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job("job_execute_generation_task", rt.id, _job_id=f"gen_{rt.id}")
            except Exception:
                pass
        # Redis probes and enqueues never share a transaction with mutation locks.
        cancelled_ready_tasks: list[TaskItem] = []
        if cancel_candidates:
            locked_tasks = await db.scalars(
                select(TaskItem)
                .where(TaskItem.id.in_(list(cancel_candidates)), TaskItem.status == "ready")
                .order_by(TaskItem.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            for candidate in locked_tasks:
                if candidate.updated_at != cancel_candidates[candidate.id]:
                    continue
                candidate.status = "cancelled"
                candidate.error_message = "父任务已结束或取消，自动清理排队任务"
                cancelled_ready_tasks.append(candidate)
                healed_tasks += 1
                if candidate.target_node_id:
                    rnd = await db.get(CanvasNode, candidate.target_node_id, populate_existing=True)
                    if rnd is not None and rnd.status in ("queued", "needs_review"):
                        rnd.status = _reset_cancelled_node_status(rnd)
                        cancelled_ready_nodes.append((candidate.canvas_id, candidate.run_id, rnd.id, rnd.status))
        if cancelled_ready_tasks:
            await db.commit()
            for crt in cancelled_ready_tasks:
                await _safe_set_task_cancelled(crt.id)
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
        elif db.in_transaction():
            await db.rollback()

        # Unblock `waiting_generation` Runs' fan-in `pending` tasks & wake Runs whose tasks finished
        is_pg_sweep = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
        async for wr_id, wr_canvas_id, wr_has_steers, active_ids, wr_tasks in waiting_batches(db):
            if await _ar.is_run_cancelled(wr_id):
                continue
            bad_ids = {t.id for t in wr_tasks if t.status in ("failed", "cancelled")}
            if bad_ids and any(
                t.status in ("pending", "ready") and any(dep in bad_ids for dep in list(t.depends_on or []))
                for t in wr_tasks
            ):
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=wr_id,
                    canvas_id=wr_canvas_id,
                    failed_or_cancelled_ids=bad_ids,
                    reason_prefix="前置依赖任务失败或已取消",
                )
                wr_tasks = (await task_probes(db, [wr_id])).get(wr_id, [])

            done_ids = {t.id for t in wr_tasks if t.status == "completed"}
            promoted_ids: list[str] = []
            for t in wr_tasks:
                if (
                    t.status == "pending"
                    and not t.awaiting_approval
                    and all(dep in done_ids for dep in list(t.depends_on or []))
                ):
                    prom_res = await db.execute(
                        update(TaskItem)
                        .where(TaskItem.id == t.id, TaskItem.status == "pending", TaskItem.updated_at == t.updated_at)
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
                        await pool.enqueue_job("job_execute_generation_task", tid, _job_id=f"gen_{tid}")
                except Exception:
                    pass
            elif db.in_transaction():
                await db.rollback()

            blocked = any(t.id in active_ids and t.status in ("pending", "ready", "running") for t in wr_tasks)
            if not blocked and await _try_wake_run_if_ready(wr_id):
                resumed_runs += 1
            elif (
                wr_has_steers
                and not await _ar.is_run_cancelled(wr_id)
                and not await _check_run_lease_fail_closed(wr_id)
            ):
                # Recover queued steers left behind on a `waiting_generation` Run (e.g., after a Redis blip)
                wr_stmt = select(AgentRun).where(AgentRun.id == wr_id).execution_options(populate_existing=True)
                if is_pg_sweep:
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
                    wr_st["heartbeat_at"] = datetime.now(UTC).isoformat()
                    wr_locked.status = "running"
                    wr_locked.state = wr_st
                    flag_modified(wr_locked, "state")
                    await db.commit()
                    wr_uid = (wr_st.get("run_config") or {}).get("requester_user_id")
                    try:
                        pool = await get_arq_pool()
                        await pool.enqueue_job(
                            "job_run_reception",
                            wr_locked.id,
                            wr_uid,
                            "user_steer",
                            expected_epoch=int(wr_st.get("lease_epoch") or 0),
                        )
                        resumed_runs += 1
                    except Exception:
                        pass
                else:
                    await db.rollback()
        if db.in_transaction():
            await db.rollback()

        # Heal orphan `CanvasNode.status == "generating"` (>10 min old, no active TaskItem, no Redis lock)
        orphan_node_cutoff = now - timedelta(minutes=10)
        generating_nodes = list(
            (
                await db.scalars(
                    select(CanvasNode)
                    .where(
                        CanvasNode.status == "generating",
                        func.coalesce(CanvasNode.updated_at, CanvasNode.created_at) < orphan_node_cutoff,
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        stale_gen_nids = [
            str(gnd.id)
            for gnd in generating_nodes
            if (gnd.updated_at or gnd.created_at) is None
            or _as_utc(gnd.updated_at or gnd.created_at) < orphan_node_cutoff
        ]
        await release_readonly_tx(db)
        locked_gen_nids = await _check_nodes_locked_batch_fail_closed(stale_gen_nids)
        unlocked_gen_nids = [nid for nid in stale_gen_nids if nid not in locked_gen_nids]
        orphan_node_events: list[tuple[str, str, str, str]] = []
        if unlocked_gen_nids:
            unlocked_gen_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(
                            CanvasNode.id.in_(unlocked_gen_nids),
                            CanvasNode.status == "generating",
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for gnd in unlocked_gen_nodes:
                # Durable manual jobs have a separate deadline and recovery path.
                if await db.scalar(
                    select(DirectJob.id).where(DirectJob.node_id == gnd.id, DirectJob.status.in_(("running", "queued")))
                ):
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
        elif db.in_transaction():
            await db.rollback()

        # Expire abandoned `waiting_approval` AgentRuns past 24h TTL (filter cutoff in SQL BEFORE `FOR UPDATE`!)
        stale_approval_run_ids = [
            str(rid)
            for rid in (
                await db.scalars(
                    select(AgentRun.id).where(
                        AgentRun.status == "waiting_approval",
                        func.coalesce(AgentRun.updated_at, AgentRun.created_at) < approval_expiry_cutoff,
                    )
                )
            ).all()
        ]
        if db.in_transaction():
            await db.rollback()
        for ar_id in stale_approval_run_ids:
            try:
                is_pg_ar = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
                ar_stmt = select(AgentRun).where(AgentRun.id == ar_id).execution_options(populate_existing=True)
                if is_pg_ar:
                    ar_stmt = ar_stmt.with_for_update()
                ar = await db.scalar(ar_stmt)
                if ar is None or ar.status != "waiting_approval":
                    await db.rollback()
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
                    await db.rollback()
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
                exp_task_ids: set[str] = set()
                exp_node_ids: set[str] = set()
                for et in exp_tasks:
                    et.status = "cancelled"
                    et.error_message = exp_msg
                    exp_task_ids.add(et.id)
                    if et.target_node_id:
                        exp_node_ids.add(str(et.target_node_id))
                        end = await db.get(CanvasNode, et.target_node_id)
                        if end is not None and end.status in ("queued", "needs_review", "planning"):
                            end.status = _reset_cancelled_node_status(end)
                            exp_reset_nodes.append(end)
                await db.flush()
                _refresh_changeset_node_timestamps(ar_st, exp_reset_nodes)
                exp_removed_edge_ids: list[str] = []
                if exp_task_ids or exp_node_ids:
                    if ar_st.get("changeset"):
                        ar_st["changeset"] = [
                            cs
                            for cs in list(ar_st.get("changeset") or [])
                            if not (
                                cs.get("kind") == "generate"
                                and (
                                    cs.get("task_id") in exp_task_ids
                                    if cs.get("task_id")
                                    else cs.get("node_id") in exp_node_ids
                                )
                            )
                        ]
                    exp_removed_edge_ids = await _rollback_rejected_auto_edges(
                        db,
                        canvas_id=ar.canvas_id,
                        state=ar_st,
                        cancelled_tasks=exp_tasks,
                        cancelled_task_ids=exp_task_ids,
                        cancelled_node_ids=exp_node_ids,
                    )
                exp_cp_targets = pop_run_messages_checkpoint_meta(ar_st)
                ar_req_uid = str((ar_st.get("run_config") or {}).get("requester_user_id") or "").strip() or None
                exp_cancelled_cfms = _cancel_unresolved_confirmations_in_state(
                    ar_st,
                    now=now,
                    fallback_requester_user_id=ar_req_uid,
                )
                ar_st["waiting_approval_task_ids"] = []
                ar_st["queued_steers"] = []
                ar_st.pop("in_flight_steers", None)
                ar_st["lease_epoch"] = int(ar_st.get("lease_epoch") or 0) + 1
                ar_cost = RunCostTracker.from_dict(ar_st.get("cost"))
                await _recompute_task_costs_ssot(db, ar.id, ar_cost)
                ar_st["cost"] = ar_cost.to_dict()
                ar.state = ar_st
                ar.status = "cancelled"
                ar.summary = exp_msg
                flag_modified(ar, "state")
                ar_canvas_id = ar.canvas_id
                ar_thread_id = ar.thread_id
                await db.commit()
                healed_tasks += len(exp_task_ids)
                await cleanup_run_messages_checkpoints(ar.id, exp_cp_targets)
                try:
                    await set_run_cancelled(ar.id)
                except Exception:
                    pass
                if exp_removed_edge_ids:
                    await _safe_publish(
                        ar_canvas_id,
                        CanvasEvent(
                            type="canvas.remove",
                            canvas_id=ar_canvas_id,
                            run_id=ar.id,
                            thread_id=ar_thread_id,
                            data={
                                "actor": "agent",
                                "run_id": ar.id,
                                "node_ids": [],
                                "edge_ids": exp_removed_edge_ids,
                            },
                        ),
                    )
                for et in exp_tasks:
                    await _safe_set_task_cancelled(et.id)
                    await _safe_publish(
                        ar_canvas_id,
                        CanvasEvent(
                            type="task.item.updated",
                            canvas_id=ar_canvas_id,
                            run_id=ar.id,
                            node_id=et.target_node_id,
                            data={
                                "task_id": et.id,
                                "status": "cancelled",
                                "progress": 0,
                                "error": exp_msg,
                            },
                        ),
                    )
                for end in exp_reset_nodes:
                    await _safe_publish(
                        ar_canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=ar_canvas_id,
                            run_id=ar.id,
                            node_id=end.id,
                            data={"status": end.status, "progress": 0, "message": exp_msg},
                        ),
                    )
                for c_cfm in exp_cancelled_cfms:
                    if c_cfm["request_id"]:
                        await _safe_publish(
                            ar_canvas_id,
                            CanvasEvent(
                                type="agent.confirm.resolved",
                                canvas_id=ar_canvas_id,
                                run_id=ar.id,
                                thread_id=ar_thread_id,
                                data={
                                    "run_id": ar.id,
                                    "thread_id": ar_thread_id,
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
                            ),
                        )
                await _safe_publish(
                    ar_canvas_id,
                    CanvasEvent(
                        type="run.cost",
                        canvas_id=ar_canvas_id,
                        run_id=ar.id,
                        thread_id=ar_thread_id,
                        data={"run_id": ar.id, **ar_cost.to_dict()},
                    ),
                )
                await _safe_publish(
                    ar_canvas_id,
                    CanvasEvent(
                        type="run.stopped",
                        canvas_id=ar_canvas_id,
                        run_id=ar.id,
                        thread_id=ar_thread_id,
                        data={
                            "status": "cancelled",
                            "run_id": ar.id,
                            "requester_user_id": (ar_st.get("run_config") or {}).get("requester_user_id"),
                            "reason": "waiting_approval_expired",
                        },
                    ),
                )
            except Exception as exc:
                logger.warning(
                    "Skipping stale waiting_approval expiry for run %s due to error: %s",
                    ar_id,
                    exc,
                )
                with contextlib.suppress(Exception):
                    await db.rollback()

        # Resume stale `running`/`planning`/`queued` AgentRuns without an active Redis lease (<= 3 retries)
        is_pg_rec = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
        active_run_ids = [
            str(rid)
            for rid in (
                await db.scalars(select(AgentRun.id).where(AgentRun.status.in_(("running", "planning", "queued"))))
            ).all()
        ]
        if db.in_transaction():
            await db.rollback()
        candidate_recovery_rids = await _filter_active_runs_needing_recovery(active_run_ids, _ar)
        for cand_rid in candidate_recovery_rids:
            if await _ar.is_run_cancelled(cand_rid) or await _check_run_lease_fail_closed(cand_rid):
                continue
            r_stmt = select(AgentRun).where(AgentRun.id == cand_rid).execution_options(populate_existing=True)
            if is_pg_rec:
                r_stmt = r_stmt.with_for_update()
            r = await db.scalar(r_stmt)
            if (
                r is None
                or r.status not in ("running", "planning", "queued")
                or await _ar.is_run_cancelled(r.id)
                or await _check_run_lease_fail_closed(r.id)
            ):
                await db.rollback()
                continue
            st = dict(r.state or {})
            ts_candidates: list[datetime] = []
            hb_raw = str(st.get("heartbeat_at") or "").strip()
            hb_invalid = False
            if hb_raw:
                try:
                    ts_candidates.append(_as_utc(datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))))
                except ValueError:
                    hb_invalid = True
            row_ts = r.updated_at or r.created_at
            if row_ts is not None:
                ts_candidates.append(_as_utc(row_ts))
            is_stale = (max(ts_candidates) < stale_cutoff) if ts_candidates else hb_invalid
            if not is_stale:
                await db.rollback()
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
                cap_cp_targets = pop_run_messages_checkpoint_meta(st)
                cap_cancelled_cfms = _cancel_unresolved_confirmations_in_state(
                    st,
                    now=now,
                    fallback_requester_user_id=str(req_uid or "").strip() or None,
                )
                st["lease_epoch"] = int(st.get("lease_epoch") or 0) + 1
                cost_obj = RunCostTracker.from_dict(st.get("cost"))
                await _recompute_task_costs_ssot(db, r.id, cost_obj)
                cost_dict = cost_obj.to_dict()
                st["cost"] = cost_dict
                r.state = st
                r.status = "failed"
                r.summary = cap_err
                flag_modified(r, "state")

                can_insert_msg = (
                    bool(r.thread_id)
                    and (
                        await db.scalar(
                            select(Thread.id).where(Thread.id == r.thread_id).execution_options(populate_existing=True)
                        )
                    )
                    is not None
                )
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
                            "cost_basis": cost_obj.cost_basis,
                        },
                    )
                    db.add(err_msg_row)
                    await db.flush()
                    cap_msg_id = err_msg_row.id

                await db.commit()
                await cleanup_run_messages_checkpoints(r.id, cap_cp_targets)
                for spt in stale_pending:
                    await _safe_set_task_cancelled(spt.id)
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
                for c_cfm in cap_cancelled_cfms:
                    if c_cfm["request_id"]:
                        await _safe_publish(
                            r.canvas_id,
                            CanvasEvent(
                                type="agent.confirm.resolved",
                                canvas_id=r.canvas_id,
                                run_id=r.id,
                                thread_id=r.thread_id,
                                data={
                                    "run_id": r.id,
                                    "thread_id": r.thread_id,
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
                                "cost_basis": cost_obj.cost_basis,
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
                    expected_epoch=epoch,
                    _job_id=f"recover_{r.id}_{epoch}_{recovery_count}",
                )
                resumed_runs += 1
            except Exception:
                pass

        if db.in_transaction():
            await db.rollback()

        # Sweep stale (`>= 45s`) `executing` confirmations left behind by crashed `/confirm` workers
        try:
            exec_cfm_rids = [
                str(rid)
                for rid in (
                    await db.scalars(
                        select(AgentRun.id)
                        .where(cast(AgentRun.state["pending_confirmations"], String).like('%"executing"%'))
                        .order_by(AgentRun.updated_at.desc())
                        .limit(50)
                    )
                ).all()
            ]
            if db.in_transaction():
                await db.rollback()
            for ec_rid in exec_cfm_rids:
                try:
                    ec_stmt = select(AgentRun).where(AgentRun.id == ec_rid).execution_options(populate_existing=True)
                    if is_pg_rec:
                        ec_stmt = ec_stmt.with_for_update()
                    ec_run = await db.scalar(ec_stmt)
                    if ec_run is None:
                        await db.rollback()
                        continue
                    ec_st = dict(ec_run.state or {})
                    ec_req_uid = str((ec_st.get("run_config") or {}).get("requester_user_id") or "").strip() or None
                    if ec_run.status == "cancelled" or ec_st.get("reverted"):
                        ec_cancelled = _cancel_unresolved_confirmations_in_state(
                            ec_st,
                            now=now,
                            fallback_requester_user_id=ec_req_uid,
                        )
                        if not ec_cancelled:
                            await db.rollback()
                            continue
                        ec_run.state = ec_st
                        flag_modified(ec_run, "state")
                        ec_cid = ec_run.canvas_id
                        ec_tid = ec_run.thread_id
                        await db.commit()
                        for c_cfm in ec_cancelled:
                            if c_cfm["request_id"]:
                                await _safe_publish(
                                    ec_cid,
                                    CanvasEvent(
                                        type="agent.confirm.resolved",
                                        canvas_id=ec_cid,
                                        run_id=ec_rid,
                                        thread_id=ec_tid,
                                        data={
                                            "run_id": ec_rid,
                                            "thread_id": ec_tid,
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
                                    ),
                                )
                    else:
                        ec_cfms = list(ec_st.get("pending_confirmations") or [])
                        reverted_to_pending: list[dict[str, Any]] = []
                        for cfm in ec_cfms:
                            if (
                                isinstance(cfm, dict)
                                and cfm.get("status") == "executing"
                                and is_mcp_confirm_executing_stale(cfm, now=now)
                            ):
                                cfm["status"] = "pending"
                                cfm.pop("executing_started_at", None)
                                cfm["last_error"] = "外部连接器请求中断，可点击重新确认"
                                reverted_to_pending.append(dict(cfm))
                        if not reverted_to_pending:
                            await db.rollback()
                            continue
                        ec_st["pending_confirmations"] = ec_cfms
                        ec_run.state = ec_st
                        flag_modified(ec_run, "state")
                        ec_cid = ec_run.canvas_id
                        ec_tid = ec_run.thread_id
                        await db.commit()
                        for p_cfm in reverted_to_pending:
                            await _safe_publish(
                                ec_cid,
                                CanvasEvent(
                                    type="agent.confirm.request",
                                    canvas_id=ec_cid,
                                    run_id=ec_rid,
                                    thread_id=ec_tid,
                                    data={
                                        "run_id": ec_rid,
                                        "thread_id": ec_tid,
                                        **p_cfm,
                                    },
                                ),
                            )
                except Exception:
                    with contextlib.suppress(Exception):
                        await db.rollback()
        except Exception:
            with contextlib.suppress(Exception):
                await db.rollback()

        # Sweep stale `running` UsageAuditLog rows left orphaned by worker crashes/OOM kills
        healed_audits = 0
        raw_job_timeout = getattr(get_settings(), "arq_job_timeout_seconds", 2100)
        if isinstance(raw_job_timeout, (int, float)) and not isinstance(raw_job_timeout, bool) and raw_job_timeout > 0:
            job_timeout = int(raw_job_timeout)
        else:
            job_timeout = 2100
        audit_orphan_ttl_sec = max(2400, job_timeout + 300)
        audit_orphan_cutoff = now - timedelta(seconds=audit_orphan_ttl_sec)
        try:
            audit_candidates = [
                (str(a_id), str(a_nid) if a_nid else None, str(a_rid) if a_rid else None)
                for a_id, a_nid, a_rid in (
                    await db.execute(
                        select(UsageAuditLog.id, UsageAuditLog.node_id, UsageAuditLog.run_id)
                        .where(
                            UsageAuditLog.status == "running",
                            func.coalesce(UsageAuditLog.updated_at, UsageAuditLog.started_at) < audit_orphan_cutoff,
                        )
                        .order_by(UsageAuditLog.started_at.asc())
                        .limit(200)
                    )
                ).all()
            ]
            if db.in_transaction():
                await db.rollback()
            audit_ids_to_fail: list[str] = []
            for a_id, a_nid, a_rid in audit_candidates:
                if a_nid and await _check_node_locked_fail_closed(a_nid):
                    continue
                if a_rid and await _check_run_lease_fail_closed(a_rid):
                    continue
                audit_ids_to_fail.append(a_id)
            if audit_ids_to_fail:
                # Resume/finish may have won while we checked the Redis leases.
                # Reconcile only the rows we actually closed, after the commit.
                healed_runs = await db.scalars(
                    update(UsageAuditLog)
                    .where(
                        UsageAuditLog.id.in_(audit_ids_to_fail),
                        UsageAuditLog.status == "running",
                        func.coalesce(UsageAuditLog.updated_at, UsageAuditLog.started_at) < audit_orphan_cutoff,
                    )
                    .values(
                        status="failed",
                        error_code="worker_crash_orphan",
                        error_message="Worker interrupted before completing audit record",
                        completed_at=now,
                        # A new audit starts with a zero placeholder. The crash
                        # tells us nothing about whether the provider charged.
                        cost_basis=case(
                            (UsageAuditLog.cost_basis == "zero", "unknown"),
                            else_=UsageAuditLog.cost_basis,
                        ),
                    )
                    .returning(UsageAuditLog.run_id)
                )
                run_ids = list(healed_runs)
                await db.commit()
                healed_audits = len(run_ids)
                for run_id in dict.fromkeys(rid for rid in run_ids if rid):
                    try:
                        await reconcile_finished_run(factory, run_id)
                    except Exception as exc:
                        logger.warning("Orphaned audit cost reconciliation failed for %s: %s", run_id, exc)
            elif db.in_transaction():
                await db.rollback()
        except Exception:
            await db.rollback()

        # Sweep orphaned `running`/`cancelling` and stranded `queued` EvalRuns
        healed_eval_runs = 0
        eval_running_cutoff = now - timedelta(seconds=90)
        eval_queued_cutoff = now - timedelta(seconds=120)
        try:
            stale_running_evals = [
                (str(er_id), str(er_status))
                for er_id, er_status in (
                    await db.execute(
                        select(EvalRun.id, EvalRun.status).where(
                            EvalRun.status.in_(("running", "cancelling")),
                            func.coalesce(EvalRun.heartbeat_at, EvalRun.updated_at, EvalRun.created_at)
                            < eval_running_cutoff,
                        )
                    )
                ).all()
            ]
            stale_queued_evals = [
                str(qer_id)
                for qer_id in (
                    await db.scalars(
                        select(EvalRun.id).where(
                            EvalRun.status == "queued",
                            func.coalesce(EvalRun.updated_at, EvalRun.created_at) < eval_queued_cutoff,
                        )
                    )
                ).all()
            ]
            if db.in_transaction():
                await db.rollback()
            running_evals_to_heal: list[tuple[str, str]] = []
            for er_id, er_status in stale_running_evals:
                if await _is_eval_lease_held_fail_closed(er_id):
                    continue
                running_evals_to_heal.append((er_id, er_status))
            queued_evals_to_heal: list[str] = []
            for qer_id in stale_queued_evals:
                if await _is_eval_job_queued_fail_closed(qer_id):
                    continue
                queued_evals_to_heal.append(qer_id)

            for er_id, er_status in running_evals_to_heal:
                if er_status == "cancelling":
                    ev_upd = await db.execute(
                        update(EvalRun)
                        .where(
                            EvalRun.id == er_id,
                            EvalRun.status == "cancelling",
                            func.coalesce(EvalRun.heartbeat_at, EvalRun.updated_at, EvalRun.created_at)
                            < eval_running_cutoff,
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
                            EvalRun.id == er_id,
                            EvalRun.status == "running",
                            func.coalesce(EvalRun.heartbeat_at, EvalRun.updated_at, EvalRun.created_at)
                            < eval_running_cutoff,
                        )
                        .values(
                            status="failed",
                            error_message="Eval runner interrupted (orphaned lease)",
                            completed_at=now,
                        )
                    )
                if (ev_upd.rowcount or 0) == 1:
                    healed_eval_runs += 1

            for qer_id in queued_evals_to_heal:
                q_upd = await db.execute(
                    update(EvalRun)
                    .where(
                        EvalRun.id == qer_id,
                        EvalRun.status == "queued",
                        func.coalesce(EvalRun.updated_at, EvalRun.created_at) < eval_queued_cutoff,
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
            elif db.in_transaction():
                await db.rollback()
        except Exception:
            await db.rollback()

    return {
        "healed_tasks": healed_tasks,
        "resumed_runs": resumed_runs,
        "healed_audits": healed_audits,
        "healed_eval_runs": healed_eval_runs,
    }
