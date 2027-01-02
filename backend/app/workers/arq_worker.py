"""ARQ async background worker for the Unified Canvas Agent, async generations & periodic crash recovery.

Every job runs strictly with the *requesting user's* personal API keys — never the canvas owner's
keys and never `.env` fallbacks.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import sys
import tempfile
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import arq
from arq import Retry, cron
from arq.connections import RedisSettings
from sqlalchemy import select, update
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.deps import RunCostTracker
from app.core.config import get_settings
from app.core.database import close_db, get_session_factory
from app.core.events import CanvasEvent
from app.core.installation import DEPLOYED, InstallationError, check_installation
from app.core.redis import (
    acquire_leader_lock,
    close_redis,
    get_arq_pool,
    get_redis,
    is_run_lease_held,
    publish_canvas_event,
    set_task_cancelled,
)
from app.core.runtime_identity import start_runtime
from app.core.user_credentials import resolve_user_registry
from app.models.canvas import CanvasNode
from app.models.direct_job import DirectJob
from app.models.evals import EvalRun
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.orchestration.agent_runner import (
    TERMINAL_RUN_STATUSES,
    _recompute_task_costs_ssot,
    execute_generation_task,
    recover_orphaned_work,
    run_canvas_agent_session,
)
from app.orchestration.direct_runner import (
    ExecutionCancelledError,
    NodeLockBusyError,
    NodeLockLostError,
    execute_node_directly,
)
from app.orchestration.lease import (
    cleanup_run_messages_checkpoints,
    pop_run_messages_checkpoint_meta,
)
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.providers.registry import close_cached_registries, get_model_registry
from app.services import direct_jobs
from app.services.timeline_jobs import (
    cleanup_expired_timeline_previews,
    export_timeline_bundle_job,
    render_timeline_job,
)
from app.services.usage_audit import audit_scope, drain_pending_audit_tasks
from app.storage import get_storage_provider
from app.storage.base import aclose_shared_mirror_http_client
from app.storage.preflight import require_cloud_storage

logger = logging.getLogger(__name__)


async def on_worker_startup(ctx: dict[str, Any]) -> None:
    """Snapshot active AgentSpecVersion and heal orphaned tasks/runs on boot."""

    settings = get_settings()

    if settings.app_env in DEPLOYED:
        require_cloud_storage(settings)
    if settings.app_env != "test":
        try:
            async with get_session_factory()() as db:
                await check_installation(db, settings)
        except InstallationError:
            raise
        except Exception:
            raise InstallationError("Cannot verify worker database. Check DATABASE_URL and migrations.") from None
        try:
            from app.evals.spec_registry import ensure_current_agent_spec_version

            await ensure_current_agent_spec_version()
        except Exception as exc:
            logger.warning("Worker startup AgentSpecVersion snapshot failed: %s", exc)
    try:
        if await acquire_leader_lock("orphan_sweep", ttl_seconds=25):
            await _recover_jobs()
    except Exception:
        logger.exception("Orphan recovery failed")
    if heartbeat := start_runtime("worker", settings, worker_pool=ctx.get("redis")):
        ctx["runtime_heartbeat"] = heartbeat


async def _recover_jobs() -> None:
    try:
        async with get_session_factory()() as db:
            await direct_jobs.recover(db)
    except Exception:
        logger.exception("Direct generation recovery failed")
    await recover_orphaned_work()


async def cron_recover_orphaned_work(ctx: dict[str, Any]) -> None:
    """Periodic 45s leader-locked sweep catching fast worker restarts (<90s lease TTL) & multi-worker crashes."""
    try:
        if await acquire_leader_lock("orphan_sweep", ttl_seconds=40):
            await _recover_jobs()
    except Exception:
        logger.exception("Orphan recovery failed")


async def cron_recover_canvas_edits(ctx: dict[str, Any]) -> None:
    from app.services.canvas_edits import sweep_canvas_edits
    from app.services.timeline_jobs import recover_stale_timeline_jobs

    if await acquire_leader_lock("canvas_edit_sweep", ttl_seconds=40):
        await recover_stale_timeline_jobs()
        async with get_session_factory()() as db:
            await sweep_canvas_edits(db)


async def cron_cleanup_timeline_previews(ctx: dict[str, Any]) -> dict[str, int]:
    """Hourly sweep deleting >24h 480p timeline preview MP4s & bundle ZIPs tracked in `timeline:previews`."""
    from app.storage.media import recover_render_uploads

    try:
        await recover_render_uploads(get_storage_provider(), get_session_factory())
    except Exception:
        logger.exception("Render upload recovery failed")
    try:
        return await cleanup_expired_timeline_previews()
    except Exception as exc:
        logger.warning("cron_cleanup_timeline_previews failed: %s", exc)
        return {"deleted": 0, "failed": 0}


async def _close_storage_provider() -> None:
    storage_provider = get_storage_provider()
    aclose_fn = getattr(storage_provider, "aclose", None)
    if callable(aclose_fn):
        await aclose_fn()


async def on_worker_shutdown(ctx: dict[str, Any]) -> None:
    if heartbeat := ctx.pop("runtime_heartbeat", None):
        await heartbeat.close()
    for cleanup in (
        lambda: drain_pending_audit_tasks(timeout_sec=5.0),
        close_cached_registries,
        lambda: get_model_registry().aclose(),
        _close_storage_provider,
        aclose_shared_mirror_http_client,
        close_redis,
        close_db,
    ):
        try:
            await cleanup()
        except Exception as exc:
            logger.warning("Worker shutdown cleanup step failed: %s", exc)


async def _check_run_lease_fail_closed(run_id: str) -> bool:
    try:
        return await is_run_lease_held(run_id, default_on_error=True)
    except TypeError:
        return await is_run_lease_held(run_id)


async def job_run_reception(
    ctx: dict[str, Any],
    run_id: str,
    user_id: str | None = None,
    resume_reason: str | None = None,
    busy_retry: int = 0,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    factory = get_session_factory()
    async with factory() as db:
        run = await db.scalar(select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True))
        if run is None:
            return {"status": "not_found", "run_id": run_id}
        if run.status in TERMINAL_RUN_STATUSES:
            return {"status": run.status, "run_id": run_id}
        from app.orchestration.session_policy import can_consume_wake

        if expected_epoch is None:
            # Initial jobs always own epoch zero. Legacy wake jobs still have to match their wake reason.
            expected_epoch = int((run.state or {}).get("lease_epoch") or 0) if resume_reason else 0
        if not can_consume_wake(run.status, run.state or {}, resume_reason, expected_epoch):
            return {"status": "lease_superseded", "run_id": run_id}
        run_cfg = dict((run.state or {}).get("run_config") or {})
        req_uid = user_id or run_cfg.get("requester_user_id")
        run_client_ip = (run.state or {}).get("client_ip")
        models = await resolve_user_registry(db, req_uid)
        try:
            with audit_scope(
                user_id=req_uid,
                canvas_id=run.canvas_id,
                thread_id=run.thread_id,
                run_id=run_id,
                client_ip=run_client_ip,
            ):
                res = await run_canvas_agent_session(
                    db=db,
                    run=run,
                    models=models,
                    storage=get_storage_provider(),
                    requester_user_id=req_uid,
                    resume_reason=resume_reason,
                    expected_epoch=expected_epoch,
                    allow_sandbox=False,
                )
            # If a wake-up job briefly collided with a releasing lease, retry gently up to 4 times
            if res.get("status") == "lease_busy" and busy_retry < 4:
                try:
                    pool = await get_arq_pool()
                    await pool.enqueue_job(
                        "job_run_reception",
                        run_id,
                        req_uid,
                        resume_reason,
                        busy_retry + 1,
                        expected_epoch=expected_epoch,
                        _defer_by=2,
                    )
                except Exception:
                    pass
            return res
        except Retry:
            raise
        except Exception as exc:
            logger.exception("Unhandled error in job_run_reception for run_id=%s", run_id)
            await db.rollback()
            err_summary = str(exc)[:400]
            # Only mark `failed` if no other worker holds a live lease and status is still non-terminal!
            if not await _check_run_lease_fail_closed(run_id):
                is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
                r_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
                if is_pg:
                    r_stmt = r_stmt.with_for_update()
                fresh_run = await db.scalar(r_stmt)
                if fresh_run is None:
                    return {"status": "not_found", "run_id": run_id}
                if fresh_run.status in TERMINAL_RUN_STATUSES:
                    return {"status": fresh_run.status, "run_id": run_id, "error": err_summary}

                if (
                    fresh_run.status != "running"
                    or int((fresh_run.state or {}).get("lease_epoch") or 0) != expected_epoch + 1
                ):
                    return {"status": "lease_superseded", "run_id": run_id}
                stranded_tasks = list(
                    (
                        await db.scalars(
                            select(TaskItem).where(
                                TaskItem.run_id == run_id,
                                TaskItem.status.in_(("pending", "ready")),
                            )
                        )
                    ).all()
                )
                stranded_nids = list(
                    dict.fromkeys(str(st_task.target_node_id) for st_task in stranded_tasks if st_task.target_node_id)
                )
                stranded_nodes_by_id: dict[str, CanvasNode] = {}
                if stranded_nids:
                    sn_rows = (await db.scalars(select(CanvasNode).where(CanvasNode.id.in_(stranded_nids)))).all()
                    stranded_nodes_by_id = {n.id: n for n in sn_rows}
                reset_nodes: list[CanvasNode] = []
                for st_task in stranded_tasks:
                    st_task.status = "cancelled"
                    st_task.error_message = f"后台任务异常终止：{err_summary[:180]}"
                    if st_task.target_node_id:
                        snd = stranded_nodes_by_id.get(str(st_task.target_node_id))
                        if snd is not None and snd.status in ("queued", "needs_review", "planning"):
                            snd.status = _reset_cancelled_node_status(snd)
                            reset_nodes.append(snd)
                await db.flush()

                st = dict(fresh_run.state or {})
                cp_targets = pop_run_messages_checkpoint_meta(st)
                cost_obj = RunCostTracker.from_dict(st.get("cost"))
                await _recompute_task_costs_ssot(db, run_id, cost_obj)
                cost_dict = cost_obj.to_dict()
                st["cost"] = cost_dict
                st["queued_steers"] = []
                st["waiting_approval_task_ids"] = []
                st["lease_epoch"] = int(st.get("lease_epoch") or 0) + 1
                fresh_run.state = st
                fresh_run.status = "failed"
                fresh_run.summary = err_summary
                flag_modified(fresh_run, "state")

                friendly_err = f"任务执行遇到未预期的后台异常：{err_summary[:300]}"
                can_insert_msg = (
                    bool(fresh_run.thread_id)
                    and (
                        await db.scalar(
                            select(Thread.id)
                            .where(Thread.id == fresh_run.thread_id)
                            .execution_options(populate_existing=True)
                        )
                    )
                    is not None
                )
                err_msg_id: str | None = None
                if can_insert_msg and fresh_run.thread_id:
                    err_msg_row = Message(
                        thread_id=fresh_run.thread_id,
                        sender_role="assistant",
                        content=friendly_err,
                        metadata_json={
                            "run_id": fresh_run.id,
                            "is_error": True,
                            "error_code": "worker_unhandled_error",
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
                    err_msg_id = err_msg_row.id

                await db.commit()
                await cleanup_run_messages_checkpoints(fresh_run.id, cp_targets)
                for st_task in stranded_tasks:
                    try:
                        await set_task_cancelled(st_task.id)
                    except Exception:
                        pass
                    try:
                        await publish_canvas_event(
                            fresh_run.canvas_id,
                            CanvasEvent(
                                type="task.item.updated",
                                canvas_id=fresh_run.canvas_id,
                                run_id=fresh_run.id,
                                node_id=st_task.target_node_id,
                                data={"task_id": st_task.id, "status": "cancelled", "progress": 0},
                            ),
                        )
                    except Exception:
                        pass
                for snd in reset_nodes:
                    try:
                        await publish_canvas_event(
                            fresh_run.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=fresh_run.canvas_id,
                                run_id=fresh_run.id,
                                node_id=snd.id,
                                data={"status": snd.status, "progress": 0, "message": friendly_err},
                            ),
                        )
                    except Exception:
                        pass
                try:
                    await publish_canvas_event(
                        fresh_run.canvas_id,
                        CanvasEvent(
                            type="run.cost",
                            canvas_id=fresh_run.canvas_id,
                            run_id=fresh_run.id,
                            thread_id=fresh_run.thread_id,
                            data={"run_id": fresh_run.id, **cost_dict},
                        ),
                    )
                except Exception:
                    pass
                if err_msg_id and fresh_run.thread_id:
                    try:
                        await publish_canvas_event(
                            fresh_run.canvas_id,
                            CanvasEvent(
                                type="reception.message.done",
                                canvas_id=fresh_run.canvas_id,
                                run_id=fresh_run.id,
                                thread_id=fresh_run.thread_id,
                                data={
                                    "id": err_msg_id,
                                    "run_id": fresh_run.id,
                                    "requester_user_id": req_uid,
                                    "reply": friendly_err,
                                    "entity_links": [],
                                    "is_error": True,
                                    "error_code": "worker_unhandled_error",
                                    "steps": list(st.get("steps") or []),
                                    "cost_cny": cost_dict["spent_cny"],
                                    "cost_breakdown": cost_dict["breakdown"],
                                    "budget_cny": cost_obj.budget_cny,
                                    "has_unpriced": cost_obj.has_unpriced,
                                    "cost_basis": cost_obj.cost_basis,
                                },
                            ),
                        )
                    except Exception:
                        pass
                try:
                    await publish_canvas_event(
                        fresh_run.canvas_id,
                        CanvasEvent(
                            type="run.failed",
                            canvas_id=fresh_run.canvas_id,
                            run_id=fresh_run.id,
                            thread_id=fresh_run.thread_id,
                            data={
                                "status": "failed",
                                "run_id": fresh_run.id,
                                "requester_user_id": req_uid,
                                "error": friendly_err,
                                "error_code": "worker_unhandled_error",
                                "message_id": err_msg_id,
                            },
                        ),
                    )
                except Exception:
                    pass
                return {"status": "failed", "run_id": run_id, "error": err_summary}
            return {"status": "lease_held_error", "run_id": run_id, "error": err_summary}


async def job_execute_generation_task(ctx: dict[str, Any], task_id: str) -> dict[str, Any]:
    task_uid: str | None = None
    task_cid: str | None = None
    task_nid: str | None = None
    task_rid: str | None = None
    task_tid: str | None = None
    task_ip: str | None = None
    try:
        factory = get_session_factory()
        async with factory() as db:
            t_row = await db.get(TaskItem, task_id)
            if t_row is not None:
                task_cid = t_row.canvas_id
                task_nid = t_row.target_node_id
                task_rid = t_row.run_id
                pl = dict(t_row.result_payload or {})
                task_uid = pl.get("requester_user_id")
                task_tid = pl.get("thread_id")
                if t_row.run_id:
                    parent_run = await db.get(AgentRun, t_row.run_id)
                    if parent_run is not None:
                        st = dict(parent_run.state or {})
                        task_ip = st.get("client_ip")
                        if not task_tid:
                            task_tid = parent_run.thread_id
                        if not task_uid:
                            task_uid = (st.get("run_config") or {}).get("requester_user_id")
    except Exception:
        pass
    try:
        job_try = max(1, int(ctx.get("job_try") or 1))
    except (TypeError, ValueError):
        job_try = 1
    with audit_scope(
        user_id=task_uid,
        canvas_id=task_cid,
        node_id=task_nid,
        thread_id=task_tid,
        run_id=task_rid,
        task_item_id=task_id,
        client_ip=task_ip,
    ):
        return await execute_generation_task(task_id=task_id, job_try=job_try)


def _decode_redis_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="ignore").strip()
    return str(val).strip()


async def job_execute_node_direct(
    ctx: dict[str, Any],
    node_id: str,
    prompt: str,
    model_spec: str | None = None,
    params: dict[str, Any] | None = None,
    user_id: str | None = None,
    client_ip: str | None = None,
    exec_nonce: str | None = None,
    direct_job_id: str | None = None,
    poll_only: bool = False,
) -> dict[str, Any]:
    """Manual fast-path execution ('自己写提示词') — executes prompt verbatim without Agent rewrite."""
    if poll_only and not direct_job_id:
        return {"status": "skipped", "node_id": node_id}
    created_at = None
    if direct_job_id:
        async with get_session_factory()() as db:
            created_at = await direct_jobs.claim(db, direct_job_id, node_id, user_id)
            if created_at is None:
                return {"status": "skipped", "node_id": node_id}
    clean_nonce = (exec_nonce or "").strip() or None
    nonce_key = f"lumen:node_direct_nonce:{node_id}"
    bare_cancel_key = f"lumen:cancel:node_direct:{node_id}"
    nonce_cancel_key = f"lumen:cancel:node_direct:{node_id}:{clean_nonce}" if clean_nonce else None

    async def _direct_cancel_check() -> bool:
        if direct_job_id:
            async with get_session_factory()() as check_db:
                return (
                    await check_db.scalar(
                        select(DirectJob.status).where(DirectJob.id == direct_job_id, DirectJob.node_id == node_id)
                    )
                    != "running"
                )
        try:
            rds = get_redis()
            if nonce_cancel_key is not None:
                if _decode_redis_str(await rds.get(nonce_cancel_key)) == "1":
                    return True
                cur_nonce = _decode_redis_str(await rds.get(nonce_key))
                if cur_nonce and cur_nonce != clean_nonce:
                    return True
                if not cur_nonce and _decode_redis_str(await rds.get(bare_cancel_key)) == "1":
                    return True
            else:
                if _decode_redis_str(await rds.get(bare_cancel_key)) == "1":
                    return True
        except Exception:
            return False
        return False

    settled = False
    _cas_del_lua = 'if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) else return 0 end'

    try:
        if await _direct_cancel_check():
            settled = True
            logger.info("Skipping direct execution for node_id=%s (cancelled before start)", node_id)
            return {"status": "cancelled", "node_id": node_id}

        factory = get_session_factory()
        async with factory() as db:
            node = await db.get(CanvasNode, node_id)
            if node is None or is_group_node(node):
                return {"status": "not_found", "node_id": node_id}
            canvas_id = node.canvas_id
            try:
                video_options: dict[str, Any] = {}
                if direct_job_id:
                    receipt = await db.get(DirectJob, direct_job_id)
                    snapshot = receipt.poll_snapshot if receipt else None
                    await direct_jobs.check_inputs(db, direct_job_id, node_id, preparing=snapshot is None)
                    if snapshot is not None or poll_only:
                        if not isinstance(snapshot, dict) or not str(snapshot.get("task_id") or "").strip():
                            raise ValueError("视频续查缺少原任务编号，已停止以免重复生成")
                        prompt = str((node.config or {}).get("prompt") or "")
                        video_options = {"resume_provider_task_id": snapshot["task_id"], "poll_snapshot": snapshot}
                    elif node.node_type == "video":

                        async def remember(task_id: str, *, snapshot: dict[str, Any]) -> None:
                            if snapshot.get("task_id") != task_id.strip():
                                raise ValueError("原视频任务编号不匹配")
                            async with factory() as save:
                                await direct_jobs.remember_video(save, direct_job_id, node_id, snapshot)

                        video_options["on_provider_task_created"] = remember
                models = await resolve_user_registry(db, user_id)
                with audit_scope(
                    user_id=user_id,
                    canvas_id=node.canvas_id,
                    node_id=node_id,
                    client_ip=client_ip,
                ):
                    output = await execute_node_directly(
                        db=db,
                        node=node,
                        prompt=prompt,
                        models=models,
                        storage=get_storage_provider(),
                        model_spec=model_spec,
                        params=params,
                        execution_mode="manual",
                        requester_user_id=user_id,
                        allow_sandbox=False,
                        inject_upstream_text=True,
                        cancel_check=_direct_cancel_check,
                        direct_job_id=direct_job_id,
                        **video_options,
                        direct_job_created_at=created_at,
                        client_ip=client_ip,
                    )
                if direct_job_id and output.get("deleted") and output.get("status") == "cancelled":
                    return {"status": "cancelled", "node_id": node_id}
                settled = True
                return {"status": "done", "node_id": node_id, "output": output}
            except (NodeLockBusyError, NodeLockLostError) as lock_exc:
                logger.info(
                    "Skipping direct execution for node_id=%s due to lock contention/loss: %s",
                    node_id,
                    lock_exc,
                )
                await db.rollback()
                return {
                    "status": "lock_busy" if isinstance(lock_exc, NodeLockBusyError) else "lock_lost",
                    "node_id": node_id,
                }
            except ExecutionCancelledError as cancel_exc:
                logger.info(
                    "Direct execution cancelled for node_id=%s: %s",
                    node_id,
                    cancel_exc,
                )
                await db.rollback()
                if direct_job_id:
                    await direct_jobs.terminate(db, node_id, direct_job_id, str(cancel_exc), cancel=True)
                    settled = True
                return {"status": "cancelled", "node_id": node_id}
            except Exception as exc:
                logger.exception("Unhandled error in job_execute_node_direct for node_id=%s", node_id)
                await db.rollback()
                if direct_job_id:
                    failed = await direct_jobs.terminate(db, node_id, direct_job_id, str(exc))
                    settled = True
                    if failed:
                        with contextlib.suppress(Exception):
                            await publish_canvas_event(
                                canvas_id,
                                CanvasEvent(
                                    type="node.status",
                                    canvas_id=canvas_id,
                                    node_id=node_id,
                                    data={
                                        "status": failed,
                                        "error": str(exc),
                                        **direct_jobs.event_owner(direct_job_id, created_at),
                                    },
                                ),
                            )
                        return {"status": "failed", "node_id": node_id}
                    # A post-commit notification error must not turn success into cancellation.
                    outcome = await db.scalar(select(DirectJob.status).where(DirectJob.id == direct_job_id))
                    return {"status": outcome or "cancelled", "node_id": node_id}
                fresh_n = await db.get(CanvasNode, node_id)
                if fresh_n is not None and fresh_n.status != "failed":
                    fresh_n.status = "failed"
                    fresh_n.output = {**dict(fresh_n.output or {}), "error": str(exc)}
                    flag_modified(fresh_n, "output")
                    await db.commit()
                    try:
                        await publish_canvas_event(
                            fresh_n.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=fresh_n.canvas_id,
                                node_id=node_id,
                                data={"status": "failed", "progress": 0, "error": str(exc)},
                            ),
                        )
                    except Exception:
                        pass
                return {"status": "failed", "node_id": node_id, "error": str(exc)[:500]}
    finally:
        if direct_job_id and not settled:
            # Only interrupted jobs need cleanup. Normal success commits atomically.
            async with get_session_factory()() as cleanup:
                if not await direct_jobs.interrupt_poll(cleanup, direct_job_id, node_id):
                    await direct_jobs.terminate(cleanup, node_id, direct_job_id, "生成中断，请核对结果后重试")
        if clean_nonce:
            with contextlib.suppress(Exception):
                rds = get_redis()
                try:
                    await rds.eval(_cas_del_lua, 1, nonce_key, clean_nonce)
                except (AttributeError, NotImplementedError):
                    if _decode_redis_str(await rds.get(nonce_key)) == clean_nonce:
                        await rds.delete(nonce_key)
                except Exception as eval_exc:
                    if "unknown command" in str(eval_exc).lower():
                        if _decode_redis_str(await rds.get(nonce_key)) == clean_nonce:
                            await rds.delete(nonce_key)


async def _drain_stream_tail(
    stream: asyncio.StreamReader | None,
    *,
    max_lines: int = 200,
    max_bytes: int = 128 * 1024,
) -> str:
    """Drain an async subprocess pipe into a bounded memory tail (prevents OOM on verbose logs)."""
    if stream is None:
        return ""
    chunks: deque[bytes] = deque()
    buffered = 0
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        chunks.append(chunk)
        buffered += len(chunk)
        while buffered > max_bytes and len(chunks) > 1:
            buffered -= len(chunks.popleft())
        if buffered > max_bytes and len(chunks) == 1:
            only = chunks[0][-max_bytes:]
            chunks[0] = only
            buffered = len(only)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    return "\n".join(lines).strip()


async def job_run_eval(
    ctx: dict[str, Any],
    eval_run_id: str,
    retry_judge_only: bool = False,
) -> dict[str, Any]:
    """Supervise an isolated `runner_proc` subprocess with airgapped DB/Redis/Storage env."""
    del ctx
    factory = get_session_factory()
    async with factory() as db:
        eval_run = await db.scalar(
            select(EvalRun).where(EvalRun.id == eval_run_id).execution_options(populate_existing=True)
        )
        if eval_run is None:
            return {"status": "not_found", "eval_run_id": eval_run_id}
        if eval_run.status != "queued":
            # Only the active runner can finalize a cancellation.
            return {"status": eval_run.status, "eval_run_id": eval_run_id}
        queued_at = eval_run.updated_at

    settings = get_settings()
    tmp_storage_dir = tempfile.mkdtemp(prefix="lumen_eval_proc_storage_")
    child_env = dict(os.environ)
    child_env.update(
        {
            "EVAL_CONTROL_DATABASE_URL": settings.database_url,
            "EVAL_CONTROL_REDIS_URL": settings.redis_url,
            "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "REDIS_URL": "redis://127.0.0.1:1/0",
            "STORAGE_PROVIDER": "local",
            "STORAGE_LOCAL_ROOT": tmp_storage_dir,
        }
    )

    cmd = [
        sys.executable,
        "-m",
        "app.evals.runner_proc",
        "--run-id",
        eval_run_id,
        "--parent-pid",
        str(os.getpid()),
    ]
    if retry_judge_only:
        cmd.append("--retry-judge-only")

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(Path(__file__).resolve().parents[2]),
            env=child_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_text, stderr_text, rc_val = await asyncio.gather(
            _drain_stream_tail(proc.stdout, max_lines=200),
            _drain_stream_tail(proc.stderr, max_lines=200),
            proc.wait(),
        )

        rc = int(rc_val or 0)
        stderr_tail = stderr_text[-1000:] if stderr_text else ""
        final_job_status = "ok" if rc == 0 else "failed"
        if rc != 0:
            logger.warning(
                "Eval subprocess for %s exited with rc=%d: %s",
                eval_run_id,
                rc,
                stderr_tail[:400],
            )
            async with factory() as db:
                # Another delivery may own the running batch. Only fail the exact queued
                # generation we observed. A crashed owner is handled by lease recovery.
                await db.execute(
                    update(EvalRun)
                    .where(EvalRun.id == eval_run_id, EvalRun.status == "queued", EvalRun.updated_at == queued_at)
                    .values(
                        status="failed",
                        error_message=f"Eval runner subprocess exited with code {rc}",
                        completed_at=datetime.now(UTC),
                    )
                )
                await db.commit()
        return {
            "status": final_job_status,
            "eval_run_id": eval_run_id,
            "returncode": rc,
            "stdout_tail": stdout_text[-300:] if stdout_text else "",
        }
    finally:
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        shutil.rmtree(tmp_storage_dir, ignore_errors=True)


class WorkerSettings:
    functions = [
        arq.func(job_run_reception, max_tries=20),
        arq.func(job_execute_generation_task, max_tries=240),
        arq.func(job_execute_node_direct, max_tries=1),
        arq.func(job_run_eval, max_tries=1, timeout=7200),
        # Capacity deferrals only. A claimed render is never executed a second time.
        arq.func(render_timeline_job, max_tries=500),
        arq.func(export_timeline_bundle_job, max_tries=500),
    ]
    cron_jobs = [
        cron(cron_recover_orphaned_work, second={10, 55}),
        cron(cron_recover_canvas_edits, second=25),
        cron(cron_cleanup_timeline_previews, minute=15, second=30),
    ]
    on_startup = on_worker_startup
    on_shutdown = on_worker_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 20
    job_timeout = int(getattr(get_settings(), "arq_job_timeout_seconds", 2100) or 2100)
    poll_delay = 0.05
    keep_result = 0
    health_check_key = "lumen:arq:health"
    health_check_interval = 15
