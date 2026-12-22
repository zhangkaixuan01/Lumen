"""Asynchronous generation `TaskItem` executor, diamond-DAG fan-in unblocking, and Run wake-up."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
from arq import Retry
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.agents.ops.serializers import (
    DEFAULT_NODE_MODELS,
    normalize_node_model_spec,
    resolve_seed_audio_1_5_task,
)
from app.core.events import CanvasEvent
from app.core.pricing import (
    HIGH_COST_APPROVAL_THRESHOLD_CNY,
    estimate_generation_cost_cny,
)
from app.core.redis import (
    get_arq_pool,
    get_redis,
    is_task_cancelled,
    set_task_cancelled,
)
from app.core.user_credentials import resolve_user_registry
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message
from app.orchestration.approvals import (
    _refresh_changeset_node_timestamps,
    allows_empty_generation_prompt,
    requires_high_cost_approval,
)
from app.orchestration.direct_runner import (
    ExecutionCancelledError,
    NodeLockBusyError,
    NodeLockLostError,
    execute_node_directly,
)
from app.orchestration.lease import (
    _fresh_db_scope,
    _recompute_task_costs_ssot,
    _safe_publish,
    resolve_user_concurrency_limit,
)
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.providers import ModelRegistry
from app.providers.base import VendorPollingTimeoutError
from app.storage import StorageProvider, get_storage_provider

_NON_RETRYABLE_STATUS_RE = re.compile(r"\b(?:400|401|402|403|404|412|413|422)\b")
_TRANSIENT_STATUS_RE = re.compile(r"\b(?:408|429|500|502|503|504)\b")
MAX_TRANSIENT_GENERATION_RETRIES = 2
_DB_CANCEL_FALLBACK_INTERVAL_SEC = 12.0


async def _safe_set_task_cancelled(task_id: str) -> None:
    try:
        await set_task_cancelled(task_id)
    except Exception:
        pass


def _is_transient_generation_error(exc: Exception) -> bool:
    """Detect transient cloud/network/storage failures safe for ARQ in-place retry."""
    if isinstance(exc, VendorPollingTimeoutError) or isinstance(
        getattr(exc, "__cause__", None), VendorPollingTimeoutError
    ):
        return False
    if isinstance(exc, ValueError):
        return False

    msg = str(exc)
    resp = getattr(exc, "response", None)
    resp_text = ""
    if resp is not None:
        try:
            raw_txt = getattr(resp, "text", "")
            if isinstance(raw_txt, str):
                resp_text = raw_txt[:1000]
        except Exception:
            resp_text = ""
    low = f"{msg} {resp_text}".lower() if resp_text else msg.lower()

    # Explicit transient Ark error codes that may carry HTTP 400/403 ("Forbidden" / "Bad Request")
    # (e.g., freshly uploaded file still InProgress or transient security service glitch).
    # Must run BEFORE `non_retryable_keywords` so `"forbidden"` never shadows `OperationDenied.InvalidState`.
    if any(
        k in low
        for k in (
            "operationdenied.invalidstate",
            "contentsecuritydetectionerror",
        )
    ):
        return True

    # Vendor-scoped numeric envelope code classification (evaluated BEFORE generic keywords/HTTP codes
    # because MiniMax 1002 is transient rate-limit whereas Kling 1000..1004 is non-retryable auth!).
    vendor_codes: set[int] = set()
    raw_exc_code = getattr(exc, "code", None)
    if raw_exc_code is not None and not isinstance(raw_exc_code, bool):
        try:
            vendor_codes.add(int(str(raw_exc_code).strip()))
        except (TypeError, ValueError):
            pass
    for m_vc in re.findall(r"\b(1[0-3]\d{2}|2013|2049)\b", low):
        try:
            vendor_codes.add(int(m_vc))
        except ValueError:
            pass

    is_kling_err = any(k in low for k in ("kling", "可灵"))
    is_minimax_err = any(
        k in low for k in ("minimax", "hailuo", "海螺", "speech-2", "music-3")
    )
    if vendor_codes:
        if is_kling_err:
            if vendor_codes & {
                1000,
                1001,
                1002,
                1003,
                1004,
                1100,
                1101,
                1102,
                1200,
                1201,
                1202,
                1203,
                1301,
            }:
                return False
            if vendor_codes & {1302, 1303}:
                return True
        elif is_minimax_err:
            if vendor_codes & {1004, 1008, 1026, 1027, 2013, 2049, 2153}:
                return False
            if vendor_codes & {1000, 1001, 1002, 1024}:
                return True
        else:
            if vendor_codes & {1008, 1026, 1027, 1100, 1101, 1102, 1301, 2013, 2049, 2153}:
                return False
            if vendor_codes & {1302, 1303}:
                return True

    # Evaluate non-retryable raw 429 quota errors and keywords BEFORE HTTP status codes
    # so non-retryable 429s (SetLimitExceeded, TPD/AFP/Account/FreeTrial/periodic quotas)
    # never short-circuit to retry!
    if "free trial quota" in low:
        return False
    if "quotaexceeded" in low and any(
        k in low for k in ("5-hour", "weekly", "monthly", "usage quota", "reset at")
    ):
        return False

    non_retryable_keywords = (
        "invalid_api_key",
        "unauthorized",
        "forbidden",
        "insufficient",
        "balance",
        "arrearage",
        "invalidparameter",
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
        "modelaccounttpdratelimitexceeded",
        "agentplanquotaexceeded",
        "accountquotaexceeded",
        "inputcontentblocked",
        "requestbodytoolarge",
        "requesttoolarge",
        "outofcontexterror",
        "context_window_exceeded",
        "invalidaccountstatus",
        "closedendpoint",
        "endpointnotrunning",
        "invalidimageurl",
        "invalidpixellimit",
        "too_many_images",
        "doubaosearchfreequotaexceeded",
        "免费额度已用尽",
        "额度不足",
        "资源包不足",
        "鉴权失败",
        "尚未开通",
        "日配额",
        "周期配额",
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
    if any(k in low for k in non_retryable_keywords):
        return False

    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(resp, "status_code", None)
    if isinstance(status_code, int):
        if status_code in (400, 401, 402, 403, 404, 410, 412, 413, 422):
            return False
        if status_code in (408, 429, 500, 502, 503, 504):
            return True

    if _NON_RETRYABLE_STATUS_RE.search(low):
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
        "operationdenied.invalidstate",
        "modelloading",
        "serviceconnectionrefused",
        "noavailableservice",
        "accountflowlimitexceeded",
        "upstreamratelimitexceeded",
        "admissionqueuefull",
        "排队中任务数",
        "contentsecuritydetectionerror",
        "modelaccountipmratelimitexceeded",
    )
    return any(k in low for k in transient_keywords)


def _node_ts_tuple(nd: CanvasNode) -> tuple[str, str, int]:
    return (
        nd.id,
        nd.updated_at.isoformat() if nd.updated_at else "",
        int(nd.version or 1),
    )


def _resolve_task_provider_key(node_type: str, raw_model_spec: str | None) -> str:
    """Resolve canonical provider namespace (`volcengine`, `dashscope`, `minimax`, `kling`, `deepseek`)."""
    mod = str(node_type or "").strip().lower()
    norm_spec, err = normalize_node_model_spec(mod, raw_model_spec)
    eff_spec = norm_spec if (norm_spec and err is None) else None
    if not eff_spec and raw_model_spec is not None:
        raw_s = str(raw_model_spec).strip()
        if raw_s and raw_s.lower() not in ("none", "null", "default", "auto"):
            eff_spec = raw_s
    if not eff_spec:
        eff_spec = DEFAULT_NODE_MODELS.get(mod, "")
    eff_low = str(eff_spec or "").strip().lower()
    if ":" in eff_low:
        prefix = eff_low.split(":", 1)[0].strip()
        if prefix in ("bailian", "aliyun", "dashscope"):
            return "dashscope"
        if prefix in ("ark", "doubao", "volcengine"):
            return "volcengine"
        if prefix in ("minimax", "hailuo"):
            return "minimax"
        if prefix == "kling":
            return "kling"
        if prefix:
            return prefix
    if "kling" in eff_low:
        return "kling"
    if any(
        k in eff_low
        for k in ("minimax", "hailuo", "speech-2", "speech-0", "music-3", "music-2")
    ):
        return "minimax"
    if any(
        k in eff_low
        for k in (
            "happywan",
            "happy-wan",
            "wan3",
            "wan2",
            "wan-",
            "wanx",
            "qwen",
            "cosyvoice",
            "z-image",
            "voice-enrollment",
        )
    ):
        return "dashscope"
    if "deepseek" in eff_low:
        return "deepseek"
    if any(
        k in eff_low
        for k in ("seedance", "seedream", "doubao", "seed-audio", "seed-icl", "seed-evolving")
    ):
        return "volcengine"
    return "default"


async def _acquire_concurrency_claim_lock(
    scope_key: str,
    assigned_agent: str,
    provider_key: str = "default",
) -> tuple[str, str] | None:
    """Acquire a short-lived Redis mutex serializing concurrency check + DB claim.

    Returns `(lock_key, token)` when acquired, `None` when Redis is unavailable (graceful fallback),
    or raises `Retry(defer=2)` if contended beyond brief local retries.
    """
    lock_key = f"lumen:conc_claim:{scope_key}:{provider_key}:{assigned_agent}"
    token = str(uuid.uuid4())
    for attempt in range(5):
        try:
            acquired = await get_redis().set(lock_key, token, nx=True, px=5000)
        except Exception:
            return None
        if acquired:
            return lock_key, token
        if attempt < 4:
            await asyncio.sleep(0.05)
    raise Retry(defer=2)


async def _release_concurrency_claim_lock(lock_info: tuple[str, str] | None) -> None:
    if lock_info is None:
        return
    lock_key, token = lock_info
    script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    else
        return 0
    end
    """
    try:
        await get_redis().eval(script, 1, lock_key, token)
    except Exception:
        pass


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
        state["heartbeat_at"] = datetime.now(UTC).isoformat()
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
    extra_updated_nodes: Sequence[CanvasNode] | None = None,
    deferred_sse_events: list[tuple[str, CanvasEvent]] | None = None,
    extra_changeset_entries: list[dict[str, Any]] | None = None,
    prune_cancelled_changeset: bool = False,
    guard_running_task_id: str | None = None,
    allow_cancelled_parent_for_graceful_land: bool = False,
) -> bool:
    """Cascade-cancel any downstream `depends_on` tasks and recompute `AgentRun.state['cost']`.

    When `guard_running_task_id` is provided, verifies under the `AgentRun FOR UPDATE` lock
    (and before flushing caller mutations) that neither the parent run nor the target task
    has been concurrently cancelled/finalized in DB. Returns `False` (after rollback) if skipped.
    """
    # 1. Acquire `AgentRun FOR UPDATE` FIRST under `no_autoflush` (canonical PG lock order:
    #    `AgentRun -> TaskItem/CanvasNode`) so caller's pending TaskItem/CanvasNode mutations
    #    never flush before the parent run lock is held (prevents AB-BA deadlock with `/stop`/`/approve`).
    stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    with db.no_autoflush:
        parent_run = await db.scalar(stmt)
        if guard_running_task_id:
            t_guard_row = (
                await db.execute(
                    select(TaskItem.status, TaskItem.result_payload)
                    .where(TaskItem.id == guard_running_task_id)
                    .execution_options(populate_existing=True)
                )
            ).first()
            db_task_status = t_guard_row[0] if t_guard_row is not None else None
            db_task_pl = t_guard_row[1] if t_guard_row is not None else None
            is_allowed_graceful_land = (
                allow_cancelled_parent_for_graceful_land
                and db_task_status == "running"
                and isinstance(db_task_pl, dict)
                and bool(db_task_pl.get("stop_after_land"))
            )
            if (
                (
                    parent_run is not None
                    and parent_run.status == "cancelled"
                    and not is_allowed_graceful_land
                )
                or db_task_status != "running"
            ):
                await db.rollback()
                return False

    # Flush caller's pending TaskItem/CanvasNode writes safely AFTER `AgentRun` lock is held,
    # before querying `all_tasks` with `populate_existing=True` so dirty caller mutations are preserved.
    await db.flush()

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
    cascade_reset_nodes: list[CanvasNode] = []
    pending_sse: list[tuple[str, CanvasEvent]] = []
    while changed:
        changed = False
        for t in all_tasks:
            if t.status in ("pending", "ready") and any(
                d in bad_ids for d in list(t.depends_on or [])
            ):
                t.status = "cancelled"
                t.error_message = f"{reason_prefix}，已自动取消下游任务"
                t_pl = dict(t.result_payload or {})
                if t_pl.get("awaiting_approval"):
                    t_pl["awaiting_approval"] = False
                    t.result_payload = t_pl
                    flag_modified(t, "result_payload")
                bad_ids.add(t.id)
                cancelled_downstream.append(t)
                changed = True

    cascade_target_nids = list(
        dict.fromkeys(str(t.target_node_id) for t in cancelled_downstream if t.target_node_id)
    )
    if cascade_target_nids:
        cascade_nodes_by_id = {
            n.id: n
            for n in (
                await db.scalars(select(CanvasNode).where(CanvasNode.id.in_(cascade_target_nids)))
            ).all()
        }
        for t in cancelled_downstream:
            if not t.target_node_id:
                continue
            dnd = cascade_nodes_by_id.get(str(t.target_node_id))
            if dnd and dnd.status in ("queued", "needs_review"):
                dnd.status = _reset_cancelled_node_status(dnd)
                if dnd.status == "idle":
                    dnd_cfg = dict(dnd.config or {})
                    dnd_cfg["last_skip_reason"] = "cancelled"
                    dnd.config = dnd_cfg
                    flag_modified(dnd, "config")
                cascade_reset_nodes.append(dnd)
                dnd_skip_rsn = (dnd.config or {}).get("last_skip_reason")
                pending_sse.append(
                    (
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
                                **({"last_skip_reason": dnd_skip_rsn} if dnd_skip_rsn else {}),
                            },
                        ),
                    )
                )

    # Flush downstream cascade TaskItem/CanvasNode mutations safely under `AgentRun` lock
    # so post-flush `updated_at` timestamps are fresh for `_node_ts_tuple`.
    await db.flush()

    cost_payload: dict[str, Any] | None = None
    parent_tid: str | None = None
    run_transition_event: CanvasEvent | None = None
    if parent_run is not None:
        st = dict(parent_run.state or {})
        cost_obj = RunCostTracker.from_dict(st.get("cost"))
        gen_cny, res_cny = await _recompute_task_costs_ssot(db, run_id)
        cost_obj.generation_cny = gen_cny
        cost_obj.reserved_cny = res_cny
        st["cost"] = cost_obj.to_dict()
        # Authoritative pruning of `waiting_approval_task_ids` under `AgentRun FOR UPDATE`
        # (removing ALL cascade-cancelled `bad_ids`, not just the root task) and safe exit
        # from `waiting_approval` when zero approval tasks remain.
        prev_wait_ids = [
            str(wid)
            for wid in list(st.get("waiting_approval_task_ids") or [])
            if str(wid or "").strip()
        ]
        active_waiting_approval_set = {
            t.id
            for t in all_tasks
            if t.id not in bad_ids
            and t.status == "pending"
            and bool((t.result_payload or {}).get("awaiting_approval"))
        }
        remaining_wait_ids = [
            wid
            for wid in prev_wait_ids
            if wid not in bad_ids and wid in active_waiting_approval_set
        ]
        if bad_ids and (prev_wait_ids or parent_run.status == "waiting_approval"):
            st["waiting_approval_task_ids"] = remaining_wait_ids
            if (
                parent_run.status == "waiting_approval"
                and not remaining_wait_ids
                and not active_waiting_approval_set
            ):
                st["approval_plan_note"] = ""
                remaining_active_tasks = [
                    t
                    for t in all_tasks
                    if t.id not in bad_ids and t.status in ("pending", "ready", "running")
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
                    has_completed_task = any(
                        t.id not in bad_ids and t.status == "completed" for t in all_tasks
                    )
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
        if extra_updated_nodes:
            for upd_nd in extra_updated_nodes:
                if upd_nd is not None:
                    node_updates.append(_node_ts_tuple(upd_nd))
        for dnd in cascade_reset_nodes:
            node_updates.append(_node_ts_tuple(dnd))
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

    # Publish ALL buffered SSE events strictly AFTER `db.commit()` succeeds!
    if deferred_sse_events:
        for ev_cid, ev_obj in deferred_sse_events:
            await _safe_publish(ev_cid, ev_obj)
    for ev_cid, ev_obj in pending_sse:
        await _safe_publish(ev_cid, ev_obj)
    for ct in cancelled_downstream:
        await _safe_set_task_cancelled(ct.id)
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
    if run_transition_event is not None:
        await _safe_publish(canvas_id, run_transition_event)
    return True


async def execute_generation_task(
    *,
    task_id: str,
    models: ModelRegistry | None = None,
    storage: StorageProvider | None = None,
    job_try: int = 1,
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
        node = await db.get(CanvasNode, task.target_node_id) if task.target_node_id else None
        try:
            est_cny_check = float(payload.get("estimated_cny") or 0.0)
        except (TypeError, ValueError):
            est_cny_check = 0.0
        live_est_cny = 0.0
        if node is not None:
            node_cfg_hc = dict(node.config or {})
            modality_hc = node.node_type
            eff_model_hc = node_cfg_hc.get("model") or payload.get("model_spec")
            eff_params_hc = dict(node_cfg_hc.get("params") or payload.get("params") or {})
            if isinstance(payload.get("params"), dict) and isinstance(
                node_cfg_hc.get("params"), dict
            ):
                eff_params_hc = {**dict(payload["params"]), **dict(node_cfg_hc["params"])}
            if modality_hc == "audio" and not str(eff_params_hc.get("prompt") or "").strip():
                live_prompt_hc = str(
                    node_cfg_hc.get("prompt") or task.instruction or payload.get("prompt") or ""
                ).strip()
                if live_prompt_hc:
                    eff_params_hc["prompt"] = live_prompt_hc
            live_est_cny, _ = estimate_generation_cost_cny(
                modality_hc, eff_model_hc, eff_params_hc
            )
            est_cny_check = max(est_cny_check, float(live_est_cny))
        if (
            run_id
            and est_cny_check > float(HIGH_COST_APPROVAL_THRESHOLD_CNY)
            and not payload.get("explicitly_approved")
            and not payload.get("high_cost_approved")
        ):
            is_pg_hc = (
                db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            )
            run_stmt_hc = (
                select(AgentRun)
                .where(AgentRun.id == run_id)
                .execution_options(populate_existing=True)
            )
            if is_pg_hc:
                run_stmt_hc = run_stmt_hc.with_for_update()
            with db.no_autoflush:
                run_row = await db.scalar(run_stmt_hc)

            if run_row is None or run_row.status in ("completed", "cancelled", "failed"):
                if live_est_cny > 0:
                    payload["estimated_cny"] = round(est_cny_check, 4)
                payload["awaiting_approval"] = False
                task.result_payload = payload
                flag_modified(task, "result_payload")
                task.status = "cancelled"
                cancel_msg = (
                    f"单项预估费用（约 ¥{est_cny_check:.2f}）超过 "
                    f"¥{HIGH_COST_APPROVAL_THRESHOLD_CNY:.0f} 高成本保护阈值，"
                    "后台自动任务已中止；请在节点面板核对参数后手动点击生成"
                )
                task.error_message = cancel_msg
                hc_abort_nodes: list[CanvasNode] = []
                hc_abort_sse: list[tuple[str, CanvasEvent]] = []
                if node is not None:
                    if node.status in ("queued", "needs_review", "generating"):
                        node.status = _reset_cancelled_node_status(node)
                        hc_abort_nodes.append(node)
                    hc_abort_sse.append(
                        (
                            task.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=task.canvas_id,
                                run_id=run_id,
                                node_id=node.id,
                                data={
                                    "status": node.status,
                                    "progress": 0,
                                    "message": cancel_msg,
                                },
                            ),
                        )
                    )
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task.canvas_id,
                    failed_or_cancelled_ids={task.id},
                    reason_prefix=f"前置任务「{task.title}」因高成本保护已中止",
                    extra_updated_nodes=hc_abort_nodes or None,
                    deferred_sse_events=hc_abort_sse or None,
                    prune_cancelled_changeset=True,
                )
                await _safe_set_task_cancelled(task.id)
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
                            "error": cancel_msg,
                        },
                    ),
                )
                return {
                    "status": "cancelled",
                    "task_id": task_id,
                    "reason": "high_cost_terminal_run_aborted",
                }

            sib_rows_hc = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(
                            TaskItem.run_id == run_id,
                            TaskItem.status.in_(("pending", "ready")),
                        )
                        .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            if all(r.id != task.id for r in sib_rows_hc):
                sib_rows_hc.insert(0, task)
            gated_ids_hc: set[str] = {task.id}
            changed_hc = True
            while changed_hc:
                changed_hc = False
                for r_sib in sib_rows_hc:
                    if r_sib.id not in gated_ids_hc and any(
                        dep_id in gated_ids_hc for dep_id in list(r_sib.depends_on or [])
                    ):
                        gated_ids_hc.add(r_sib.id)
                        changed_hc = True
            gated_rows_hc = [r_sib for r_sib in sib_rows_hc if r_sib.id in gated_ids_hc]
            gated_nids_hc = list(
                dict.fromkeys(
                    str(gr.target_node_id) for gr in gated_rows_hc if gr.target_node_id
                )
            )
            gated_nodes_by_id_hc: dict[str, CanvasNode] = {}
            if node is not None:
                gated_nodes_by_id_hc[node.id] = node
            missing_gated_nids_hc = [
                nid for nid in gated_nids_hc if nid not in gated_nodes_by_id_hc
            ]
            if missing_gated_nids_hc:
                gn_rows_hc = list(
                    (
                        await db.scalars(
                            select(CanvasNode)
                            .where(CanvasNode.id.in_(missing_gated_nids_hc))
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                for gn_hc in gn_rows_hc:
                    gated_nodes_by_id_hc[gn_hc.id] = gn_hc

            parked_nodes_sse_hc: list[CanvasNode] = []
            for gr_hc in gated_rows_hc:
                g_pl_hc = (
                    dict(payload) if gr_hc.id == task.id else dict(gr_hc.result_payload or {})
                )
                if gr_hc.id == task.id:
                    if live_est_cny > 0:
                        g_pl_hc["estimated_cny"] = round(est_cny_check, 4)
                    if node is not None:
                        ncfg_sync_hc = dict(node.config or {})
                        if ncfg_sync_hc.get("model"):
                            norm_hc_m, _ = normalize_node_model_spec(
                                node.node_type, ncfg_sync_hc.get("model")
                            )
                            g_pl_hc["model_spec"] = norm_hc_m or ncfg_sync_hc.get("model")
                        if (
                            isinstance(ncfg_sync_hc.get("params"), dict)
                            and ncfg_sync_hc.get("params")
                        ):
                            g_pl_hc["params"] = {
                                **dict(g_pl_hc.get("params") or {}),
                                **dict(ncfg_sync_hc["params"]),
                            }
                    g_pl_hc["high_cost_guard"] = True
                    payload = g_pl_hc
                g_pl_hc["awaiting_approval"] = True
                gr_hc.result_payload = g_pl_hc
                gr_hc.status = "pending"
                flag_modified(gr_hc, "result_payload")
                if gr_hc.target_node_id:
                    gnd_hc = gated_nodes_by_id_hc.get(str(gr_hc.target_node_id))
                    if gnd_hc is not None and gnd_hc.status in ("queued", "idle"):
                        gnd_hc.status = "needs_review"
                        if gnd_hc not in parked_nodes_sse_hc:
                            parked_nodes_sse_hc.append(gnd_hc)

            transitioned_run_hc = False
            cost_dict_hc: dict[str, Any] | None = None
            wa_event_hc: CanvasEvent | None = None
            if run_row.status not in ("planning", "running"):
                transitioned_run_hc = True
                run_row.status = "waiting_approval"
                st_hc = dict(run_row.state or {})
                wa_ids_hc = list(st_hc.get("waiting_approval_task_ids") or [])
                for gr_hc in gated_rows_hc:
                    if gr_hc.id not in wa_ids_hc:
                        wa_ids_hc.append(gr_hc.id)
                st_hc["waiting_approval_task_ids"] = wa_ids_hc
                st_hc["active_generation_task_ids"] = [
                    tid
                    for tid in list(st_hc.get("active_generation_task_ids") or [])
                    if tid not in gated_ids_hc
                ]
                hc_note = (
                    f"高成本任务保护：「{task.title}」(约 ¥{est_cny_check:.2f}) "
                    f"单项预估超过 ¥{HIGH_COST_APPROVAL_THRESHOLD_CNY:.0f}，"
                    "已自动转为待确认，请核对时长/模型后确认执行。"
                )
                cur_note_hc = str(st_hc.get("approval_plan_note") or "").strip()
                if not cur_note_hc:
                    st_hc["approval_plan_note"] = hc_note[:240]
                elif hc_note not in cur_note_hc:
                    st_hc["approval_plan_note"] = f"{hc_note}；{cur_note_hc}"[:240]
                await db.flush()
                if parked_nodes_sse_hc:
                    _refresh_changeset_node_timestamps(st_hc, parked_nodes_sse_hc)
                cost_hc = RunCostTracker.from_dict(st_hc.get("cost"))
                gen_ssot, res_ssot = await _recompute_task_costs_ssot(db, run_id)
                cost_hc.generation_cny = gen_ssot
                cost_hc.reserved_cny = res_ssot
                cost_dict_hc = cost_hc.to_dict()
                st_hc["cost"] = cost_dict_hc
                run_row.state = st_hc
                flag_modified(run_row, "state")

                a_rows_hc = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(TaskItem.id.in_(wa_ids_hc or [task.id]))
                            .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                approval_rows_hc = (
                    [
                        t
                        for t in a_rows_hc
                        if t.status in ("pending", "ready")
                        and bool((t.result_payload or {}).get("awaiting_approval"))
                    ]
                    or [t for t in a_rows_hc if t.status in ("pending", "ready")]
                    or gated_rows_hc
                )
                req_uid_hc = payload.get("requester_user_id") or (
                    dict(st_hc.get("run_config") or {}).get("requester_user_id")
                )
                wa_event_hc = CanvasEvent(
                    type="run.waiting_approval",
                    canvas_id=run_row.canvas_id,
                    run_id=run_id,
                    thread_id=run_row.thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": run_row.thread_id,
                        "status": "waiting_approval",
                        "requester_user_id": req_uid_hc,
                        "pending_task_ids": [t.id for t in approval_rows_hc],
                        "pending_titles": [t.title for t in approval_rows_hc],
                        "waiting_titles": [t.title for t in approval_rows_hc],
                        "approval_plan_note": str(st_hc.get("approval_plan_note") or ""),
                        "high_cost_warning": any(
                            requires_high_cost_approval(
                                (t.result_payload or {}).get("estimated_cny")
                            )
                            for t in approval_rows_hc
                        ),
                        "estimated_cny": round(
                            sum(
                                float((t.result_payload or {}).get("estimated_cny") or 0.0)
                                for t in approval_rows_hc
                            ),
                            4,
                        ),
                        "tasks": [
                            {
                                "id": t.id,
                                "run_id": t.run_id,
                                "thread_id": (t.result_payload or {}).get("thread_id")
                                or run_row.thread_id,
                                "title": t.title,
                                "target_node_id": t.target_node_id,
                                "status": t.status,
                                "estimated_cny": float(
                                    (t.result_payload or {}).get("estimated_cny") or 0.0
                                ),
                                "high_cost_warning": requires_high_cost_approval(
                                    (t.result_payload or {}).get("estimated_cny")
                                ),
                                "modality": (t.result_payload or {}).get("modality")
                                or (t.assigned_agent or "").removesuffix("_agent")
                                or None,
                                "model_spec": (t.result_payload or {}).get("model_spec"),
                                "params": (
                                    (t.result_payload or {}).get("params")
                                    if isinstance(
                                        (t.result_payload or {}).get("params"), dict
                                    )
                                    else None
                                ),
                                "depends_on": list(t.depends_on or []),
                                "awaiting_approval": bool(
                                    (t.result_payload or {}).get("awaiting_approval")
                                ),
                            }
                            for t in approval_rows_hc
                        ],
                    },
                )
            await db.commit()
            for pnd_hc in parked_nodes_sse_hc:
                await _safe_publish(
                    task.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=task.canvas_id,
                        run_id=run_id,
                        node_id=pnd_hc.id,
                        data={"status": "needs_review", "progress": 0},
                    ),
                )
            for gr_hc in gated_rows_hc:
                gr_pl_hc = dict(gr_hc.result_payload or {})
                await _safe_publish(
                    gr_hc.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=gr_hc.canvas_id,
                        run_id=run_id,
                        node_id=gr_hc.target_node_id,
                        data={
                            "task_id": gr_hc.id,
                            "status": "pending",
                            "progress": 0,
                            "awaiting_approval": True,
                            "estimated_cny": float(gr_pl_hc.get("estimated_cny") or 0.0),
                        },
                    ),
                )
            if transitioned_run_hc:
                if cost_dict_hc is not None:
                    await _safe_publish(
                        run_row.canvas_id,
                        CanvasEvent(
                            type="run.cost",
                            canvas_id=run_row.canvas_id,
                            run_id=run_id,
                            thread_id=run_row.thread_id,
                            data={"run_id": run_id, **cost_dict_hc},
                        ),
                    )
                if wa_event_hc is not None:
                    await _safe_publish(run_row.canvas_id, wa_event_hc)
            return {
                "status": "skipped",
                "task_id": task_id,
                "reason": "high_cost_approval_required",
            }
        req_uid = payload.get("requester_user_id")
        allow_sandbox = bool(payload.get("allow_sandbox", False))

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
            await _safe_set_task_cancelled(task.id)
            await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}

        run_cancelled_pre = await _ar.is_run_cancelled(run_id)
        task_cancelled_pre = await is_task_cancelled(task_id)
        allow_graceful_resume_pre = (
            task.status == "ready"
            and run_cancelled_pre
            and not task_cancelled_pre
            and bool(payload.get("stop_after_land"))
            and bool(str(payload.get("provider_task_id") or "").strip())
        )
        if (run_cancelled_pre and not allow_graceful_resume_pre) or task_cancelled_pre:
            cancel_pre_msg = "任务已手动停止" if run_cancelled_pre else "任务已取消"
            task.status = "cancelled"
            task.error_message = task.error_message or cancel_pre_msg
            pre_cancel_nodes: list[CanvasNode] = []
            pre_cancel_sse: list[tuple[str, CanvasEvent]] = []
            if node.status in ("queued", "needs_review"):
                node.status = _reset_cancelled_node_status(node)
                pre_cancel_nodes.append(node)
                pre_cancel_sse.append(
                    (
                        task.canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=task.canvas_id,
                            run_id=run_id,
                            node_id=node.id,
                            data={"status": node.status, "progress": 0, "message": cancel_pre_msg},
                        ),
                    )
                )
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix=cancel_pre_msg,
                extra_updated_nodes=pre_cancel_nodes or None,
                deferred_sse_events=pre_cancel_sse or None,
                prune_cancelled_changeset=True,
            )
            await _safe_set_task_cancelled(task.id)
            if not run_cancelled_pre:
                await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}

        await db.refresh(node)
        if bool((node.config or {}).get("locked")):
            lock_msg = "节点在排队期间被用户锁定，已自动跳过生成"
            task.status = "cancelled"
            task.error_message = lock_msg
            lock_updated_nodes: list[CanvasNode] = []
            lock_sse: list[tuple[str, CanvasEvent]] = []
            if node.status in ("queued", "needs_review"):
                node.status = _reset_cancelled_node_status(node)
                lock_updated_nodes.append(node)
                lock_sse.append(
                    (
                        task.canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=task.canvas_id,
                            run_id=run_id,
                            node_id=node.id,
                            data={"status": node.status, "progress": 0, "message": lock_msg},
                        ),
                    )
                )
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix=f"前置节点「{node.title or task.title}」已上锁跳过",
                extra_updated_nodes=lock_updated_nodes or None,
                deferred_sse_events=lock_sse or None,
                prune_cancelled_changeset=True,
            )
            await _safe_set_task_cancelled(task.id)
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

        conc_scope = str(req_uid or task.canvas_id or "anon")
        raw_model_spec_pre = (node.config or {}).get("model") or payload.get("model_spec")
        norm_spec_pre, norm_err_pre = normalize_node_model_spec(
            node.node_type, raw_model_spec_pre
        )
        effective_model_spec_pre = (
            norm_spec_pre
            if (norm_spec_pre and norm_err_pre is None)
            else (
                str(raw_model_spec_pre).strip()
                if raw_model_spec_pre is not None and str(raw_model_spec_pre).strip()
                else DEFAULT_NODE_MODELS.get(node.node_type)
            )
        )
        provider_key = _resolve_task_provider_key(node.node_type, raw_model_spec_pre)
        limit = resolve_user_concurrency_limit(node.node_type, provider_key)
        conc_lock = await _acquire_concurrency_claim_lock(
            conc_scope, task.assigned_agent, provider_key
        )
        started_at_iso = datetime.now(UTC).isoformat()
        try:
            is_pg_claim = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            if is_pg_claim:
                await db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": f"lumen:conc:{conc_scope}:{provider_key}:{task.assigned_agent}"},
                )
                req_uid_expr = TaskItem.result_payload.op("->>")("requester_user_id")
                running_rows = (
                    await db.execute(
                        select(TaskItem.result_payload, TaskItem.target_node_id).where(
                            TaskItem.status == "running",
                            TaskItem.assigned_agent == task.assigned_agent,
                            req_uid_expr == str(req_uid)
                            if req_uid is not None
                            else req_uid_expr.is_(None),
                        )
                    )
                ).all()
            else:
                raw_running_rows = (
                    await db.execute(
                        select(TaskItem.result_payload, TaskItem.target_node_id).where(
                            TaskItem.status == "running",
                            TaskItem.assigned_agent == task.assigned_agent,
                        )
                    )
                ).all()
                running_rows = [
                    (pl_r, tid_r)
                    for pl_r, tid_r in raw_running_rows
                    if (pl_r or {}).get("requester_user_id") == req_uid
                ]

            legacy_node_ids = list(
                {
                    str(tid_r)
                    for pl_r, tid_r in running_rows
                    if tid_r
                    and not str((pl_r or {}).get("provider_key") or "").strip()
                    and not str((pl_r or {}).get("model_spec") or "").strip()
                }
            )
            legacy_nodes_by_id: dict[str, CanvasNode] = {}
            if legacy_node_ids:
                legacy_nodes = (
                    await db.scalars(
                        select(CanvasNode).where(CanvasNode.id.in_(legacy_node_ids))
                    )
                ).all()
                legacy_nodes_by_id = {n.id: n for n in legacy_nodes}

            user_running = 0
            for pl_r, tid_r in running_rows:
                pl_dict = pl_r if isinstance(pl_r, dict) else {}
                row_pk = str(pl_dict.get("provider_key") or "").strip().lower()
                if not row_pk:
                    row_mod = str(pl_dict.get("modality") or node.node_type or "").strip().lower()
                    row_ms = pl_dict.get("model_spec")
                    if not row_ms and tid_r and str(tid_r) in legacy_nodes_by_id:
                        lnd = legacy_nodes_by_id[str(tid_r)]
                        row_mod = str(lnd.node_type or row_mod).strip().lower()
                        row_ms = (lnd.config or {}).get("model")
                    row_pk = _resolve_task_provider_key(row_mod, row_ms)
                if row_pk == provider_key:
                    user_running += 1

            if user_running >= limit:
                raise Retry(defer=min(20, 4 + max(1, int(job_try))))

            fresh_claim_stmt = (
                select(TaskItem)
                .where(TaskItem.id == task_id)
                .execution_options(populate_existing=True)
            )
            if is_pg_claim:
                fresh_claim_stmt = fresh_claim_stmt.with_for_update()
            fresh_claim_row = await db.scalar(fresh_claim_stmt)
            if fresh_claim_row is None or fresh_claim_row.status not in ("pending", "ready"):
                await db.rollback()
                return {"status": "skipped", "task_id": task_id}

            claim_payload = {
                **dict(fresh_claim_row.result_payload or {}),
                "provider_key": provider_key,
                "started_at": started_at_iso,
            }
            if effective_model_spec_pre:
                claim_payload["model_spec"] = effective_model_spec_pre

            # Atomic conditional claim (`pending`/`ready` -> `running`) under lock!
            claim = await db.execute(
                update(TaskItem)
                .where(TaskItem.id == task_id, TaskItem.status.in_(("pending", "ready")))
                .values(status="running", progress=15, result_payload=claim_payload)
            )
            await db.commit()
        finally:
            await _release_concurrency_claim_lock(conc_lock)
        if (claim.rowcount or 0) != 1:
            return {"status": "skipped", "task_id": task_id}

        succeeded = False
        is_graceful_land = False
        output: Any = None
        completed_upd: tuple[str, str, int] | None = None
        extra_node_upds: list[tuple[str, str, int]] = []
        extra_updated_nodes_final: list[CanvasNode] = []
        deferred_sse_final: list[tuple[str, CanvasEvent]] = []
        extra_sub_cs: list[dict[str, Any]] = []
        node_id_str = str(node.id)
        try:
            await db.refresh(task)
            payload = dict(task.result_payload or {})
            await db.refresh(node)
            if bool((node.config or {}).get("locked")):
                lock_msg = "节点在排队期间被用户锁定，已自动跳过生成"
                task.status = "cancelled"
                task.progress = 0
                task.error_message = lock_msg
                post_lock_nodes: list[CanvasNode] = []
                post_lock_sse: list[tuple[str, CanvasEvent]] = []
                if node.status in ("queued", "needs_review", "generating"):
                    node.status = _reset_cancelled_node_status(node)
                    post_lock_nodes.append(node)
                    post_lock_sse.append(
                        (
                            task.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=task.canvas_id,
                                run_id=run_id,
                                node_id=node.id,
                                data={"status": node.status, "progress": 0, "message": lock_msg},
                            ),
                        )
                    )
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task.canvas_id,
                    failed_or_cancelled_ids={task.id},
                    reason_prefix=f"前置节点「{node.title or task.title}」已上锁跳过",
                    extra_updated_nodes=post_lock_nodes or None,
                    deferred_sse_events=post_lock_sse or None,
                    prune_cancelled_changeset=True,
                )
                await _safe_set_task_cancelled(task.id)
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
                        "started_at": payload.get("started_at") or started_at_iso,
                        "provider_key": provider_key,
                        "agent_name": payload.get("agent_name", "Agent"),
                        **({"graceful_landing": True} if payload.get("stop_after_land") else {}),
                    },
                ),
            )

            # Honor any user edits to `node.config` (prompt, params, AND model!) made before approval!
            node_cfg = dict(node.config or {})
            params_to_run = {
                **dict(payload.get("params") or {}),
                **dict(node_cfg.get("params") or {}),
            }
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
            elif allows_empty_generation_prompt(node.node_type, model_spec, params_to_run):
                if "prompt" in node_cfg and node_cfg.get("prompt") is not None:
                    prompt_to_run = str(node_cfg.get("prompt")).strip()
                else:
                    prompt_to_run = str(task.instruction or "").strip()
            else:
                prompt_to_run = (
                    str(node_cfg.get("prompt") or "").strip()
                    or str(task.instruction or "").strip()
                    or str(node.title or "").strip()
                )
            ephemeral_inpaint = (
                dict(payload["ephemeral_inpaint"])
                if isinstance(payload.get("ephemeral_inpaint"), dict)
                else None
            )

            # If user upgraded model/params in UI while queued, recompute estimate & verify budget before execution!
            est_params_to_run = (
                {**params_to_run, "prompt": prompt_to_run}
                if (node.node_type == "audio" and prompt_to_run)
                else params_to_run
            )
            recomputed_est, _ = estimate_generation_cost_cny(
                node.node_type, model_spec, est_params_to_run
            )
            old_est = float(payload.get("estimated_cny") or 0.0)
            if abs(recomputed_est - old_est) > 1e-6 or model_spec != payload.get("model_spec"):
                if recomputed_est > old_est + 1e-6:
                    parent_run_chk = await db.scalar(
                        select(AgentRun)
                        .where(AgentRun.id == run_id)
                        .execution_options(populate_existing=True)
                    )
                    if parent_run_chk is not None:
                        cost_chk = RunCostTracker.from_dict(
                            (parent_run_chk.state or {}).get("cost")
                        )
                        gen_chk, res_chk = await _recompute_task_costs_ssot(db, run_id)
                        cost_chk.generation_cny = gen_chk
                        cost_chk.reserved_cny = res_chk
                        delta_est = recomputed_est - old_est
                        if not cost_chk.can_spend(delta_est):
                            task_cancelled_b = await is_task_cancelled(task_id)
                            run_cancelled_b = await _ar.is_run_cancelled(run_id)
                            await db.refresh(task)
                            is_stop_after_land_b = bool(
                                (task.result_payload or {}).get("stop_after_land")
                            )
                            if (
                                task_cancelled_b
                                or run_cancelled_b
                                or parent_run_chk.status == "cancelled"
                                or is_stop_after_land_b
                            ):
                                cancel_b_msg = "任务已手动停止"
                                task.status = "cancelled"
                                task.progress = 0
                                task.error_message = cancel_b_msg
                                budget_cancel_nodes: list[CanvasNode] = []
                                budget_cancel_sse: list[tuple[str, CanvasEvent]] = []
                                prev_node_st = node.status
                                if prev_node_st in ("queued", "needs_review", "generating"):
                                    node.status = _reset_cancelled_node_status(node)
                                    budget_cancel_nodes.append(node)
                                if (
                                    prev_node_st in ("queued", "needs_review", "generating")
                                    or is_stop_after_land_b
                                ):
                                    budget_cancel_sse.append(
                                        (
                                            task.canvas_id,
                                            CanvasEvent(
                                                type="node.status",
                                                canvas_id=task.canvas_id,
                                                run_id=run_id,
                                                node_id=node.id,
                                                data={
                                                    "status": node.status,
                                                    "progress": 0,
                                                    "message": cancel_b_msg,
                                                },
                                            ),
                                        )
                                    )
                                await _cascade_cancel_dependents_and_sync_cost(
                                    db,
                                    run_id=run_id,
                                    canvas_id=task.canvas_id,
                                    failed_or_cancelled_ids={task.id},
                                    reason_prefix=cancel_b_msg,
                                    extra_updated_nodes=budget_cancel_nodes or None,
                                    deferred_sse_events=budget_cancel_sse or None,
                                    prune_cancelled_changeset=True,
                                    guard_running_task_id=task.id,
                                    allow_cancelled_parent_for_graceful_land=(
                                        is_stop_after_land_b
                                        or run_cancelled_b
                                        or parent_run_chk.status == "cancelled"
                                    ),
                                )
                                await _safe_set_task_cancelled(task.id)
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
                                            "error": cancel_b_msg,
                                            "agent_name": payload.get("agent_name", "Agent"),
                                        },
                                    ),
                                )
                                if not (
                                    run_cancelled_b or parent_run_chk.status == "cancelled"
                                ):
                                    await _try_wake_run_if_ready(run_id)
                                return {"status": "cancelled", "task_id": task_id}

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
                            budget_applied = await _cascade_cancel_dependents_and_sync_cost(
                                db,
                                run_id=run_id,
                                canvas_id=task.canvas_id,
                                failed_or_cancelled_ids={task.id},
                                reason_prefix=f"前置任务「{task.title}」超出预算上限",
                                extra_updated_nodes=[node],
                                deferred_sse_events=[
                                    (
                                        task.canvas_id,
                                        CanvasEvent(
                                            type="node.status",
                                            canvas_id=task.canvas_id,
                                            run_id=run_id,
                                            node_id=node.id,
                                            data={
                                                "status": "failed",
                                                "progress": 0,
                                                "error": budget_err,
                                            },
                                        ),
                                    )
                                ],
                                guard_running_task_id=task.id,
                            )
                            if not budget_applied:
                                task_after_rb = await db.scalar(
                                    select(TaskItem)
                                    .where(TaskItem.id == task_id)
                                    .execution_options(populate_existing=True)
                                )
                                if (
                                    task_after_rb is not None
                                    and task_after_rb.status == "running"
                                    and bool(
                                        (task_after_rb.result_payload or {}).get("stop_after_land")
                                    )
                                ):
                                    cancel_rb_msg = "任务已手动停止"
                                    task_after_rb.status = "cancelled"
                                    task_after_rb.progress = 0
                                    task_after_rb.error_message = cancel_rb_msg
                                    node_rb = await db.scalar(
                                        select(CanvasNode)
                                        .where(CanvasNode.id == node_id_str)
                                        .execution_options(populate_existing=True)
                                    )
                                    rb_nodes: list[CanvasNode] = []
                                    rb_sse: list[tuple[str, CanvasEvent]] = []
                                    if node_rb is not None:
                                        if node_rb.status in (
                                            "queued",
                                            "needs_review",
                                            "generating",
                                        ):
                                            node_rb.status = _reset_cancelled_node_status(node_rb)
                                            rb_nodes.append(node_rb)
                                        rb_sse.append(
                                            (
                                                task_after_rb.canvas_id,
                                                CanvasEvent(
                                                    type="node.status",
                                                    canvas_id=task_after_rb.canvas_id,
                                                    run_id=run_id,
                                                    node_id=node_rb.id,
                                                    data={
                                                        "status": node_rb.status,
                                                        "progress": 0,
                                                        "message": cancel_rb_msg,
                                                    },
                                                ),
                                            )
                                        )
                                    await _cascade_cancel_dependents_and_sync_cost(
                                        db,
                                        run_id=run_id,
                                        canvas_id=task_after_rb.canvas_id,
                                        failed_or_cancelled_ids={task_after_rb.id},
                                        reason_prefix=cancel_rb_msg,
                                        extra_updated_nodes=rb_nodes or None,
                                        deferred_sse_events=rb_sse or None,
                                        prune_cancelled_changeset=True,
                                        guard_running_task_id=task_after_rb.id,
                                        allow_cancelled_parent_for_graceful_land=True,
                                    )
                                    await _safe_set_task_cancelled(task_after_rb.id)
                                    await _safe_publish(
                                        task_after_rb.canvas_id,
                                        CanvasEvent(
                                            type="task.item.updated",
                                            canvas_id=task_after_rb.canvas_id,
                                            run_id=run_id,
                                            node_id=task_after_rb.target_node_id,
                                            data={
                                                "task_id": task_after_rb.id,
                                                "status": "cancelled",
                                                "progress": 0,
                                                "error": cancel_rb_msg,
                                                "agent_name": payload.get("agent_name", "Agent"),
                                            },
                                        ),
                                    )
                                elif not await _ar.is_run_cancelled(run_id):
                                    await _try_wake_run_if_ready(run_id)
                                return {"status": "cancelled", "task_id": task_id}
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
                est_stmt = (
                    select(TaskItem)
                    .where(TaskItem.id == task_id)
                    .execution_options(populate_existing=True)
                )
                if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
                    est_stmt = est_stmt.with_for_update()
                fresh_task_est = await db.scalar(est_stmt)
                if fresh_task_est is not None:
                    merged_est_pl = {
                        **dict(fresh_task_est.result_payload or {}),
                        "estimated_cny": recomputed_est,
                        "model_spec": model_spec,
                        "provider_key": _resolve_task_provider_key(node.node_type, model_spec),
                    }
                    fresh_task_est.result_payload = merged_est_pl
                    flag_modified(fresh_task_est, "result_payload")
                    payload = dict(merged_est_pl)
                    task = fresh_task_est
                    await db.commit()

            last_db_cancel_check = time.monotonic()

            async def _task_cancel_check() -> bool:
                nonlocal last_db_cancel_check
                # `direct_runner._is_execution_cancelled()` already checks `is_run_cancelled(run_id)`.
                # Check Redis `is_task_cancelled` on every 1s tick, NEVER failing open on Redis error
                # (immediate DB fallback), plus a throttled 12s monotonic DB safety-net check.
                redis_failed = False
                try:
                    if await is_task_cancelled(task_id, raise_on_error=True):
                        return True
                except Exception:
                    redis_failed = True
                now_mono = time.monotonic()
                if (
                    not redis_failed
                    and (now_mono - last_db_cancel_check) < _DB_CANCEL_FALLBACK_INTERVAL_SEC
                ):
                    return False
                last_db_cancel_check = now_mono
                try:
                    async with _fresh_db_scope(db) as cdb:
                        cur_status = await cdb.scalar(
                            select(TaskItem.status)
                            .where(TaskItem.id == task_id)
                            .execution_options(populate_existing=True)
                        )
                        return cur_status == "cancelled"
                except Exception:
                    return False

            async def _persist_provider_task_id(provider_task_id: str) -> None:
                clean_ptid = str(provider_task_id or "").strip()
                if not clean_ptid:
                    return
                payload["provider_task_id"] = clean_ptid
                async with _fresh_db_scope(db) as pdb:
                    pt_stmt = (
                        select(TaskItem)
                        .where(TaskItem.id == task_id)
                        .execution_options(populate_existing=True)
                    )
                    if (
                        pdb.bind is not None
                        and getattr(pdb.bind.dialect, "name", "") == "postgresql"
                    ):
                        pt_stmt = pt_stmt.with_for_update()
                    pt_row = await pdb.scalar(pt_stmt)
                    if pt_row is not None:
                        pl_new = dict(pt_row.result_payload or {})
                        pl_new["provider_task_id"] = clean_ptid
                        pt_row.result_payload = pl_new
                        flag_modified(pt_row, "result_payload")
                        await pdb.commit()

            last_prog_sync_mono = 0.0
            last_prog_pct = 15
            last_prog_stage = ""
            task_started_at = str(payload.get("started_at") or started_at_iso)

            async def _on_task_progress(pct: int, msg: str) -> None:
                nonlocal last_prog_sync_mono, last_prog_pct, last_prog_stage
                clean_pct = max(0, min(99, int(pct)))
                clean_msg = str(msg or "").strip()[:240]
                now_mono = time.monotonic()
                stage_changed = bool(clean_msg) and clean_msg != last_prog_stage
                should_sync = (
                    last_prog_sync_mono == 0.0
                    or (now_mono - last_prog_sync_mono) >= 5.0
                    or abs(clean_pct - last_prog_pct) >= 5
                    or stage_changed
                )
                if not should_sync:
                    return
                last_prog_sync_mono = now_mono
                last_prog_pct = clean_pct
                if clean_msg:
                    last_prog_stage = clean_msg

                is_gl_now = bool(payload.get("stop_after_land"))
                eff_started_at = task_started_at
                try:
                    async with _fresh_db_scope(db) as pdb:
                        p_stmt = (
                            select(TaskItem)
                            .where(TaskItem.id == task_id, TaskItem.status == "running")
                            .execution_options(populate_existing=True)
                        )
                        if (
                            pdb.bind is not None
                            and getattr(pdb.bind.dialect, "name", "") == "postgresql"
                        ):
                            p_stmt = p_stmt.with_for_update()
                        t_row_p = await pdb.scalar(p_stmt)
                        if t_row_p is None:
                            return
                        pl_p = dict(t_row_p.result_payload or {})
                        is_gl_now = bool(pl_p.get("stop_after_land"))
                        if clean_msg:
                            pl_p["stage"] = clean_msg
                            pl_p["status_message"] = clean_msg
                        if not pl_p.get("started_at"):
                            pl_p["started_at"] = task_started_at
                        eff_started_at = str(pl_p.get("started_at") or task_started_at)
                        t_row_p.progress = clean_pct
                        t_row_p.result_payload = pl_p
                        flag_modified(t_row_p, "result_payload")
                        await pdb.commit()
                except Exception:
                    eff_started_at = task_started_at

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
                            "progress": clean_pct,
                            "stage": clean_msg,
                            "status_message": clean_msg,
                            "started_at": eff_started_at,
                            "agent_name": payload.get("agent_name", "Agent"),
                            **({"graceful_landing": True} if is_gl_now else {}),
                        },
                    ),
                )

            existing_provider_task_id = str(payload.get("provider_task_id") or "").strip() or None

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
                exec_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in exec_params.values()
                )
                if exec_var_kw or "run_id" in exec_params:
                    exec_kwargs["run_id"] = run_id
                if exec_var_kw or "task_id" in exec_params:
                    exec_kwargs["task_id"] = task_id
                if exec_var_kw or "cancel_check" in exec_params:
                    exec_kwargs["cancel_check"] = _task_cancel_check
                if exec_var_kw or "on_provider_task_created" in exec_params:
                    exec_kwargs["on_provider_task_created"] = _persist_provider_task_id
                if exec_var_kw or "on_progress" in exec_params:
                    exec_kwargs["on_progress"] = _on_task_progress
                if (exec_var_kw or "resume_provider_task_id" in exec_params) and (
                    existing_provider_task_id
                ):
                    exec_kwargs["resume_provider_task_id"] = existing_provider_task_id
            except (TypeError, ValueError):
                pass
            output = await execute_node_directly(**exec_kwargs)
            task = await db.scalar(
                select(TaskItem)
                .where(TaskItem.id == task_id)
                .execution_options(populate_existing=True)
            )
            if task is None:
                return {"status": "skipped", "task_id": task_id}
            task_pl_after = dict(task.result_payload or {})
            is_graceful_land = (
                bool(task_pl_after.get("stop_after_land"))
                and task.status != "cancelled"
                and not await is_task_cancelled(task_id)
            )
            # Re-check cancellation (both Redis flag and DB status) BEFORE committing task completion/cost!
            # Already-paid vendor calls marked `stop_after_land` by `manual_stop` gracefully land their
            # finished media on the canvas node without unlocking downstream tasks or waking the Agent.
            if (
                (await _ar.is_run_cancelled(run_id) and not is_graceful_land)
                or task.status == "cancelled"
                or await is_task_cancelled(task_id)
            ):
                task.status = "cancelled"
                task.progress = 0
                task.error_message = task.error_message or "任务已手动停止"
                await _safe_set_task_cancelled(task.id)
                post_cancel_nodes: list[CanvasNode] = []
                post_cancel_sse: list[tuple[str, CanvasEvent]] = []
                with db.no_autoflush:
                    node_post = await db.scalar(
                        select(CanvasNode)
                        .where(CanvasNode.id == node_id_str)
                        .execution_options(populate_existing=True)
                    )
                if node_post is not None:
                    if node_post.status in ("generating", "queued", "needs_review"):
                        node_post.status = _reset_cancelled_node_status(node_post)
                        post_cancel_sse.append(
                            (
                                task.canvas_id,
                                CanvasEvent(
                                    type="node.status",
                                    canvas_id=task.canvas_id,
                                    run_id=run_id,
                                    node_id=node_post.id,
                                    data={
                                        "status": node_post.status,
                                        "progress": 0,
                                        "message": task.error_message,
                                    },
                                ),
                            )
                        )
                    post_cancel_nodes.append(node_post)
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task.canvas_id,
                    failed_or_cancelled_ids={task.id},
                    reason_prefix=task.error_message or "任务已手动停止",
                    extra_updated_nodes=post_cancel_nodes or None,
                    deferred_sse_events=post_cancel_sse or None,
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
                await _try_wake_run_if_ready(run_id)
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
            fresh_node_done = await db.scalar(
                select(CanvasNode)
                .where(CanvasNode.id == node_id_str)
                .execution_options(populate_existing=True)
            )
            task.status = "completed"
            task.progress = 100
            task.result_payload = {
                **payload,
                **task_pl_after,
                "output": output,
                **({"graceful_landed": True} if is_graceful_land else {}),
            }
            flag_modified(task, "result_payload")
            succeeded = True
            completed_upd = _node_ts_tuple(fresh_node_done) if fresh_node_done is not None else None
            with db.no_autoflush:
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
                updated_dubbed_vid_id = (
                    str(output.get("updated_dubbed_video_node_id") or "").strip()
                    if isinstance(output, dict)
                    else ""
                )
                if isinstance(output, dict) and output.get("spawned_audio_derived_node_ids"):
                    for a_nid in list(output.get("spawned_audio_derived_node_ids") or []):
                        a_nid_str = str(a_nid or "").strip()
                        if not a_nid_str or (
                            updated_dubbed_vid_id and a_nid_str == updated_dubbed_vid_id
                        ):
                            continue
                        a_nd = await db.get(CanvasNode, a_nid_str)
                        a_ts = a_nd.updated_at.isoformat() if a_nd and a_nd.updated_at else ""
                        extra_sub_cs.append(
                            {
                                "kind": "create_node",
                                "node_id": a_nid_str,
                                "title": a_nd.title if a_nd else "派生音频/视频",
                                "after_updated_at": a_ts,
                                "after_version": int(a_nd.version or 1) if a_nd else 1,
                            }
                        )
                    for a_eid in list(output.get("spawned_audio_derived_edge_ids") or []):
                        extra_sub_cs.append({"kind": "create_edge", "edge_id": str(a_eid)})
                if updated_dubbed_vid_id:
                    dub_nd = await db.scalar(
                        select(CanvasNode)
                        .where(CanvasNode.id == updated_dubbed_vid_id)
                        .execution_options(populate_existing=True)
                    )
                    if dub_nd is not None:
                        dub_ts = dub_nd.updated_at.isoformat() if dub_nd.updated_at else ""
                        dub_ver = int(dub_nd.version or 1)
                        raw_dub_before_ver = (
                            output.get("updated_dubbed_video_before_version")
                            if isinstance(output, dict)
                            else None
                        )
                        if raw_dub_before_ver is None and isinstance(output, dict):
                            raw_dub_before_ver = output.get("_updated_dubbed_video_before_version")
                        try:
                            dub_before_ver = (
                                int(raw_dub_before_ver)
                                if raw_dub_before_ver is not None
                                else max(1, dub_ver - 1)
                            )
                        except (TypeError, ValueError):
                            dub_before_ver = max(1, dub_ver - 1)
                        dub_before_status = (
                            str(
                                (
                                    output.get("updated_dubbed_video_before_status")
                                    or output.get("_updated_dubbed_video_before_status")
                                    or "done"
                                )
                                if isinstance(output, dict)
                                else "done"
                            ).strip()
                            or "done"
                        )
                        dub_before_vlen = (
                            output.get("updated_dubbed_video_before_versions_len")
                            if isinstance(output, dict)
                            else None
                        )
                        extra_node_upds.append((dub_nd.id, dub_ts, dub_ver))
                        dub_cs_entry: dict[str, Any] = {
                            "kind": "generate",
                            "node_id": dub_nd.id,
                            "title": dub_nd.title or "配音视频",
                            "before_version": dub_before_ver,
                            "before_status": dub_before_status,
                            "after_updated_at": dub_ts,
                            "after_version": dub_ver,
                        }
                        if dub_before_vlen is not None:
                            try:
                                dub_cs_entry["before_versions_len"] = int(dub_before_vlen)
                            except (TypeError, ValueError):
                                pass
                        extra_sub_cs.append(dub_cs_entry)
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
            if task_c is not None and task_c.status == "running":
                timeout_err = "生成任务执行超时被系统取消"
                task_c.status = "failed"
                task_c.progress = 0
                task_c.error_message = timeout_err
                with db.no_autoflush:
                    node_timeout = await db.scalar(
                        select(CanvasNode)
                        .where(CanvasNode.id == node_id_str)
                        .execution_options(populate_existing=True)
                    )
                timeout_sse: list[tuple[str, CanvasEvent]] = []
                if node_timeout is not None and node_timeout.status in ("queued", "generating"):
                    node_timeout.status = "failed"
                    node_timeout.output = {
                        **dict(node_timeout.output or {}),
                        "error": timeout_err,
                    }
                    flag_modified(node_timeout, "output")
                    timeout_sse.append(
                        (
                            task_c.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=task_c.canvas_id,
                                run_id=run_id,
                                node_id=node_timeout.id,
                                data={"status": "failed", "progress": 0, "error": timeout_err},
                            ),
                        )
                    )
                timeout_sse.append(
                    (
                        task_c.canvas_id,
                        CanvasEvent(
                            type="task.item.updated",
                            canvas_id=task_c.canvas_id,
                            run_id=run_id,
                            node_id=task_c.target_node_id,
                            data={
                                "task_id": task_c.id,
                                "status": "failed",
                                "progress": 0,
                                "error": timeout_err,
                                "agent_name": payload.get("agent_name", "Agent"),
                            },
                        ),
                    )
                )
                await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task_c.canvas_id,
                    failed_or_cancelled_ids={task_c.id},
                    reason_prefix=f"前置任务「{task_c.title}」超时取消",
                    extra_updated_nodes=[node_timeout] if node_timeout is not None else None,
                    deferred_sse_events=timeout_sse,
                    guard_running_task_id=task_c.id,
                    allow_cancelled_parent_for_graceful_land=True,
                )
            if not (task_c is not None and bool((task_c.result_payload or {}).get("stop_after_land"))):
                await _try_wake_run_if_ready(run_id)
            raise
        except ExecutionCancelledError as exc:
            await db.rollback()
            task = await db.scalar(
                select(TaskItem)
                .where(TaskItem.id == task_id)
                .execution_options(populate_existing=True)
            )
            if task is None:
                await _safe_set_task_cancelled(task_id)
                await _try_wake_run_if_ready(run_id)
                return {"status": "cancelled", "task_id": task_id}
            task.status = "cancelled"
            task.progress = 0
            task.error_message = task.error_message or str(exc) or "任务已取消"
            cancel_nodes: list[CanvasNode] = []
            cancel_sse: list[tuple[str, CanvasEvent]] = []
            with db.no_autoflush:
                node_c = await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == node_id_str)
                    .execution_options(populate_existing=True)
                )
            if node_c is not None:
                if node_c.status in ("generating", "queued", "needs_review"):
                    node_c.status = _reset_cancelled_node_status(node_c)
                    cancel_sse.append(
                        (
                            task.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=task.canvas_id,
                                run_id=run_id,
                                node_id=node_c.id,
                                data={
                                    "status": node_c.status,
                                    "progress": 0,
                                    "message": task.error_message,
                                },
                            ),
                        )
                    )
                cancel_nodes.append(node_c)
            await _cascade_cancel_dependents_and_sync_cost(
                db,
                run_id=run_id,
                canvas_id=task.canvas_id,
                failed_or_cancelled_ids={task.id},
                reason_prefix=task.error_message,
                extra_updated_nodes=cancel_nodes or None,
                deferred_sse_events=cancel_sse or None,
                prune_cancelled_changeset=True,
            )
            await _safe_set_task_cancelled(task.id)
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
            await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}
        except Retry:
            raise
        except Exception as exc:
            await db.rollback()
            task = await db.scalar(
                select(TaskItem)
                .where(TaskItem.id == task_id)
                .execution_options(populate_existing=True)
            )
            if task is None or task.status in ("cancelled", "completed"):
                return {
                    "status": task.status if task is not None else "skipped",
                    "task_id": task_id,
                }
            is_graceful_land_exc = bool((task.result_payload or {}).get("stop_after_land"))
            if await is_task_cancelled(task_id) or (
                await _ar.is_run_cancelled(run_id) and not is_graceful_land_exc
            ):
                if task.status == "running":
                    task.status = "cancelled"
                    task.progress = 0
                    task.error_message = task.error_message or "任务已取消"
                    cancel_exc_nodes: list[CanvasNode] = []
                    cancel_exc_sse: list[tuple[str, CanvasEvent]] = []
                    with db.no_autoflush:
                        node_ce = await db.scalar(
                            select(CanvasNode)
                            .where(CanvasNode.id == node_id_str)
                            .execution_options(populate_existing=True)
                        )
                    if node_ce is not None:
                        if node_ce.status in ("generating", "queued", "needs_review"):
                            node_ce.status = _reset_cancelled_node_status(node_ce)
                            cancel_exc_sse.append(
                                (
                                    task.canvas_id,
                                    CanvasEvent(
                                        type="node.status",
                                        canvas_id=task.canvas_id,
                                        run_id=run_id,
                                        node_id=node_ce.id,
                                        data={
                                            "status": node_ce.status,
                                            "progress": 0,
                                            "message": task.error_message,
                                        },
                                    ),
                                )
                            )
                        cancel_exc_nodes.append(node_ce)
                    await _cascade_cancel_dependents_and_sync_cost(
                        db,
                        run_id=run_id,
                        canvas_id=task.canvas_id,
                        failed_or_cancelled_ids={task.id},
                        reason_prefix=task.error_message,
                        extra_updated_nodes=cancel_exc_nodes or None,
                        deferred_sse_events=cancel_exc_sse or None,
                        prune_cancelled_changeset=True,
                    )
                    await _safe_set_task_cancelled(task.id)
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
                    await _try_wake_run_if_ready(run_id)
                return {"status": "cancelled", "task_id": task_id}
            if task.status != "running":
                return {"status": task.status, "task_id": task_id}

            db_pl = dict(task.result_payload or {})
            saved_ptid = db_pl.get("provider_task_id") or payload.get("provider_task_id")
            payload = {**db_pl, **payload}
            if saved_ptid:
                payload["provider_task_id"] = saved_ptid
            if is_graceful_land_exc:
                payload["stop_after_land"] = True
            lock_retries = int(payload.get("lock_retries") or 0)
            if (
                isinstance(exc, NodeLockBusyError)
                or "currently locked by another running task" in str(exc)
            ) and lock_retries < 5:
                payload["lock_retries"] = lock_retries + 1
                lock_upd = await db.execute(
                    update(TaskItem)
                    .where(TaskItem.id == task_id, TaskItem.status == "running")
                    .values(status="ready", progress=0, result_payload=payload)
                )
                if (lock_upd.rowcount or 0) != 1:
                    await db.rollback()
                    return {"status": "skipped", "task_id": task_id}
                await db.commit()
                raise Retry(defer=4) from exc

            transient_retries = int(payload.get("transient_retries") or 0)
            is_vendor_task_terminal = bool(
                getattr(exc, "_vendor_task_terminal", False)
                or getattr(getattr(exc, "__cause__", None), "_vendor_task_terminal", False)
            )
            task_cancelled_retry = await is_task_cancelled(task_id)
            run_cancelled_retry = await _ar.is_run_cancelled(run_id)
            can_retry_after_cancel = (
                not run_cancelled_retry and not task_cancelled_retry
            ) or (
                is_graceful_land_exc
                and bool(saved_ptid)
                and not is_vendor_task_terminal
                and not task_cancelled_retry
            )
            if (
                not isinstance(exc, NodeLockLostError)
                and _is_transient_generation_error(exc)
                and transient_retries < MAX_TRANSIENT_GENERATION_RETRIES
                and can_retry_after_cancel
            ):
                defer_sec = 3 * (2**transient_retries)
                payload["transient_retries"] = transient_retries + 1
                if is_vendor_task_terminal:
                    payload.pop("provider_task_id", None)
                tr_upd = await db.execute(
                    update(TaskItem)
                    .where(TaskItem.id == task_id, TaskItem.status == "running")
                    .values(status="ready", progress=0, error_message=None, result_payload=payload)
                )
                if (tr_upd.rowcount or 0) != 1:
                    await db.rollback()
                    return {"status": "skipped", "task_id": task_id}
                node_retry = await db.get(CanvasNode, node_id_str)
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
                        node_id=node_id_str,
                        data={
                            "status": "queued",
                            "progress": 5,
                            "message": (
                                "已停止后续，网络波动重试续查已扣费任务…"
                                if is_graceful_land_exc
                                else (
                                    f"云端服务瞬态波动，将在 {defer_sec}s 后自动重试"
                                    f"（第 {transient_retries + 1}/{MAX_TRANSIENT_GENERATION_RETRIES} 次）..."
                                )
                            ),
                            **({"graceful_landing": True} if is_graceful_land_exc else {}),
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
                            **({"graceful_landing": True} if is_graceful_land_exc else {}),
                        },
                    ),
                )
                raise Retry(defer=defer_sec) from exc

            is_graceful_land = bool((task.result_payload or {}).get("stop_after_land"))
            task.status = "failed"
            task.error_message = str(exc)
            with db.no_autoflush:
                node_fresh = await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == node_id_str)
                    .execution_options(populate_existing=True)
                )
            if node_fresh is not None:
                if node_fresh.status != "failed" and not isinstance(
                    exc, (NodeLockBusyError, NodeLockLostError)
                ):
                    node_fresh.status = "failed"
                    node_fresh.output = {**dict(node_fresh.output or {}), "error": str(exc)}
                    flag_modified(node_fresh, "output")
                    deferred_sse_final.append(
                        (
                            task.canvas_id,
                            CanvasEvent(
                                type="node.status",
                                canvas_id=task.canvas_id,
                                run_id=run_id,
                                node_id=node_fresh.id,
                                data={"status": "failed", "error": str(exc)},
                            ),
                        )
                    )
                extra_updated_nodes_final.append(node_fresh)

        final_error_msg: str | None = None if succeeded else (task.error_message or "生成失败")
        mark_node_failed_on_retry = (not succeeded) and bool(deferred_sse_final)
        applied = await _cascade_cancel_dependents_and_sync_cost(
            db,
            run_id=run_id,
            canvas_id=task.canvas_id,
            failed_or_cancelled_ids=set() if succeeded else {task.id},
            reason_prefix=f"前置任务「{task.title}」失败",
            completed_node_update=completed_upd,
            extra_node_updates=extra_node_upds or None,
            extra_updated_nodes=extra_updated_nodes_final or None,
            deferred_sse_events=deferred_sse_final or None,
            extra_changeset_entries=extra_sub_cs or None,
            guard_running_task_id=task.id,
            allow_cancelled_parent_for_graceful_land=is_graceful_land,
        )
        if not applied and not is_graceful_land:
            task_re = await db.scalar(
                select(TaskItem)
                .where(TaskItem.id == task_id)
                .execution_options(populate_existing=True)
            )
            if (
                task_re is not None
                and task_re.status == "running"
                and bool((task_re.result_payload or {}).get("stop_after_land"))
                and not await is_task_cancelled(task_id)
            ):
                is_graceful_land = True
                task_re.status = "completed" if succeeded else "failed"
                task_re.progress = 100 if succeeded else 0
                task_re.error_message = None if succeeded else final_error_msg
                pl_re = {
                    **payload,
                    **dict(task_re.result_payload or {}),
                    "stop_after_land": True,
                }
                if succeeded:
                    pl_re["output"] = output
                    pl_re["graceful_landed"] = True
                task_re.result_payload = pl_re
                flag_modified(task_re, "result_payload")
                task = task_re
                re_extra_nodes: list[CanvasNode] = []
                if not succeeded:
                    with db.no_autoflush:
                        node_re_fail = await db.scalar(
                            select(CanvasNode)
                            .where(CanvasNode.id == node_id_str)
                            .execution_options(populate_existing=True)
                        )
                    if node_re_fail is not None:
                        if mark_node_failed_on_retry and node_re_fail.status != "failed":
                            node_re_fail.status = "failed"
                            node_re_fail.output = {
                                **dict(node_re_fail.output or {}),
                                "error": final_error_msg or "生成失败",
                            }
                            flag_modified(node_re_fail, "output")
                        re_extra_nodes.append(node_re_fail)
                applied = await _cascade_cancel_dependents_and_sync_cost(
                    db,
                    run_id=run_id,
                    canvas_id=task.canvas_id,
                    failed_or_cancelled_ids=set() if succeeded else {task.id},
                    reason_prefix=f"前置任务「{task.title}」失败",
                    completed_node_update=completed_upd,
                    extra_node_updates=extra_node_upds or None,
                    extra_updated_nodes=re_extra_nodes or None,
                    deferred_sse_events=deferred_sse_final or None,
                    extra_changeset_entries=extra_sub_cs or None,
                    guard_running_task_id=task.id,
                    allow_cancelled_parent_for_graceful_land=True,
                )
        if not applied:
            if not is_graceful_land:
                await _try_wake_run_if_ready(run_id)
            return {"status": "cancelled", "task_id": task_id}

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
                    **(
                        {"graceful_landed": True, "title": task.title}
                        if is_graceful_land and succeeded
                        else {}
                    ),
                },
            ),
        )

        # Atomic diamond-DAG fan-in: only the worker winning `pending -> ready` enqueues downstream!
        # Never enqueue downstream tasks or wake up a manually-stopped Run after graceful landing.
        to_enqueue: list[str] = []
        if succeeded and not is_graceful_land:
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

    if not is_graceful_land:
        await _try_wake_run_if_ready(run_id)
    return {
        "status": "completed" if succeeded else "failed",
        "task_id": task_id,
        **({"graceful_landed": True} if is_graceful_land and succeeded else {}),
    }
