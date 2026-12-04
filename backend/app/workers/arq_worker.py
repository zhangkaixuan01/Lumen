"""ARQ async background worker for the Unified Canvas Agent, async generations & periodic crash recovery.

Every job runs strictly with the *requesting user's* personal API keys — never the canvas owner's
keys and never `.env` fallbacks.
"""

from __future__ import annotations

from typing import Any

import arq
from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import select, update
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.events import CanvasEvent
from app.core.redis import (
    acquire_leader_lock,
    close_redis,
    get_arq_pool,
    is_run_lease_held,
    publish_canvas_event,
)
from app.core.user_credentials import resolve_user_registry
from app.models.canvas import CanvasNode
from app.models.task import AgentRun
from app.orchestration.agent_runner import (
    TERMINAL_RUN_STATUSES,
    execute_generation_task,
    recover_orphaned_work,
    run_canvas_agent_session,
)
from app.orchestration.direct_runner import execute_node_directly
from app.storage import get_storage_provider


async def on_worker_startup(ctx: dict[str, Any]) -> None:
    """Heal orphaned generation tasks and resume stale AgentRuns on boot."""
    try:
        if await acquire_leader_lock("orphan_sweep", ttl_seconds=25):
            await recover_orphaned_work()
    except Exception:
        pass


async def cron_recover_orphaned_work(ctx: dict[str, Any]) -> None:
    """Periodic 45s leader-locked sweep catching fast worker restarts (<90s lease TTL) & multi-worker crashes."""
    try:
        if await acquire_leader_lock("orphan_sweep", ttl_seconds=40):
            await recover_orphaned_work()
    except Exception:
        pass


async def on_worker_shutdown(ctx: dict[str, Any]) -> None:
    await close_redis()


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
) -> dict[str, Any]:
    factory = get_session_factory()
    async with factory() as db:
        run = await db.scalar(
            select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        )
        if run is None:
            return {"status": "not_found", "run_id": run_id}
        if run.status in TERMINAL_RUN_STATUSES:
            return {"status": run.status, "run_id": run_id}
        run_cfg = dict((run.state or {}).get("run_config") or {})
        req_uid = user_id or run_cfg.get("requester_user_id")
        models = await resolve_user_registry(db, req_uid)
        try:
            res = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=get_storage_provider(),
                requester_user_id=req_uid,
                resume_reason=resume_reason,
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
                        _defer_by=2,
                    )
                except Exception:
                    pass
            return res
        except Exception as exc:
            await db.rollback()
            # Only mark `failed` if no other worker holds a live lease and status is still non-terminal!
            if not await _check_run_lease_fail_closed(run_id):
                upd = await db.execute(
                    update(AgentRun)
                    .where(AgentRun.id == run_id, AgentRun.status.notin_(TERMINAL_RUN_STATUSES))
                    .values(status="failed", summary=str(exc)[:400])
                )
                await db.commit()
                if (upd.rowcount or 0) == 1:
                    try:
                        await publish_canvas_event(
                            run.canvas_id,
                            CanvasEvent(
                                type="run.failed",
                                canvas_id=run.canvas_id,
                                run_id=run.id,
                                thread_id=run.thread_id,
                                data={"status": "failed", "error": str(exc)},
                            ),
                        )
                    except Exception:
                        pass
            raise


async def job_execute_generation_task(ctx: dict[str, Any], task_id: str) -> dict[str, Any]:
    return await execute_generation_task(task_id=task_id)


async def job_execute_node_direct(
    ctx: dict[str, Any],
    node_id: str,
    prompt: str,
    model_spec: str | None = None,
    params: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Manual fast-path execution ('自己写提示词') — executes prompt verbatim without Agent rewrite."""
    factory = get_session_factory()
    async with factory() as db:
        node = await db.get(CanvasNode, node_id)
        if node is None or is_group_node(node):
            return {"status": "not_found", "node_id": node_id}
        try:
            models = await resolve_user_registry(db, user_id)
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
            )
            return {"status": "done", "node_id": node_id, "output": output}
        except Exception as exc:
            await db.rollback()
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
            raise


class WorkerSettings:
    functions = [
        arq.func(job_run_reception, max_tries=20),
        arq.func(job_execute_generation_task, max_tries=240),
        job_execute_node_direct,
    ]
    cron_jobs = [
        cron(cron_recover_orphaned_work, second={10, 55}),
    ]
    on_startup = on_worker_startup
    on_shutdown = on_worker_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 30
    job_timeout = 2100
    poll_delay = 0.05
    keep_result = 0
    health_check_key = "lumen:arq:health"
    health_check_interval = 15
