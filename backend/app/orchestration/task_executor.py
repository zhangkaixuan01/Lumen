"""Asynchronous generation `TaskItem` executor, diamond-DAG fan-in unblocking, and Run wake-up."""

from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any

import httpx
from arq import Retry
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.agents.ops.serializers import resolve_seed_audio_1_5_task
from app.core.events import CanvasEvent
from app.core.pricing import estimate_generation_cost_cny
from app.core.redis import get_arq_pool
from app.core.user_credentials import resolve_user_registry
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message
from app.orchestration.direct_runner import ExecutionCancelledError, execute_node_directly
from app.orchestration.lease import (
    USER_CONCURRENCY_LIMITS,
    _recompute_task_costs_ssot,
    _safe_publish,
)
from app.providers import ModelRegistry
from app.storage import StorageProvider, get_storage_provider

_NON_RETRYABLE_STATUS_RE = re.compile(r"\b(?:400|401|402|403|404|422)\b")
_TRANSIENT_STATUS_RE = re.compile(r"\b(?:408|429|500|502|503|504)\b")
MAX_TRANSIENT_GENERATION_RETRIES = 2


def _is_transient_generation_error(exc: Exception) -> bool:
    """Detect transient cloud/network/storage failures safe for ARQ in-place retry."""
    if isinstance(exc, ValueError):
        return False
    resp = getattr(exc, "response", None)
    status_code = getattr(resp, "status_code", None)
    if isinstance(status_code, int):
        if status_code in (400, 401, 402, 403, 404, 422):
            return False
        if status_code in (408, 429, 500, 502, 503, 504):
            return True

    msg = str(exc)
    low = msg.lower()
    non_retryable_keywords = (
        "invalid_api_key",
        "unauthorized",
        "forbidden",
        "insufficient",
        "balance",
        "policy",
        "safety",
        "moderation",
        "sensitive",
        "content_filter",
        "privacyinformation",
        "privacy_information",
        "tasktypeconstraint",
        "tasktypemismatch",
        "speechcontentnotspecifiedbyprompt",
        "unsupportedparameter",
        "tosurlinvalid",
        "arkaccessrolenotfound",
        "tosaccessdenied",
        "setlimitexceeded",
        "filequotaexceeded",
        "deepfake",
        "heic: decode failed",
        "用量上限",
        "真人人脸",
        "真人肖像",
        "肖像",
        "人像拒审",
        "实名授权",
        "隐私",
        "审核",
        "违规",
        "余额不足",
        "密钥",
        "未配置",
        "预算不足",
        "不支持",
    )
    if any(k in low for k in non_retryable_keywords) or _NON_RETRYABLE_STATUS_RE.search(low):
        return False

    if isinstance(
        exc,
        (
            httpx.ReadTimeout,
            httpx.ConnectTimeout,
            httpx.WriteTimeout,
            httpx.PoolTimeout,
            httpx.RemoteProtocolError,
            httpx.ConnectError,
            httpx.ReadError,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return True

    if _TRANSIENT_STATUS_RE.search(low):
        return True

    transient_keywords = (
        "readtimeout",
        "connecttimeout",
        "remoteprotocolerror",
        "timed out",
        "timeout",
        "too many requests",
        "rate limit",
        "ratelimit",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "internal server error",
        "connection reset",
        "connection aborted",
        "server disconnected",
        "temporarily unavailable",
        "overloaded",
        "transient",
        "mirror_from_url",
        "broken pipe",
    )
    return any(k in low for k in transient_keywords)


def _reset_cancelled_node_status(nd: CanvasNode) -> str:
    out = dict(nd.output or {})
    return "done" if bool(out.get("url") or str(out.get("text") or "").strip()) else "idle"


async def _try_wake_run_if_ready(run_id: str) -> bool:
    """Atomically wake a `waiting_generation` Run once all its dispatched generation tasks are terminal."""
    import app.orchestration.agent_runner as _ar

    factory = _ar.get_session_factory()
    async with factory() as db:
        is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
        r_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        if is_pg:
            r_stmt = r_stmt.with_for_update()
        run = await db.scalar(r_stmt)
        if run is None or run.status != "waiting_generation":
            return False
        if await _ar.is_run_cancelled(run_id):
            return False
        state = dict(run.state or {})
        task_ids = list(state.get("active_generation_task_ids") or [])
        if task_ids:
            tasks = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.id.in_(task_ids))
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            if any(t.status in ("pending", "ready", "running") for t in tasks):
                return False

        state["pending_wake_reason"] = "generation_done"
        res = await db.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id, AgentRun.status == "waiting_generation")
            .values(status="running", state=state)
        )
        await db.commit()
        if (res.rowcount or 0) != 1:
            return False
        requester_uid = (state.get("run_config") or {}).get("requester_user_id")

    try:
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "job_run_reception",
            run_id,
            requester_uid,
            "generation_done",
        )
    except Exception:
        # Periodic `recover_orphaned_work` cron sweep will pick up `running` Run with `pending_wake_reason`
        pass
    return True


