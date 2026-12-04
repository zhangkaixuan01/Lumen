"""Periodic and startup crash-recovery sweep (`recover_orphaned_work`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm.attributes import flag_modified

from app.core.events import CanvasEvent
from app.core.redis import get_arq_pool, get_redis, is_node_locked, is_run_lease_held
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.lease import _safe_publish
from app.orchestration.task_executor import (
    _cascade_cancel_dependents_and_sync_cost,
    _try_wake_run_if_ready,
)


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
        healed_node_events: list[tuple[str, str | None, str, str]] = []
        for t in running_tasks:
            ts = t.updated_at or t.created_at
            if ts is not None:
                ts_utc = _as_utc(ts)
                if ts_utc >= running_cutoff:
                    continue
            nd = await db.get(CanvasNode, t.target_node_id) if t.target_node_id else None
            if (
                nd is not None
                and nd.status == "done"
                and nd.updated_at is not None
                and t.created_at is not None
                and _as_utc(nd.updated_at) >= _as_utc(t.created_at)
            ):
                continue
            locked = await _check_node_locked_fail_closed(t.target_node_id) if t.target_node_id else False
            if not locked:
                if nd is not None:
                    await db.refresh(nd)
                    if (
                        nd.status == "done"
                        and nd.updated_at is not None
                        and t.created_at is not None
                        and _as_utc(nd.updated_at) >= _as_utc(t.created_at)
                    ):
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

        # Re-enqueue stranded `ready` tasks whose ARQ job may have been lost
        ready_tasks = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.status == "ready")
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for rt in ready_tasks:
            ts = rt.updated_at or rt.created_at
            if ts is not None:
                ts_utc = _as_utc(ts)
                if ts_utc < ready_cutoff:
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

        # Wake any `waiting_generation` Runs whose tasks already finished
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
            if await _try_wake_run_if_ready(wr.id):
                resumed_runs += 1

        # Resume stale `running` or `planning` AgentRuns without an active Redis lease
        active_runs = list(
            (
                await db.scalars(
                    select(AgentRun)
                    .where(AgentRun.status.in_(("running", "planning")))
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for r in active_runs:
            if await _ar.is_run_cancelled(r.id) or await _check_run_lease_fail_closed(r.id):
                continue
            st = dict(r.state or {})
            hb_raw = str(st.get("heartbeat_at") or "")
            is_stale = False
            if hb_raw:
                try:
                    hb_dt = datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))
                    if hb_dt.tzinfo is None:
                        hb_dt = hb_dt.replace(tzinfo=UTC)
                    is_stale = hb_dt < stale_cutoff
                except ValueError:
                    is_stale = True
            else:
                ts = r.updated_at or r.created_at
                if ts is not None:
                    ts_utc = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
                    is_stale = ts_utc < stale_cutoff
            if not is_stale:
                continue
            req_uid = (st.get("run_config") or {}).get("requester_user_id")
            epoch = int(st.get("lease_epoch") or 0)
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job(
                    "job_run_reception",
                    r.id,
                    req_uid,
                    "crash_recovery",
                    _job_id=f"recover_{r.id}_{epoch}",
                )
                resumed_runs += 1
            except Exception:
                pass

    return {"healed_tasks": healed_tasks, "resumed_runs": resumed_runs}
