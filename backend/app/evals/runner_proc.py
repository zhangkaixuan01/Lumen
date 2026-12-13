"""Isolated evaluation runner subprocess (`python -m app.evals.runner_proc`).

Architecture guarantees:
- Opens its own dedicated control-plane `AsyncEngine` from `EVAL_CONTROL_DATABASE_URL`
  (falling back to `get_settings().database_url` for direct CLI invocations) — NEVER touches
  `app.core.database._engine` or `app.core.redis._redis`.
- Installs Linux `PR_SET_PDEATHSIG` + cross-platform background parent-PID watchdog so orphaned
  subprocesses terminate immediately if the supervising ARQ worker crashes or exits.
- Maintains a 60s Redis lease (`lumen:lease:eval_run:{run_id}`, renewed every 15s) and DB
  `heartbeat_at` updates, plus 3s cooperative cancellation polling.
- Decrypts dedicated eval API keys directly from control-plane `eval_settings` (never argv).
- Enforces an `asyncio.Lock`-guarded budget circuit breaker (`max_cost_cny` & `max_total_tokens`)
  marking remaining trials `skipped_budget` and finishing the run as `budget_stopped`.
- Supports `--retry-judge-only` to re-grade only trials with `judge_status in ('error', 'unknown')`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import ctypes
import logging
import os
import signal
import sys
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.evals.graders import compute_run_summary_metrics, evaluate_with_llm_judge
from app.evals.settings_service import (
    build_eval_runtime_settings_async,
    parse_eval_model_spec,
    resolve_effective_eval_settings,
)
from app.evals.trial_driver import execute_single_eval_trial
from app.models.base import generate_id
from app.models.evals import EvalCase, EvalRun, EvalTrialResult
from app.providers.registry import ModelRegistry

logger = logging.getLogger(__name__)

EVAL_LEASE_TTL_SEC = 60
EVAL_HEARTBEAT_INTERVAL_SEC = 15.0
EVAL_CANCEL_POLL_INTERVAL_SEC = 3.0
EVAL_PARENT_POLL_INTERVAL_SEC = 2.0


def eval_run_lease_key(eval_run_id: str) -> str:
    return f"lumen:lease:eval_run:{eval_run_id}"


def eval_run_cancel_key(eval_run_id: str) -> str:
    return f"lumen:cancel:eval_run:{eval_run_id}"


def _install_linux_pdeathsig() -> None:
    """Ask the Linux kernel to send SIGTERM to this process when its parent dies."""
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        pr_set_pdeathsig = 1
        libc.prctl(pr_set_pdeathsig, signal.SIGTERM)
    except Exception as exc:
        logger.debug("Ignored PR_SET_PDEATHSIG setup failure: %s", exc)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            process_query_limited = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        if os.getppid() == 1:
            return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _create_control_engine(db_url: str) -> AsyncEngine:
    kwargs: dict[str, Any] = {"echo": False, "pool_pre_ping": True}
    if not db_url.startswith("sqlite"):
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 5
    engine = create_async_engine(db_url, **kwargs)
    if db_url.startswith("sqlite"):

        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

    return engine


def _to_decimal6(val: float) -> Decimal:
    return Decimal(f"{max(0.0, float(val or 0.0)):.6f}")


async def _load_cases_for_run(db: AsyncSession, run: EvalRun) -> list[EvalCase]:
    case_keys = [str(k).strip() for k in list(run.case_keys_json or []) if str(k or "").strip()]
    suites = [str(s).strip() for s in list(run.suites_json or []) if str(s or "").strip()]

    stmt = select(EvalCase).where(EvalCase.is_archived.is_(False))
    if case_keys:
        stmt = stmt.where(EvalCase.case_key.in_(case_keys))
    else:
        stmt = stmt.where(func.coalesce(EvalCase.ui_active_override, EvalCase.is_active).is_(True))
        if suites:
            stmt = stmt.where(EvalCase.suite.in_(suites))
    stmt = stmt.order_by(EvalCase.suite.asc(), EvalCase.case_key.asc())
    rows = list((await db.scalars(stmt.execution_options(populate_existing=True))).all())
    if case_keys:
        order_idx = {k: i for i, k in enumerate(case_keys)}
        rows.sort(key=lambda c: order_idx.get(c.case_key, 999999))
    return rows


async def _sync_run_aggregates(
    session_factory: async_sessionmaker[AsyncSession],
    eval_run_id: str,
    *,
    final_status: str | None = None,
    error_message: str | None = None,
    cases_meta: dict[str, dict[str, Any]] | None = None,
    compute_summary: bool = False,
) -> None:
    async with session_factory() as db:
        run = await db.scalar(
            select(EvalRun)
            .where(EvalRun.id == eval_run_id)
            .execution_options(populate_existing=True)
        )
        if run is None:
            return
        trials = list(
            (
                await db.scalars(
                    select(EvalTrialResult)
                    .where(EvalTrialResult.eval_run_id == eval_run_id)
                    .order_by(EvalTrialResult.case_key_snapshot.asc(), EvalTrialResult.trial_index.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        executed_trials = [t for t in trials if t.status != "skipped_budget"]
        completed_trials = len(executed_trials)
        passed_trials = sum(
            1 for t in executed_trials if t.status == "completed" and t.overall_passed is True
        )
        failed_trials = completed_trials - passed_trials
        judge_error_count = sum(
            1 for t in executed_trials if t.judge_status in ("error", "unknown")
        )
        cand_cost = sum(float(t.candidate_cost_cny or 0.0) for t in executed_trials)
        judge_cost = sum(float(t.judge_cost_cny or 0.0) for t in executed_trials)
        has_unpriced = any(bool(t.has_unpriced_cost) for t in executed_trials)

        now = datetime.now(UTC)
        run.completed_trials = completed_trials
        run.passed_trials = passed_trials
        run.failed_trials = failed_trials
        run.judge_error_count = judge_error_count
        run.candidate_cost_cny = _to_decimal6(cand_cost)
        run.judge_cost_cny = _to_decimal6(judge_cost)
        run.total_cost_cny = _to_decimal6(cand_cost + judge_cost)
        run.has_unpriced_cost = has_unpriced
        run.heartbeat_at = now

        if compute_summary:
            run.summary_metrics_json = compute_run_summary_metrics(
                trials,
                trials_per_case=run.trials_per_case,
                cases_meta=cases_meta,
            )
            flag_modified(run, "summary_metrics_json")

        if final_status is not None:
            run.status = final_status
            if final_status in ("completed", "budget_stopped", "failed", "cancelled"):
                run.completed_at = now
        if error_message is not None:
            run.error_message = error_message[:2000]
        await db.commit()


async def execute_eval_run(
    eval_run_id: str,
    *,
    control_db_url: str | None = None,
    control_redis_url: str | None = None,
    parent_pid: int | None = None,
    retry_judge_only: bool = False,
    override_candidate_model: Any = None,
    override_judge_model: Any = None,
) -> int:
    """Execute (or retry failed judges for) an `EvalRun` using a dedicated control-plane DB engine."""
    settings = get_settings()
    eff_db_url = (
        (control_db_url or "").strip()
        or os.environ.get("EVAL_CONTROL_DATABASE_URL", "").strip()
        or settings.database_url
    )
    eff_redis_url = (
        (control_redis_url or "").strip()
        or os.environ.get("EVAL_CONTROL_REDIS_URL", "").strip()
    )

    if parent_pid is not None and parent_pid > 0:
        _install_linux_pdeathsig()
        if not _is_pid_alive(parent_pid):
            logger.warning("Parent PID %d already exited before eval run %s started.", parent_pid, eval_run_id)
            return 1

    control_engine = _create_control_engine(eff_db_url)
    control_session_factory = async_sessionmaker(
        bind=control_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    control_redis: Redis | None = (
        Redis.from_url(eff_redis_url, decode_responses=True) if eff_redis_url else None
    )
    lease_key = eval_run_lease_key(eval_run_id)
    cancel_key = eval_run_cancel_key(eval_run_id)
    lease_owner = f"pid:{os.getpid()}:{generate_id('evl')}"

    stop_bg = asyncio.Event()
    cancel_event = asyncio.Event()
    parent_dead_event = asyncio.Event()
    bg_tasks: list[asyncio.Task[None]] = []
    worker_tasks: set[asyncio.Task[Any]] = set()

    async def _heartbeat_loop() -> None:
        while not stop_bg.is_set():
            try:
                if control_redis is not None:
                    await control_redis.set(lease_key, lease_owner, ex=EVAL_LEASE_TTL_SEC)
            except Exception as exc:
                logger.debug("Eval lease renew failed for %s: %s", eval_run_id, exc)
            try:
                async with control_session_factory() as db:
                    run_row = await db.get(EvalRun, eval_run_id)
                    if run_row is not None and run_row.status in ("running", "cancelling"):
                        run_row.heartbeat_at = datetime.now(UTC)
                        await db.commit()
            except Exception as exc:
                logger.debug("Eval DB heartbeat failed for %s: %s", eval_run_id, exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_bg.wait(), timeout=EVAL_HEARTBEAT_INTERVAL_SEC)

    async def _cancel_poll_loop() -> None:
        while not stop_bg.is_set():
            triggered = False
            if control_redis is not None:
                try:
                    if await control_redis.get(cancel_key) == "1":
                        triggered = True
                except Exception:
                    pass
            if not triggered:
                try:
                    async with control_session_factory() as db:
                        st_val = await db.scalar(
                            select(EvalRun.status).where(EvalRun.id == eval_run_id)
                        )
                        if st_val in ("cancelling", "cancelled"):
                            triggered = True
                except Exception:
                    pass
            if triggered:
                cancel_event.set()
                for wt in list(worker_tasks):
                    if not wt.done():
                        wt.cancel()
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_bg.wait(), timeout=EVAL_CANCEL_POLL_INTERVAL_SEC)

    async def _parent_watchdog_loop() -> None:
        assert parent_pid is not None
        while not stop_bg.is_set():
            if not _is_pid_alive(parent_pid):
                logger.warning("Parent PID %d exited; aborting eval run %s", parent_pid, eval_run_id)
                parent_dead_event.set()
                cancel_event.set()
                for wt in list(worker_tasks):
                    if not wt.done():
                        wt.cancel()
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_bg.wait(), timeout=EVAL_PARENT_POLL_INTERVAL_SEC)

    try:
        # Acquire initial Redis lease & load run + eval settings
        if control_redis is not None:
            with contextlib.suppress(Exception):
                await control_redis.set(lease_key, lease_owner, ex=EVAL_LEASE_TTL_SEC)

        async with control_session_factory() as db:
            run = await db.scalar(
                select(EvalRun)
                .where(EvalRun.id == eval_run_id)
                .execution_options(populate_existing=True)
            )
            if run is None:
                logger.error("EvalRun %s not found in control database.", eval_run_id)
                return 1
            if run.status in ("cancelled", "cancelling"):
                run.status = "cancelled"
                run.completed_at = datetime.now(UTC)
                await db.commit()
                return 0

            resolved_settings = await resolve_effective_eval_settings(db, settings=settings)

            candidate_model_spec = (run.candidate_model_spec or resolved_settings.default_candidate_model).strip()
            judge_model_spec = (run.judge_model_spec or resolved_settings.default_judge_model).strip()
            enable_judge = bool(run.enable_judge)

            required_providers: set[str] = set()
            cand_prov, _ = parse_eval_model_spec(candidate_model_spec)
            if cand_prov:
                required_providers.add(cand_prov)
            if enable_judge or retry_judge_only:
                judge_prov, _ = parse_eval_model_spec(judge_model_spec)
                if judge_prov:
                    required_providers.add(judge_prov)
            exec_mode = (run.execution_mode or "mock_media").strip().lower()
            if exec_mode != "mock_media":
                raise RuntimeError(
                    f"Unsupported eval execution_mode={exec_mode!r}: "
                    "only 'mock_media' is currently wired into trial_driver ('live_media' is not yet supported)."
                )

            runtime_settings = await build_eval_runtime_settings_async(
                resolved_settings,
                base_settings=settings,
                required_providers=required_providers,
            )
            concurrency = max(1, min(16, int(run.concurrency or resolved_settings.default_concurrency or 4)))
            max_cost_cny = float(run.max_cost_cny or resolved_settings.max_cost_cny_per_run or 20.0)
            max_total_tokens = int(run.max_total_tokens or resolved_settings.max_total_tokens_per_run or 2_000_000)
            trials_per_case = max(1, int(run.trials_per_case or 1))
            trial_timeout_sec = int(resolved_settings.trial_timeout_sec or 180)
            judge_timeout_sec = int(resolved_settings.judge_timeout_sec or 60)

            now = datetime.now(UTC)
            run.status = "running"
            run.error_message = None
            run.heartbeat_at = now
            if run.started_at is None:
                run.started_at = now
            if retry_judge_only:
                run.completed_at = None

            if not retry_judge_only:
                cases = await _load_cases_for_run(db, run)
                run.total_trials = len(cases) * trials_per_case
                await db.commit()
            else:
                cases = list(
                    (
                        await db.scalars(select(EvalCase).execution_options(populate_existing=True))
                    ).all()
                )
                await db.commit()

        cases_by_key = {c.case_key: c for c in cases}
        cases_meta = {
            c.case_key: {
                "suite": c.suite,
                "severity": c.severity,
                "tags": list(c.tags_json or []),
            }
            for c in cases
        }

        # Start background heartbeat, cancel poller, and parent watchdog
        bg_tasks.append(asyncio.create_task(_heartbeat_loop()))
        bg_tasks.append(asyncio.create_task(_cancel_poll_loop()))
        if parent_pid is not None and parent_pid > 0:
            bg_tasks.append(asyncio.create_task(_parent_watchdog_loop()))

        sem = asyncio.Semaphore(concurrency)
        budget_lock = asyncio.Lock()
        budget_state: dict[str, Any] = {
            "cost_cny": 0.0,
            "tokens": 0,
            "exceeded": False,
            "reason": "",
        }

        if retry_judge_only:
            async with control_session_factory() as db:
                existing_trials = list(
                    (
                        await db.scalars(
                            select(EvalTrialResult)
                            .where(EvalTrialResult.eval_run_id == eval_run_id)
                            .order_by(
                                EvalTrialResult.case_key_snapshot.asc(),
                                EvalTrialResult.trial_index.asc(),
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
            # Initialize running budget counters from existing run spend & pre-evaluate cap
            budget_state["cost_cny"] = sum(
                float(t.candidate_cost_cny or 0.0) + float(t.judge_cost_cny or 0.0)
                for t in existing_trials
            )
            budget_state["tokens"] = sum(
                int(t.input_tokens or 0)
                + int(t.output_tokens or 0)
                + int(t.judge_input_tokens or 0)
                + int(t.judge_output_tokens or 0)
                for t in existing_trials
            )
            if budget_state["cost_cny"] >= max_cost_cny:
                budget_state["exceeded"] = True
                budget_state["reason"] = (
                    f"Budget cap reached: ¥{budget_state['cost_cny']:.4f} >= ¥{max_cost_cny:.4f}"
                )
            elif budget_state["tokens"] >= max_total_tokens:
                budget_state["exceeded"] = True
                budget_state["reason"] = (
                    f"Token cap reached: {budget_state['tokens']} >= {max_total_tokens}"
                )
            retry_targets = [
                t
                for t in existing_trials
                if t.status == "completed" and t.judge_status in ("error", "unknown")
            ]

            judge_registry = (
                ModelRegistry(runtime_settings, allow_unrestricted_agent_models=True)
                if override_judge_model is None
                else None
            )
            try:

                async def _retry_one_judge(trial_id: str, case_key: str) -> None:
                    async with sem:
                        if cancel_event.is_set():
                            return
                        async with budget_lock:
                            if budget_state["exceeded"]:
                                return
                        try:
                            # Phase 1: short read session — copy inputs to plain dicts & release DB conn
                            async with control_session_factory() as db:
                                t_row = await db.get(EvalTrialResult, trial_id)
                                if t_row is None:
                                    return
                                case_obj = cases_by_key.get(case_key)
                                if case_obj is None and t_row.case_id:
                                    case_obj = await db.get(EvalCase, t_row.case_id)
                                if case_obj is None or not (case_obj.judge_rubric_json or {}):
                                    return
                                traj = dict(t_row.trajectory_json or {})
                                trial_bundle = {
                                    "turns": copy.deepcopy(list(traj.get("turns") or [])),
                                    "turn_intent": copy.deepcopy(dict(t_row.turn_intent_json or {})),
                                    "final_run_status": t_row.final_run_status or "completed",
                                    "raw_reply": t_row.raw_reply or "",
                                    "final_reply": t_row.final_reply or "",
                                    "outcome_canvas": copy.deepcopy(
                                        dict(t_row.outcome_canvas_json or {})
                                    ),
                                }
                                case_meta = {
                                    "case_key": case_obj.case_key,
                                    "suite": case_obj.suite,
                                    "title": case_obj.title,
                                    "description": case_obj.description,
                                    "turns": copy.deepcopy(list(case_obj.turns_json or [])),
                                }
                                judge_rubric = copy.deepcopy(
                                    dict(case_obj.judge_rubric_json or {})
                                )

                            # Phase 2: execute LLM Judge HTTP call with ZERO DB connection held
                            j_res = await evaluate_with_llm_judge(
                                case_meta=case_meta,
                                judge_rubric=judge_rubric,
                                trial_bundle=trial_bundle,
                                judge_model_spec=judge_model_spec,
                                models=judge_registry,
                                override_model=override_judge_model,
                                timeout_sec=judge_timeout_sec,
                                candidate_model_spec=candidate_model_spec,
                            )

                            add_in = int(j_res.get("judge_input_tokens") or 0)
                            add_out = int(j_res.get("judge_output_tokens") or 0)
                            add_cost = float(j_res.get("judge_cost_cny") or 0.0)

                            # Phase 3: short write session — reload trial row, persist judge result & commit
                            async with control_session_factory() as db:
                                t_row = await db.get(EvalTrialResult, trial_id)
                                if t_row is None:
                                    return
                                t_row.judge_status = str(j_res["judge_status"])
                                t_row.judge_score = j_res["judge_score"]
                                t_row.judge_passed = j_res["judge_passed"]
                                t_row.judge_detail_json = dict(j_res.get("judge_detail") or {})
                                flag_modified(t_row, "judge_detail_json")

                                t_row.judge_input_tokens = int(t_row.judge_input_tokens or 0) + add_in
                                t_row.judge_output_tokens = (
                                    int(t_row.judge_output_tokens or 0) + add_out
                                )
                                t_row.judge_cost_cny = _to_decimal6(
                                    float(t_row.judge_cost_cny or 0.0) + add_cost
                                )
                                if j_res.get("has_unpriced_cost"):
                                    t_row.has_unpriced_cost = True

                                if not t_row.code_passed:
                                    t_row.overall_passed = False
                                elif t_row.judge_status == "skipped":
                                    t_row.overall_passed = True
                                elif t_row.judge_status in ("error", "unknown"):
                                    t_row.overall_passed = None
                                else:
                                    t_row.overall_passed = bool(t_row.judge_passed)

                                await db.commit()

                            async with budget_lock:
                                budget_state["cost_cny"] += add_cost
                                budget_state["tokens"] += add_in + add_out
                                if budget_state["cost_cny"] >= max_cost_cny:
                                    budget_state["exceeded"] = True
                                    budget_state["reason"] = (
                                        f"Budget cap reached: ¥{budget_state['cost_cny']:.4f} >= ¥{max_cost_cny:.4f}"
                                    )
                                elif budget_state["tokens"] >= max_total_tokens:
                                    budget_state["exceeded"] = True
                                    budget_state["reason"] = (
                                        f"Token cap reached: {budget_state['tokens']} >= {max_total_tokens}"
                                    )
                            await _sync_run_aggregates(control_session_factory, eval_run_id)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.exception(
                                "Unhandled error in _retry_one_judge for run=%s trial=%s case=%s",
                                eval_run_id,
                                trial_id,
                                case_key,
                            )
                            with contextlib.suppress(Exception):
                                async with control_session_factory() as err_db:
                                    err_row = await err_db.get(EvalTrialResult, trial_id)
                                    if err_row is not None:
                                        err_row.judge_status = "error"
                                        err_row.judge_score = None
                                        err_row.judge_passed = None
                                        err_row.judge_detail_json = {
                                            **dict(err_row.judge_detail_json or {}),
                                            "error": f"{type(exc).__name__}: {exc}"[:1500],
                                        }
                                        flag_modified(err_row, "judge_detail_json")
                                        err_row.overall_passed = (
                                            False if not err_row.code_passed else None
                                        )
                                        await err_db.commit()
                            with contextlib.suppress(Exception):
                                await _sync_run_aggregates(control_session_factory, eval_run_id)

                for t_target in retry_targets:
                    task = asyncio.create_task(
                        _retry_one_judge(t_target.id, t_target.case_key_snapshot)
                    )
                    worker_tasks.add(task)
                    task.add_done_callback(worker_tasks.discard)

                if worker_tasks:
                    retry_results = await asyncio.gather(*list(worker_tasks), return_exceptions=True)
                    for r_exc in retry_results:
                        if isinstance(r_exc, BaseException) and not isinstance(
                            r_exc, asyncio.CancelledError
                        ):
                            logger.error(
                                "Unhandled exception in judge retry task for run=%s: %r",
                                eval_run_id,
                                r_exc,
                                exc_info=(type(r_exc), r_exc, r_exc.__traceback__),
                            )
            finally:
                if judge_registry is not None:
                    with contextlib.suppress(Exception):
                        await judge_registry.aclose()
        else:
            work_items: list[tuple[EvalCase, int]] = [
                (case_obj, trial_idx)
                for case_obj in cases
                for trial_idx in range(1, trials_per_case + 1)
            ]

            async def _run_one_trial(case_obj: EvalCase, trial_idx: int) -> None:
                async with sem:
                    if cancel_event.is_set():
                        return

                    persisted_trial = False
                    try:
                        async with budget_lock:
                            already_exceeded = bool(budget_state["exceeded"])
                            breach_reason = str(budget_state["reason"] or "Budget cap reached")

                        if already_exceeded:
                            async with control_session_factory() as db:
                                db.add(
                                    EvalTrialResult(
                                        eval_run_id=eval_run_id,
                                        case_id=case_obj.id,
                                        case_key_snapshot=case_obj.case_key,
                                        suite_snapshot=case_obj.suite,
                                        trial_index=trial_idx,
                                        status="skipped_budget",
                                        code_passed=False,
                                        code_assertions_json=[],
                                        judge_status="skipped",
                                        judge_detail_json={},
                                        overall_passed=None,
                                        error_message=breach_reason,
                                    )
                                )
                                await db.commit()
                                persisted_trial = True
                            await _sync_run_aggregates(control_session_factory, eval_run_id)
                            return

                        res = await execute_single_eval_trial(
                            case=case_obj,
                            trial_index=trial_idx,
                            candidate_model_spec=candidate_model_spec,
                            judge_model_spec=judge_model_spec,
                            enable_judge=enable_judge,
                            runtime_settings=runtime_settings,
                            trial_timeout_sec=trial_timeout_sec,
                            judge_timeout_sec=judge_timeout_sec,
                            override_candidate_model=override_candidate_model,
                            override_judge_model=override_judge_model,
                        )

                        async with control_session_factory() as db:
                            db.add(
                                EvalTrialResult(
                                    eval_run_id=eval_run_id,
                                    case_id=res["case_id"],
                                    case_key_snapshot=res["case_key_snapshot"],
                                    suite_snapshot=res["suite_snapshot"],
                                    trial_index=res["trial_index"],
                                    status=res["status"],
                                    turn_intent_json=res["turn_intent_json"],
                                    final_run_status=res["final_run_status"],
                                    code_passed=res["code_passed"],
                                    code_assertions_json=res["code_assertions_json"],
                                    judge_status=res["judge_status"],
                                    judge_score=res["judge_score"],
                                    judge_passed=res["judge_passed"],
                                    judge_detail_json=res["judge_detail_json"],
                                    overall_passed=res["overall_passed"],
                                    trajectory_json=res["trajectory_json"],
                                    raw_reply=res["raw_reply"],
                                    final_reply=res["final_reply"],
                                    outcome_canvas_json=res["outcome_canvas_json"],
                                    steps_count=res["steps_count"],
                                    tool_call_count=res["tool_call_count"],
                                    tool_error_count=res["tool_error_count"],
                                    latency_ms=res["latency_ms"],
                                    ttft_ms=res["ttft_ms"],
                                    input_tokens=res["input_tokens"],
                                    cache_read_tokens=res["cache_read_tokens"],
                                    output_tokens=res["output_tokens"],
                                    reasoning_tokens=res["reasoning_tokens"],
                                    candidate_cost_cny=_to_decimal6(res["candidate_cost_cny"]),
                                    judge_input_tokens=res["judge_input_tokens"],
                                    judge_output_tokens=res["judge_output_tokens"],
                                    judge_cost_cny=_to_decimal6(res["judge_cost_cny"]),
                                    has_unpriced_cost=res["has_unpriced_cost"],
                                    error_message=res["error_message"],
                                )
                            )
                            await db.commit()
                            persisted_trial = True

                        trial_cost = float(res["candidate_cost_cny"] or 0.0) + float(
                            res["judge_cost_cny"] or 0.0
                        )
                        trial_tokens = (
                            int(res["input_tokens"] or 0)
                            + int(res["output_tokens"] or 0)
                            + int(res["judge_input_tokens"] or 0)
                            + int(res["judge_output_tokens"] or 0)
                        )
                        async with budget_lock:
                            budget_state["cost_cny"] += trial_cost
                            budget_state["tokens"] += trial_tokens
                            if budget_state["cost_cny"] >= max_cost_cny:
                                budget_state["exceeded"] = True
                                budget_state["reason"] = (
                                    f"单次运行费用达到上限：¥{budget_state['cost_cny']:.4f} >= ¥{max_cost_cny:.4f}"
                                )
                            elif budget_state["tokens"] >= max_total_tokens:
                                budget_state["exceeded"] = True
                                budget_state["reason"] = (
                                    f"单次运行 Token 达到上限：{budget_state['tokens']} >= {max_total_tokens}"
                                )

                        await _sync_run_aggregates(control_session_factory, eval_run_id)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.exception(
                            "Unhandled error in _run_one_trial for run=%s case=%s trial=%d",
                            eval_run_id,
                            case_obj.case_key,
                            trial_idx,
                        )
                        if not persisted_trial:
                            err_text = f"{type(exc).__name__}: {exc}"[:2000]
                            with contextlib.suppress(Exception):
                                async with control_session_factory() as err_db:
                                    err_db.add(
                                        EvalTrialResult(
                                            eval_run_id=eval_run_id,
                                            case_id=case_obj.id,
                                            case_key_snapshot=case_obj.case_key,
                                            suite_snapshot=case_obj.suite,
                                            trial_index=trial_idx,
                                            status="failed",
                                            code_passed=False,
                                            code_assertions_json=[
                                                {
                                                    "name": "trial_runner",
                                                    "passed": False,
                                                    "detail": err_text,
                                                }
                                            ],
                                            judge_status="skipped",
                                            judge_detail_json={},
                                            overall_passed=False,
                                            error_message=err_text,
                                        )
                                    )
                                    await err_db.commit()
                        with contextlib.suppress(Exception):
                            await _sync_run_aggregates(control_session_factory, eval_run_id)

            for c_obj, t_idx in work_items:
                task = asyncio.create_task(_run_one_trial(c_obj, t_idx))
                worker_tasks.add(task)
                task.add_done_callback(worker_tasks.discard)

            if worker_tasks:
                trial_results = await asyncio.gather(*list(worker_tasks), return_exceptions=True)
                for t_exc in trial_results:
                    if isinstance(t_exc, BaseException) and not isinstance(
                        t_exc, asyncio.CancelledError
                    ):
                        logger.error(
                            "Unhandled exception in eval trial task for run=%s: %r",
                            eval_run_id,
                            t_exc,
                            exc_info=(type(t_exc), t_exc, t_exc.__traceback__),
                        )

        all_trials_final: list[EvalTrialResult] = []
        trials_loaded = False
        expected_total_trials = int(run.total_trials or 0)
        has_skipped_budget = False
        with contextlib.suppress(Exception):
            async with control_session_factory() as chk_db:
                fresh_run = await chk_db.scalar(
                    select(EvalRun)
                    .where(EvalRun.id == eval_run_id)
                    .execution_options(populate_existing=True)
                )
                if fresh_run is not None:
                    expected_total_trials = int(fresh_run.total_trials or 0)
                all_trials_final = list(
                    (
                        await chk_db.scalars(
                            select(EvalTrialResult)
                            .where(EvalTrialResult.eval_run_id == eval_run_id)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                trials_loaded = True
                has_skipped_budget = any(t.status == "skipped_budget" for t in all_trials_final)

        if cancel_event.is_set():
            fin_status = "cancelled"
            fin_err = (
                "Eval runner aborted because supervising worker exited"
                if parent_dead_event.is_set()
                else "Cancelled by operator"
            )
        elif has_skipped_budget or budget_state["exceeded"]:
            fin_status = "budget_stopped"
            fin_err = str(budget_state["reason"] or "Budget cap reached")
        elif retry_judge_only and trials_loaded and len(all_trials_final) < expected_total_trials:
            fin_status = "failed"
            fin_err = (
                f"Incomplete eval run ({len(all_trials_final)}/{expected_total_trials} trials recorded); "
                "judge retry finished without promoting run to completed"
            )
        else:
            fin_status = "completed"
            fin_err = None

        await _sync_run_aggregates(
            control_session_factory,
            eval_run_id,
            final_status=fin_status,
            error_message=fin_err,
            cases_meta=cases_meta,
            compute_summary=True,
        )
        return 0
    except BaseException as exc:
        logger.exception("Unhandled error in eval runner_proc for run_id=%s", eval_run_id)
        with contextlib.suppress(Exception):
            await _sync_run_aggregates(
                control_session_factory,
                eval_run_id,
                final_status="failed",
                error_message=f"{type(exc).__name__}: {exc}",
                compute_summary=True,
            )
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 1
    finally:
        stop_bg.set()
        for bt in bg_tasks:
            bt.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        if control_redis is not None:
            with contextlib.suppress(Exception):
                cur_owner = await control_redis.get(lease_key)
                if cur_owner == lease_owner:
                    await control_redis.delete(lease_key)
            with contextlib.suppress(Exception):
                await control_redis.aclose()
        await control_engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lumen isolated Agent Eval runner subprocess")
    parser.add_argument("--run-id", required=True, help="EvalRun ID (evr_...)")
    parser.add_argument("--parent-pid", type=int, default=None, help="Supervising parent process PID")
    parser.add_argument(
        "--retry-judge-only",
        action="store_true",
        help="Re-run L2 LLM Judge only on trials with judge_status in ('error', 'unknown')",
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        execute_eval_run(
            args.run_id,
            parent_pid=args.parent_pid,
            retry_judge_only=bool(args.retry_judge_only),
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