async def _cascade_cancel_dependents_and_sync_cost(
    db: AsyncSession,
    *,
    run_id: str,
    canvas_id: str,
    failed_or_cancelled_ids: set[str],
    reason_prefix: str,
    completed_node_update: tuple[str, str, int] | None = None,
    extra_node_updates: list[tuple[str, str, int]] | None = None,
    extra_changeset_entries: list[dict[str, Any]] | None = None,
    prune_cancelled_changeset: bool = False,
) -> None:
    """Cascade-cancel any downstream `depends_on` tasks and recompute `AgentRun.state['cost']`."""
    all_tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.run_id == run_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    bad_ids = set(failed_or_cancelled_ids)
    changed = True
    cancelled_downstream: list[TaskItem] = []
    while changed:
        changed = False
        for t in all_tasks:
            if t.status in ("pending", "ready") and any(
                d in bad_ids for d in list(t.depends_on or [])
            ):
                t.status = "cancelled"
                t.error_message = f"{reason_prefix}，已自动取消下游任务"
                bad_ids.add(t.id)
                cancelled_downstream.append(t)
                changed = True
                if t.target_node_id:
                    dnd = await db.get(CanvasNode, t.target_node_id)
                    if dnd and dnd.status in ("queued", "needs_review"):
                        dnd.status = _reset_cancelled_node_status(dnd)
                        await _safe_publish(
                            canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=canvas_id,
                                run_id=run_id,
                                node_id=dnd.id,
                                data={
                                    "status": dnd.status,
                                    "progress": 0,
                                    "message": t.error_message,
                                },
                            ),
                        )

    await db.flush()
    stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    parent_run = await db.scalar(stmt)
    cost_payload: dict[str, Any] | None = None
    parent_tid: str | None = None
    if parent_run is not None:
        st = dict(parent_run.state or {})
        cost_obj = RunCostTracker.from_dict(st.get("cost"))
        gen_cny, res_cny = await _recompute_task_costs_ssot(db, run_id)
        cost_obj.generation_cny = gen_cny
        cost_obj.reserved_cny = res_cny
        st["cost"] = cost_obj.to_dict()
        if prune_cancelled_changeset and bad_ids:
            if st.get("changeset"):
                st["changeset"] = [
                    cs
                    for cs in list(st.get("changeset") or [])
                    if not (
                        cs.get("kind") in ("generate", "create_edge")
                        and cs.get("task_id") in bad_ids
                    )
                ]
            prev_pruned = [
                str(t) for t in list(st.get("pruned_changeset_task_ids") or []) if str(t or "").strip()
            ]
            st["pruned_changeset_task_ids"] = list(dict.fromkeys([*prev_pruned, *bad_ids]))[-256:]
        node_updates: list[tuple[str, str, int]] = []
        if completed_node_update is not None:
            node_updates.append(completed_node_update)
        if extra_node_updates:
            node_updates.extend(extra_node_updates)
        if node_updates or extra_changeset_entries:
            cs_list = list(st.get("changeset") or [])
            for cnid, cts, cver in node_updates:
                for entry in cs_list:
                    if entry.get("node_id") == cnid:
                        entry["after_updated_at"] = cts
                        entry["after_version"] = cver
                    elif entry.get("kind") == "layout":
                        for pos in list(entry.get("before_positions") or []):
                            if pos.get("node_id") == cnid:
                                pos["after_updated_at"] = cts
                                pos["after_version"] = cver
            if extra_changeset_entries:
                cs_list.extend(extra_changeset_entries)
            st["changeset"] = cs_list
        parent_run.state = st
        flag_modified(parent_run, "state")
        cost_payload = cost_obj.to_dict()
        parent_tid = parent_run.thread_id

        # For Rule-#8 fire-and-forget `completed` runs, sync updated cost back to the run's last assistant Message!
        if parent_run.status == "completed" and parent_run.thread_id:
            recent_asst = list(
                (
                    await db.scalars(
                        select(Message)
                        .where(
                            Message.thread_id == parent_run.thread_id,
                            Message.sender_role == "assistant",
                        )
                        .order_by(Message.created_at.desc(), Message.id.desc())
                        .limit(20)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            matching_msgs = [
                m for m in recent_asst if (m.metadata_json or {}).get("run_id") == run_id
            ]
            target_msg = next(
                (m for m in matching_msgs if not (m.metadata_json or {}).get("interim_steer_reply")),
                matching_msgs[0] if matching_msgs else None,
            )
            if target_msg is not None:
                m_meta = dict(target_msg.metadata_json or {})
                m_meta["cost_cny"] = cost_payload["spent_cny"]
                m_meta["cost_breakdown"] = cost_payload["breakdown"]
                target_msg.metadata_json = m_meta
                flag_modified(target_msg, "metadata_json")

    await db.commit()

    for ct in cancelled_downstream:
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=canvas_id,
                run_id=run_id,
                node_id=ct.target_node_id,
                data={"task_id": ct.id, "status": "cancelled", "error": ct.error_message},
            ),
        )
    if cost_payload is not None:
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="run.cost",
                canvas_id=canvas_id,
                run_id=run_id,
                thread_id=parent_tid,
                data={"run_id": run_id, **cost_payload},
            ),
        )


async def execute_generation_task(
    *,
    task_id: str,
    models: ModelRegistry | None = None,
    storage: StorageProvider | None = None,
) -> dict[str, Any]:
    """Execute one asynchronous generation `TaskItem` with atomic claim, fan-in DAG chaining & wake-up."""
    import app.orchestration.agent_runner as _ar

    factory = _ar.get_session_factory()
    store = storage or get_storage_provider()
    run_id = ""

    async with factory() as db:
        task = await db.scalar(
            select(TaskItem).where(TaskItem.id == task_id).execution_options(populate_existing=True)
        )
        if task is None or task.status in ("completed", "cancelled", "failed", "running"):
            return {"status": "skipped", "task_id": task_id}
        run_id = task.run_id
        payload = dict(task.result_payload or {})
        if payload.get("awaiting_approval"):
            return {"status": "skipped", "task_id": task_id}
        req_uid = payload.get("requester_user_id")
        allow_sandbox = bool(payload.get("allow_sandbox", False))

        node = await db.get(CanvasNode, task.target_node_id) if task.target_node_id else None
        if node is None:
            task.status = "cancelled"
            task.error_message = "目标节点已被删除"
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix="前置目标节点已删除",
            )
            await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}

        if await _ar.is_run_cancelled(run_id):
            task.status = "cancelled"
            if node.status in ("queued", "needs_review"):
                node.status = _reset_cancelled_node_status(node)
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=node.id,
                        data={"status": node.status, "progress": 0, "message": "任务已手动停止"},
                    ),
                )
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix="任务已手动停止",
                prune_cancelled_changeset=True,
            )
            return {"status": "cancelled", "task_id": task_id}

        await db.refresh(node)
        if bool((node.config or {}).get("locked")):
            lock_msg = "节点在排队期间被用户锁定，已自动跳过生成"
            task.status = "cancelled"
            task.error_message = lock_msg
            if node.status in ("queued", "needs_review"):
                node.status = _reset_cancelled_node_status(node)
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=node.id,
                        data={"status": node.status, "progress": 0, "message": lock_msg},
                    ),
                )
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix=f"前置节点「{node.title or task.title}」已上锁跳过",
                prune_cancelled_changeset=True,
            )
            await _safe_publish(
                task.canvas_id,
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=task.canvas_id,
                    run_id=run_id,
                    node_id=task.target_node_id,
                    data={
                        "task_id": task.id,
                        "status": "cancelled",
                        "progress": 0,
                        "error": lock_msg,
                    },
                ),
            )
            await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}

        limit = USER_CONCURRENCY_LIMITS.get(node.node_type, 4)
        running_same = list(
            (
                await db.scalars(
                    select(TaskItem).where(
                        TaskItem.status == "running",
                        TaskItem.assigned_agent == task.assigned_agent,
                    )
                )
            ).all()
        )
        user_running = sum(
            1 for r in running_same if (r.result_payload or {}).get("requester_user_id") == req_uid
        )
        if user_running >= limit:
            raise Retry(defer=4)

        # Atomic conditional claim (`pending`/`ready` -> `running`)!
        claim = await db.execute(
            update(TaskItem)
            .where(TaskItem.id == task_id, TaskItem.status.in_(("pending", "ready")))
            .values(status="running", progress=15)
        )
        await db.commit()
        if (claim.rowcount or 0) != 1:
            return {"status": "skipped", "task_id": task_id}
        await db.refresh(task)
        await db.refresh(node)
        if bool((node.config or {}).get("locked")):
            lock_msg = "节点在排队期间被用户锁定，已自动跳过生成"
            task.status = "cancelled"
            task.progress = 0
            task.error_message = lock_msg
            if node.status in ("queued", "needs_review", "generating"):
                node.status = _reset_cancelled_node_status(node)
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=node.id,
                        data={"status": node.status, "progress": 0, "message": lock_msg},
                    ),
                )
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix=f"前置节点「{node.title or task.title}」已上锁跳过",
                prune_cancelled_changeset=True,
            )
            await _safe_publish(
                task.canvas_id,
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=task.canvas_id,
                    run_id=run_id,
                    node_id=task.target_node_id,
                    data={
                        "task_id": task.id,
                        "status": "cancelled",
                        "progress": 0,
                        "error": lock_msg,
                    },
                ),
            )
            await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}

        reg = models or await resolve_user_registry(db, req_uid)
        await _safe_publish(
            task.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=task.canvas_id,
                run_id=run_id,
                node_id=task.target_node_id,
                data={
                    "task_id": task.id,
                    "status": "running",
                    "progress": 15,
                    "agent_name": payload.get("agent_name", "Agent"),
                },
            ),
        )

        # Honor any user edits to `node.config` (prompt, params, AND model!) made before approval!
        node_cfg = dict(node.config or {})
        params_to_run = {**dict(payload.get("params") or {}), **dict(node_cfg.get("params") or {})}
        task_char_ids = [
            str(cid).strip()
            for cid in list((task.result_payload or {}).get("character_ids") or [])
            if str(cid or "").strip()
        ]
        if task_char_ids:
            params_to_run["_explicit_character_ids"] = task_char_ids
        model_spec = node_cfg.get("model") or payload.get("model_spec")
        audio_task_1_5 = (
            resolve_seed_audio_1_5_task(model_spec, params_to_run)
            if node.node_type == "audio"
            else None
        )
        if audio_task_1_5 == "dubbing":
            prompt_to_run = ""
        elif audio_task_1_5 == "separate" or (
            node.node_type == "video" and str(params_to_run.get("draft_task_id") or "").strip()
        ):
            prompt_to_run = str(node_cfg.get("prompt") or task.instruction or "").strip()
        else:
            prompt_to_run = str(node_cfg.get("prompt") or task.instruction or node.title or "").strip()
        ephemeral_inpaint = (
            dict(payload["ephemeral_inpaint"])
            if isinstance(payload.get("ephemeral_inpaint"), dict)
            else None
        )

        # If user upgraded model/params in UI while queued, recompute estimate & verify budget before execution!
        recomputed_est, _ = estimate_generation_cost_cny(node.node_type, model_spec, params_to_run)
        old_est = float(payload.get("estimated_cny") or 0.0)
        if abs(recomputed_est - old_est) > 1e-6 or model_spec != payload.get("model_spec"):
            if recomputed_est > old_est + 1e-6:
                parent_run_chk = await db.scalar(
                    select(AgentRun)
                    .where(AgentRun.id == run_id)
                    .execution_options(populate_existing=True)
                )
                if parent_run_chk is not None:
                    cost_chk = RunCostTracker.from_dict((parent_run_chk.state or {}).get("cost"))
                    gen_chk, res_chk = await _recompute_task_costs_ssot(db, run_id)
                    cost_chk.generation_cny = gen_chk
                    cost_chk.reserved_cny = res_chk
                    delta_est = recomputed_est - old_est
                    if not cost_chk.can_spend(delta_est):
                        rem_cny = cost_chk.remaining_cny or 0.0
                        budget_err = (
                            f"节点模型或参数升级后预估费用（约 ¥{recomputed_est:.2f}）"
                            f"超出单次剩余预算（约 ¥{rem_cny:.2f}），已自动取消执行"
                        )
                        task.status = "failed"
                        task.progress = 0
                        task.error_message = budget_err
                        node.status = "failed"
                        node.output = {**dict(node.output or {}), "error": budget_err}
                        flag_modified(node, "output")
                        await _cascade_cancel_dependents_and_sync_cost(
                            db,
                            run_id=run_id,
                            canvas_id=task.canvas_id,
                            failed_or_cancelled_ids={task.id},
                            reason_prefix=f"前置任务「{task.title}」超出预算上限",
                        )
                        await _safe_publish(
                            task.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=task.canvas_id,
                                run_id=run_id,
                                node_id=node.id,
                                data={"status": "failed", "progress": 0, "error": budget_err},
                            ),
                        )
                        await _safe_publish(
                            task.canvas_id,
                            CanvasEvent(
                                type="task.item.updated",
                                canvas_id=task.canvas_id,
                                run_id=run_id,
                                node_id=task.target_node_id,
                                data={
                                    "task_id": task.id,
                                    "status": "failed",
                                    "progress": 0,
                                    "error": budget_err,
                                    "agent_name": payload.get("agent_name", "Agent"),
                                },
                            ),
                        )
                        await _try_wake_run_if_ready(run_id)
                        return {"status": "failed", "task_id": task_id}
            payload["estimated_cny"] = recomputed_est
            payload["model_spec"] = model_spec
            task.result_payload = payload
            flag_modified(task, "result_payload")
            await db.commit()

        succeeded = False
        completed_upd: tuple[str, str, int] | None = None
        extra_node_upds: list[tuple[str, str, int]] = []
        extra_sub_cs: list[dict[str, Any]] = []
        try:
            exec_kwargs: dict[str, Any] = {
                "db": db,
                "node": node,
                "prompt": prompt_to_run,
                "models": reg,
                "storage": store,
                "model_spec": model_spec,
                "params": params_to_run,
                "execution_mode": "agent",
                "requester_user_id": req_uid,
                "allow_sandbox": allow_sandbox,
                "inject_upstream_text": True,
                "ephemeral_inpaint": ephemeral_inpaint,
            }
            try:
                exec_params = inspect.signature(execute_node_directly).parameters
                if "run_id" in exec_params:
                    exec_kwargs["run_id"] = run_id
                if "task_id" in exec_params:
                    exec_kwargs["task_id"] = task_id
            except (TypeError, ValueError):
                pass
            output = await execute_node_directly(**exec_kwargs)
            task = (
                await db.scalar(
                    select(TaskItem)
                    .where(TaskItem.id == task_id)
                    .execution_options(populate_existing=True)
                )
                or task
            )
            # Re-check cancellation (both Redis flag and DB status) BEFORE committing task completion/cost!
            if await _ar.is_run_cancelled(run_id) or task.status == "cancelled":
                task.status = "cancelled"
                task.progress = 0
                task.error_message = task.error_message or "任务已手动停止"
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task.canvas_id,
                    failed_or_cancelled_ids={task.id},
                    reason_prefix=task.error_message or "任务已手动停止",
                    prune_cancelled_changeset=True,
                )
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=task.target_node_id,
                        data={
                            "task_id": task.id,
                            "status": "cancelled",
                            "progress": 0,
                            "error": task.error_message or "任务已手动停止",
                            "agent_name": payload.get("agent_name", "Agent"),
                        },
                    ),
                )
                return {"status": "cancelled", "task_id": task_id}
            sub_grp_before = (
                output.pop("_updated_subtitle_group_before", None)
                if isinstance(output, dict)
                else None
            )
            layer_grp_before = (
                output.pop("_updated_layer_group_before", None)
                if isinstance(output, dict)
                else None
            )
            audio_derived_grp_before = (
                output.pop("_updated_audio_derived_group_before", None)
                if isinstance(output, dict)
                else None
            )
            node = (
                await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == node.id)
                    .execution_options(populate_existing=True)
                )
                or node
            )
            task.status = "completed"
            task.progress = 100
            task.result_payload = {**payload, "output": output}
            flag_modified(task, "result_payload")
            succeeded = True
            completed_upd = (
                node.id,
                node.updated_at.isoformat() if node.updated_at else "",
                int(node.version or 1),
            )
            if isinstance(output, dict) and output.get("spawned_subtitle_node_id"):
                sub_nd = await db.get(CanvasNode, str(output["spawned_subtitle_node_id"]))
                sub_ts = (
                    sub_nd.updated_at.isoformat() if sub_nd and sub_nd.updated_at else ""
                )
                sub_ver = int(sub_nd.version or 1) if sub_nd else 1
                if output.get("spawned_subtitle_edge_id") or sub_ver <= 1:
                    extra_sub_cs.append(
                        {
                            "kind": "create_node",
                            "node_id": str(output["spawned_subtitle_node_id"]),
                            "title": sub_nd.title if sub_nd else "音频字幕",
                            "after_updated_at": sub_ts,
                            "after_version": sub_ver,
                        }
                    )
                    if output.get("spawned_subtitle_edge_id"):
                        extra_sub_cs.append(
                            {
                                "kind": "create_edge",
                                "edge_id": str(output["spawned_subtitle_edge_id"]),
                            }
                        )
                elif sub_nd is not None:
                    extra_node_upds.append((sub_nd.id, sub_ts, sub_ver))
                    extra_sub_cs.append(
                        {
                            "kind": "generate",
                            "node_id": sub_nd.id,
                            "title": sub_nd.title,
                            "before_version": sub_ver - 1,
                            "before_status": "done",
                            "after_updated_at": sub_ts,
                            "after_version": sub_ver,
                        }
                    )
            if isinstance(output, dict) and output.get("updated_subtitle_group_id"):
                grp_nd = await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == str(output["updated_subtitle_group_id"]))
                    .execution_options(populate_existing=True)
                )
                if grp_nd is not None:
                    grp_ts = grp_nd.updated_at.isoformat() if grp_nd.updated_at else ""
                    grp_ver = int(grp_nd.version or 1)
                    extra_node_upds.append((grp_nd.id, grp_ts, grp_ver))
                    if isinstance(sub_grp_before, dict):
                        extra_sub_cs.append(
                            {
                                "kind": "update_group",
                                "node_id": grp_nd.id,
                                "title": grp_nd.title,
                                "before": sub_grp_before,
                                "before_config": dict(sub_grp_before.get("config") or {}),
                                "after_updated_at": grp_ts,
                                "after_version": grp_ver,
                            }
                        )
            if isinstance(output, dict) and output.get("spawned_layer_node_ids"):
                for l_nid in list(output.get("spawned_layer_node_ids") or []):
                    l_nd = await db.get(CanvasNode, str(l_nid))
                    l_ts = l_nd.updated_at.isoformat() if l_nd and l_nd.updated_at else ""
                    extra_sub_cs.append(
                        {
                            "kind": "create_node",
                            "node_id": str(l_nid),
                            "title": l_nd.title if l_nd else "派生分镜",
                            "after_updated_at": l_ts,
                            "after_version": int(l_nd.version or 1) if l_nd else 1,
                        }
                    )
                for l_eid in list(output.get("spawned_layer_edge_ids") or []):
                    extra_sub_cs.append({"kind": "create_edge", "edge_id": str(l_eid)})
            if isinstance(output, dict) and output.get("updated_layer_group_id"):
                lgrp_nd = await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == str(output["updated_layer_group_id"]))
                    .execution_options(populate_existing=True)
                )
                if lgrp_nd is not None:
                    lgrp_ts = lgrp_nd.updated_at.isoformat() if lgrp_nd.updated_at else ""
                    lgrp_ver = int(lgrp_nd.version or 1)
                    extra_node_upds.append((lgrp_nd.id, lgrp_ts, lgrp_ver))
                    if isinstance(layer_grp_before, dict):
                        extra_sub_cs.append(
                            {
                                "kind": "update_group",
                                "node_id": lgrp_nd.id,
                                "title": lgrp_nd.title,
                                "before": layer_grp_before,
                                "before_config": dict(layer_grp_before.get("config") or {}),
                                "after_updated_at": lgrp_ts,
                                "after_version": lgrp_ver,
                            }
                        )
            if isinstance(output, dict) and output.get("spawned_audio_derived_node_ids"):
                for a_nid in list(output.get("spawned_audio_derived_node_ids") or []):
                    a_nd = await db.get(CanvasNode, str(a_nid))
                    a_ts = a_nd.updated_at.isoformat() if a_nd and a_nd.updated_at else ""
                    extra_sub_cs.append(
                        {
                            "kind": "create_node",
                            "node_id": str(a_nid),
                            "title": a_nd.title if a_nd else "派生音频/视频",
                            "after_updated_at": a_ts,
                            "after_version": int(a_nd.version or 1) if a_nd else 1,
                        }
                    )
                for a_eid in list(output.get("spawned_audio_derived_edge_ids") or []):
                    extra_sub_cs.append({"kind": "create_edge", "edge_id": str(a_eid)})
            if isinstance(output, dict) and output.get("updated_audio_derived_group_id"):
                agrp_nd = await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == str(output["updated_audio_derived_group_id"]))
                    .execution_options(populate_existing=True)
                )
                if agrp_nd is not None:
                    agrp_ts = agrp_nd.updated_at.isoformat() if agrp_nd.updated_at else ""
                    agrp_ver = int(agrp_nd.version or 1)
                    extra_node_upds.append((agrp_nd.id, agrp_ts, agrp_ver))
                    if isinstance(audio_derived_grp_before, dict):
                        extra_sub_cs.append(
                            {
                                "kind": "update_group",
                                "node_id": agrp_nd.id,
                                "title": agrp_nd.title,
                                "before": audio_derived_grp_before,
                                "before_config": dict(audio_derived_grp_before.get("config") or {}),
                                "after_updated_at": agrp_ts,
                                "after_version": agrp_ver,
                            }
                        )
        except asyncio.CancelledError:
            await db.rollback()
            task_c = await db.scalar(
                select(TaskItem)
                .where(TaskItem.id == task_id)
                .execution_options(populate_existing=True)
            )
            if task_c is not None:
                task_c.status = "failed"
                task_c.error_message = "生成任务执行超时被系统取消"
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task_c.canvas_id,
                    failed_or_cancelled_ids={task_c.id},
                    reason_prefix=f"前置任务「{task_c.title}」超时取消",
                )
            await _try_wake_run_if_ready(run_id)
            raise
        except ExecutionCancelledError as exc:
            await db.rollback()
            task = (
                await db.scalar(
                    select(TaskItem)
                    .where(TaskItem.id == task_id)
                    .execution_options(populate_existing=True)
                )
                or task
            )
            task.status = "cancelled"
            task.progress = 0
            task.error_message = task.error_message or str(exc) or "任务已取消"
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix=task.error_message,
                prune_cancelled_changeset=True,
            )
            await _safe_publish(
                task.canvas_id,
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=task.canvas_id,
                    run_id=run_id,
                    node_id=task.target_node_id,
                    data={
                        "task_id": task.id,
                        "status": "cancelled",
                        "progress": 0,
                        "error": task.error_message,
                        "agent_name": payload.get("agent_name", "Agent"),
                    },
                ),
            )
            return {"status": "cancelled", "task_id": task_id}
        except Exception as exc:
            await db.rollback()
            task = (
                await db.scalar(
                    select(TaskItem)
                    .where(TaskItem.id == task_id)
                    .execution_options(populate_existing=True)
                )
                or task
            )
            payload = {**dict(task.result_payload or {}), **payload}
            lock_retries = int(payload.get("lock_retries") or 0)
            if "currently locked by another running task" in str(exc) and lock_retries < 5:
                payload["lock_retries"] = lock_retries + 1
                task.status = "ready"
                task.progress = 0
                task.result_payload = payload
                flag_modified(task, "result_payload")
                await db.commit()
                raise Retry(defer=4) from exc

            transient_retries = int(payload.get("transient_retries") or 0)
            if (
                _is_transient_generation_error(exc)
                and transient_retries < MAX_TRANSIENT_GENERATION_RETRIES
                and not await _ar.is_run_cancelled(run_id)
            ):
                defer_sec = 3 * (2**transient_retries)
                payload["transient_retries"] = transient_retries + 1
                task.status = "ready"
                task.progress = 0
                task.error_message = None
                task.result_payload = payload
                flag_modified(task, "result_payload")
                node_retry = await db.get(CanvasNode, node.id)
                if node_retry is not None and node_retry.status in ("failed", "generating"):
                    node_retry.status = "queued"
                    out_retry = dict(node_retry.output or {})
                    out_retry.pop("error", None)
                    node_retry.output = out_retry
                    flag_modified(node_retry, "output")
                await db.commit()
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=node.id,
                        data={
                            "status": "queued",
                            "progress": 5,
                            "message": (
                                f"云端服务瞬态波动，将在 {defer_sec}s 后自动重试"
                                f"（第 {transient_retries + 1}/{MAX_TRANSIENT_GENERATION_RETRIES} 次）..."
                            ),
                        },
                    ),
                )
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=task.target_node_id,
                        data={
                            "task_id": task.id,
                            "status": "ready",
                            "progress": 0,
                            "error": None,
                            "agent_name": payload.get("agent_name", "Agent"),
                        },
                    ),
                )
                raise Retry(defer=defer_sec) from exc

            task.status = "failed"
            task.error_message = str(exc)
            node_fresh = await db.get(CanvasNode, node.id)
            if node_fresh is not None and node_fresh.status != "failed":
                node_fresh.status = "failed"
                node_fresh.output = {**dict(node_fresh.output or {}), "error": str(exc)}
                flag_modified(node_fresh, "output")
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=node_fresh.id,
                        data={"status": "failed", "error": str(exc)},
                    ),
                )

        await _cascade_cancel_dependents_and_sync_cost(
            db,
            run_id=run_id,
            canvas_id=task.canvas_id,
            failed_or_cancelled_ids=set() if succeeded else {task.id},
            reason_prefix=f"前置任务「{task.title}」失败",
            completed_node_update=completed_upd,
            extra_node_updates=extra_node_upds or None,
            extra_changeset_entries=extra_sub_cs or None,
        )

        await _safe_publish(
            task.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=task.canvas_id,
                run_id=run_id,
                node_id=task.target_node_id,
                data={
                    "task_id": task.id,
                    "status": task.status,
                    "progress": 100 if succeeded else 0,
                    "error": task.error_message,
                    "agent_name": payload.get("agent_name", "Agent"),
                },
            ),
        )

        # Atomic diamond-DAG fan-in: only the worker winning `pending -> ready` enqueues downstream!
        to_enqueue: list[str] = []
        if succeeded:
            all_tasks = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.run_id == run_id)
                        .order_by(TaskItem.id.asc())
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            done_ids = {t.id for t in all_tasks if t.status == "completed"}
            for t in all_tasks:
                if (
                    t.status == "pending"
                    and t.depends_on
                    and task.id in t.depends_on
                    and all(dep in done_ids for dep in t.depends_on)
                    and not (t.result_payload or {}).get("awaiting_approval")
                ):
                    fan_res = await db.execute(
                        update(TaskItem)
                        .where(TaskItem.id == t.id, TaskItem.status == "pending")
                        .values(status="ready")
                    )
                    if (fan_res.rowcount or 0) == 1:
                        to_enqueue.append(t.id)
            if to_enqueue:
                await db.commit()

        if to_enqueue:
            try:
                pool = await get_arq_pool()
                for tid in to_enqueue:
                    await pool.enqueue_job("job_execute_generation_task", tid, _job_id=f"gen_{tid}")
            except Exception:
                pass

    await _try_wake_run_if_ready(run_id)
    return {"status": "completed" if succeeded else "failed", "task_id": task_id}
