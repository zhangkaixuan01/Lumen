"""Super-Admin Agent Evals & Spec Governance control-plane REST API (`/api/v1/admin/evals/*`)."""

from __future__ import annotations

import contextlib
import copy
import inspect
import math
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_arq_pool, get_redis
from app.core.security import require_admin
from app.evals.audit_converter import preview_eval_case_from_audit
from app.evals.case_snapshot import comparison_cases, freeze_cases, frozen_cases, review_matches_run
from app.evals.dataset_loader import (
    EvalCaseYamlModel,
    export_cases_to_yaml,
    sync_git_eval_cases,
)
from app.evals.graders import compare_eval_runs, compute_run_summary_metrics
from app.evals.metering import calculate_eval_cost_cny
from app.evals.runner_proc import eval_run_cancel_key
from app.evals.settings_service import (
    _EVAL_LLM_PROVIDERS,
    EVAL_ENDPOINT_KEYS,
    EVAL_SCALAR_KEYS,
    EVAL_SECRET_KEYS,
    ResolvedEvalSettings,
    build_public_eval_settings_view,
    normalize_eval_llm_model_spec,
    parse_eval_model_spec,
    resolve_effective_eval_settings,
    test_eval_settings_connectivity,
    update_eval_settings,
)
from app.evals.spec_registry import (
    build_current_agent_spec_snapshot,
    compute_spec_diff,
    ensure_current_agent_spec_version,
    set_baseline_spec_version,
)
from app.models.audit import UsageAuditLog
from app.models.evals import (
    AgentSpecVersion,
    EvalCase,
    EvalHumanReview,
    EvalRun,
    EvalTrialResult,
)
from app.models.user import User
from app.providers.registry import _is_non_llm_media_model_id

router = APIRouter(
    prefix="/admin/evals",
    tags=["admin-evals"],
    dependencies=[Depends(require_admin)],
)

_ACTIVE_RUN_STATUSES: tuple[str, ...] = ("queued", "running", "cancelling")
_TERMINAL_RUN_STATUSES: tuple[str, ...] = ("completed", "budget_stopped", "failed", "cancelled")
_COMPLETED_RUN_STATUSES: tuple[str, ...] = ("completed", "budget_stopped")
_CANCEL_KEY_TTL_SEC = 3600


# ---------------------------------------------------------------------------
# Serialization & Helper Utilities
# ---------------------------------------------------------------------------


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _to_float(val: Any, digits: int = 6) -> float:
    if val is None:
        return 0.0
    try:
        return round(float(val), digits)
    except (TypeError, ValueError):
        return 0.0


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _compute_overall_settings_source(
    resolved: ResolvedEvalSettings,
) -> Literal["admin_db", "env", "unconfigured"]:
    cred_sources = list(resolved.secret_sources.values()) + list(resolved.endpoint_sources.values())
    if any(src == "admin_db" for src in cred_sources):
        return "admin_db"
    if any(src == "env" for src in cred_sources):
        return "env"
    return "unconfigured"


def _build_settings_response(resolved: ResolvedEvalSettings) -> dict[str, Any]:
    view = build_public_eval_settings_view(resolved)
    view["overall_source"] = _compute_overall_settings_source(resolved)
    return view


def _flatten_settings_payload(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Accept flat settings keys or nested `{fields, secrets, endpoints, defaults}` payloads."""
    if not isinstance(raw, dict):
        return {}
    flat: dict[str, Any] = {}
    for k, v in raw.items():
        if k in ("fields", "secrets", "endpoints", "defaults") and isinstance(v, dict):
            for nk, nv in v.items():
                if isinstance(nv, dict) and "value" in nv:
                    flat[nk] = nv["value"]
                else:
                    flat[nk] = nv
        else:
            flat[k] = v
    allowed = (
        set(EVAL_SECRET_KEYS)
        | set(EVAL_ENDPOINT_KEYS)
        | set(EVAL_SCALAR_KEYS)
        | {
            "candidate_model",
            "candidate_model_spec",
            "judge_model",
            "judge_model_spec",
        }
    )
    return {k: v for k, v in flat.items() if k in allowed}


def _canonicalize_eval_llm_spec(raw: str | None, *, field_name: str) -> str:
    """Validate and canonicalize an eval LLM spec to `<provider>:<model_id>`."""
    try:
        return normalize_eval_llm_model_spec(raw or "", field_name=field_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


def _model_has_credentials(model_spec: str | None, resolved: ResolvedEvalSettings) -> bool:
    provider, model_id = parse_eval_model_spec(model_spec)
    if not provider or not model_id or provider not in _EVAL_LLM_PROVIDERS or _is_non_llm_media_model_id(model_id):
        return False
    if provider == "deepseek":
        return bool(resolved.secrets.get("eval_deepseek_api_key"))
    if provider == "volcengine":
        return bool(resolved.secrets.get("eval_volcengine_ark_api_key"))
    if provider == "dashscope":
        return bool(resolved.secrets.get("eval_dashscope_api_key"))
    if provider == "minimax":
        return bool(resolved.secrets.get("eval_minimax_api_key"))
    if provider == "openai":
        return bool(resolved.secrets.get("eval_openai_api_key"))
    return False


def _serialize_spec_version_brief(ver: AgentSpecVersion) -> dict[str, Any]:
    return {
        "id": ver.id,
        "seq": int(ver.seq),
        "version_tag": ver.version_tag,
        "git_commit": ver.git_commit,
        "spec_hash": ver.spec_hash,
        "parent_version_id": ver.parent_version_id,
        "is_baseline": bool(ver.is_baseline),
        "created_at": _iso_utc(ver.created_at),
    }


def _serialize_spec_version(
    ver: AgentSpecVersion,
    *,
    live_spec_hash: str,
    latest_eval_run: EvalRun | None = None,
    prod_kpis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    eval_brief: dict[str, Any] | None = None
    if latest_eval_run is not None:
        eval_brief = {
            "id": latest_eval_run.id,
            "name": latest_eval_run.name,
            "status": latest_eval_run.status,
            "candidate_model_spec": latest_eval_run.candidate_model_spec,
            "judge_model_spec": latest_eval_run.judge_model_spec,
            "trials_per_case": int(latest_eval_run.trials_per_case or 1),
            "total_trials": int(latest_eval_run.total_trials or 0),
            "completed_trials": int(latest_eval_run.completed_trials or 0),
            "passed_trials": int(latest_eval_run.passed_trials or 0),
            "failed_trials": int(latest_eval_run.failed_trials or 0),
            "total_cost_cny": _to_float(latest_eval_run.total_cost_cny, 6),
            "summary_metrics": dict(latest_eval_run.summary_metrics_json or {}),
            "completed_at": _iso_utc(latest_eval_run.completed_at),
            "created_at": _iso_utc(latest_eval_run.created_at),
        }

    kpis = prod_kpis or {
        "total_calls": 0,
        "failed_calls": 0,
        "error_rate": 0.0,
        "avg_cost_cny": 0.0,
        "total_cost_cny": 0.0,
        "cache_hit_rate": 0.0,
        "avg_latency_ms": None,
    }
    return {
        "id": ver.id,
        "seq": int(ver.seq),
        "version_tag": ver.version_tag,
        "git_commit": ver.git_commit,
        "spec_hash": ver.spec_hash,
        "parent_version_id": ver.parent_version_id,
        "prompt_hash": ver.prompt_hash,
        "skills_hashes": dict(ver.skills_hashes_json or {}),
        "tools_hashes": dict(ver.tools_hashes_json or {}),
        "routing_hash": ver.routing_hash,
        "diff_summary": dict(ver.diff_summary_json or {}),
        "changelog_md": ver.changelog_md or "",
        "changelog_source": ver.changelog_source or "auto",
        "changelog_updated_by": ver.changelog_updated_by,
        "changelog_updated_at": _iso_utc(ver.changelog_updated_at),
        "is_baseline": bool(ver.is_baseline),
        "is_live": bool(ver.spec_hash == live_spec_hash),
        "latest_eval_run": eval_brief,
        "prod_kpis": kpis,
        "created_at": _iso_utc(ver.created_at),
        "updated_at": _iso_utc(ver.updated_at),
    }


def _effective_case_active(row: EvalCase) -> bool:
    if row.ui_active_override is not None:
        return bool(row.ui_active_override)
    return bool(row.is_active)


def _serialize_eval_case(
    row: EvalCase,
    *,
    latest_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": row.id,
        "case_key": row.case_key,
        "suite": row.suite,
        "title": row.title,
        "description": row.description or "",
        "tags": list(row.tags_json or []),
        "severity": row.severity or "normal",
        "execution_mode": row.execution_mode or "mock_media",
        "default_trials": int(row.default_trials or 1),
        "run_config": dict(row.run_config_json or {}),
        "initial_canvas": dict(row.initial_canvas_json or {}),
        "turns": list(row.turns_json or []),
        "lifecycle_hooks": dict(row.lifecycle_hooks_json or {}),
        "code_checks": dict(row.code_checks_json or {}),
        "judge_rubric": dict(row.judge_rubric_json or {}),
        "source": row.source or "manual",
        "source_audit_id": row.source_audit_id,
        "source_run_id": row.source_run_id,
        "yaml_path": row.yaml_path,
        "yaml_content_hash": row.yaml_content_hash,
        "is_active": _effective_case_active(row),
        "ui_active_override": row.ui_active_override,
        "is_archived": bool(row.is_archived),
        "created_by": row.created_by,
        "created_at": _iso_utc(row.created_at),
        "updated_at": _iso_utc(row.updated_at),
        "latest_result": latest_result,
    }


def _normalize_case_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept canonical YAML keys or *_json DB column aliases (and optional `{draft: ...}` wrapper)."""
    data = dict(raw.get("draft")) if isinstance(raw.get("draft"), dict) else dict(raw)
    alias_map = {
        "tags_json": "tags",
        "run_config_json": "run_config",
        "initial_canvas_json": "initial_canvas",
        "turns_json": "turns",
        "lifecycle_hooks_json": "lifecycle_hooks",
        "code_checks_json": "code_checks",
        "judge_rubric_json": "judge_rubric",
    }
    out: dict[str, Any] = {}
    for k, v in data.items():
        target_key = alias_map.get(k, k)
        out[target_key] = v
    return out


def _validate_case_model(payload: dict[str, Any]) -> EvalCaseYamlModel:
    try:
        return EvalCaseYamlModel.model_validate(payload)
    except ValidationError as exc:
        msgs = [f"{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg', 'invalid')}" for err in exc.errors()]
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="评测用例格式校验失败：" + "；".join(msgs[:5]),
        ) from exc


def _model_to_case_columns(model: EvalCaseYamlModel) -> dict[str, Any]:
    return {
        "case_key": model.case_key,
        "suite": model.suite,
        "title": model.title,
        "description": model.description,
        "tags_json": list(model.tags),
        "severity": model.severity,
        "execution_mode": model.execution_mode,
        "default_trials": int(model.default_trials),
        "run_config_json": model.run_config.model_dump(mode="json", exclude_none=True),
        "initial_canvas_json": model.initial_canvas.model_dump(mode="json", exclude_none=True),
        "turns_json": [t.model_dump(mode="json", exclude_none=True) for t in model.turns],
        "lifecycle_hooks_json": model.lifecycle_hooks.model_dump(mode="json", exclude_none=True),
        "code_checks_json": model.code_checks.model_dump(mode="json", exclude_none=True),
        "judge_rubric_json": model.judge_rubric.model_dump(mode="json", exclude_none=True),
        "is_active": bool(model.is_active),
    }


def _serialize_eval_run(
    run: EvalRun,
    *,
    spec_version_tag: str | None = None,
) -> dict[str, Any]:
    return {
        "id": run.id,
        "name": run.name,
        "spec_version_id": run.spec_version_id,
        "spec_version_tag": spec_version_tag,
        "baseline_run_id": run.baseline_run_id,
        "suites": list(run.suites_json or []),
        "case_keys": list(run.case_keys_json or []),
        "candidate_model_spec": run.candidate_model_spec,
        "judge_model_spec": run.judge_model_spec,
        "enable_judge": bool(run.enable_judge),
        "execution_mode": run.execution_mode,
        "trials_per_case": int(run.trials_per_case or 1),
        "concurrency": int(run.concurrency or 4),
        "max_cost_cny": _to_float(run.max_cost_cny, 4),
        "max_total_tokens": int(run.max_total_tokens or 0),
        "status": run.status,
        "error_message": run.error_message,
        "heartbeat_at": _iso_utc(run.heartbeat_at),
        "cancel_requested_at": _iso_utc(run.cancel_requested_at),
        "total_trials": int(run.total_trials or 0),
        "completed_trials": int(run.completed_trials or 0),
        "passed_trials": int(run.passed_trials or 0),
        "failed_trials": int(run.failed_trials or 0),
        "judge_error_count": int(run.judge_error_count or 0),
        "has_unpriced_cost": bool(run.has_unpriced_cost),
        "summary_metrics": dict(run.summary_metrics_json or {}),
        "candidate_cost_cny": _to_float(run.candidate_cost_cny, 6),
        "judge_cost_cny": _to_float(run.judge_cost_cny, 6),
        "total_cost_cny": _to_float(run.total_cost_cny, 6),
        "started_at": _iso_utc(run.started_at),
        "completed_at": _iso_utc(run.completed_at),
        "created_by": run.created_by,
        "created_at": _iso_utc(run.created_at),
        "updated_at": _iso_utc(run.updated_at),
    }


def _serialize_trial_result(t: EvalTrialResult) -> dict[str, Any]:
    return {
        "id": t.id,
        "eval_run_id": t.eval_run_id,
        "case_id": t.case_id,
        "case_key": t.case_key_snapshot,
        "case_key_snapshot": t.case_key_snapshot,
        "suite": t.suite_snapshot,
        "suite_snapshot": t.suite_snapshot,
        "trial_index": int(t.trial_index),
        "status": t.status,
        "turn_intent": dict(t.turn_intent_json or {}),
        "final_run_status": t.final_run_status,
        "code_passed": bool(t.code_passed),
        "code_assertions": list(t.code_assertions_json or []),
        "judge_status": t.judge_status,
        "judge_score": float(t.judge_score) if t.judge_score is not None else None,
        "judge_passed": t.judge_passed,
        "judge_detail": dict(t.judge_detail_json or {}),
        "overall_passed": t.overall_passed,
        "trajectory": dict(t.trajectory_json or {}),
        "raw_reply": t.raw_reply or "",
        "final_reply": t.final_reply or "",
        "outcome_canvas": dict(t.outcome_canvas_json or {}),
        "steps_count": int(t.steps_count or 0),
        "tool_call_count": int(t.tool_call_count or 0),
        "tool_error_count": int(t.tool_error_count or 0),
        "latency_ms": int(t.latency_ms or 0),
        "ttft_ms": int(t.ttft_ms) if t.ttft_ms is not None else None,
        "input_tokens": int(t.input_tokens or 0),
        "cache_read_tokens": int(t.cache_read_tokens or 0),
        "output_tokens": int(t.output_tokens or 0),
        "reasoning_tokens": int(t.reasoning_tokens or 0),
        "candidate_cost_cny": _to_float(t.candidate_cost_cny, 6),
        "judge_input_tokens": int(t.judge_input_tokens or 0),
        "judge_output_tokens": int(t.judge_output_tokens or 0),
        "judge_cost_cny": _to_float(t.judge_cost_cny, 6),
        "has_unpriced_cost": bool(t.has_unpriced_cost),
        "error_message": t.error_message,
        "created_at": _iso_utc(t.created_at),
        "updated_at": _iso_utc(t.updated_at),
    }


def _serialize_human_review(rev: EvalHumanReview) -> dict[str, Any]:
    return {
        "id": rev.id,
        "case_key": rev.case_key,
        "baseline_run_id": rev.baseline_run_id,
        "candidate_run_id": rev.candidate_run_id,
        "left_trial_id": rev.left_trial_id,
        "right_trial_id": rev.right_trial_id,
        "verdict": rev.verdict,
        "human_score": float(rev.human_score) if rev.human_score is not None else None,
        "notes": rev.notes or "",
        "reviewer_user_id": rev.reviewer_user_id,
        "created_at": _iso_utc(rev.created_at),
        "updated_at": _iso_utc(rev.updated_at),
    }


async def _resolve_matching_active_cases(
    db: AsyncSession,
    *,
    suites: list[str] | None = None,
    case_keys: list[str] | None = None,
) -> list[EvalCase]:
    clean_keys = [str(k).strip() for k in list(case_keys or []) if str(k or "").strip()]
    clean_suites = [str(s).strip() for s in list(suites or []) if str(s or "").strip()]

    stmt = select(EvalCase).where(EvalCase.is_archived.is_(False))
    if clean_keys:
        stmt = stmt.where(EvalCase.case_key.in_(clean_keys))
    else:
        stmt = stmt.where(func.coalesce(EvalCase.ui_active_override, EvalCase.is_active).is_(True))
        if clean_suites:
            stmt = stmt.where(EvalCase.suite.in_(clean_suites))
    stmt = stmt.order_by(EvalCase.suite.asc(), EvalCase.case_key.asc())
    return list((await db.scalars(stmt)).all())


async def _get_active_eval_run_id(db: AsyncSession) -> str | None:
    return await db.scalar(
        select(EvalRun.id).where(EvalRun.status.in_(_ACTIVE_RUN_STATUSES)).order_by(EvalRun.created_at.desc()).limit(1)
    )


async def _load_version_tags_map(
    db: AsyncSession,
    version_ids: list[str | None],
) -> dict[str, str]:
    clean_ids = sorted({vid for vid in version_ids if vid})
    if not clean_ids:
        return {}
    rows = (
        await db.execute(
            select(AgentSpecVersion.id, AgentSpecVersion.version_tag).where(AgentSpecVersion.id.in_(clean_ids))
        )
    ).all()
    return {str(vid): str(tag) for vid, tag in rows if vid}


async def _load_prod_kpis_by_version(
    db: AsyncSession,
    version_ids: list[str],
) -> dict[str, dict[str, Any]]:
    if not version_ids:
        return {}
    zero_dec = Decimal("0")
    status_low = func.lower(func.coalesce(UsageAuditLog.status, ""))
    stmt = (
        select(
            UsageAuditLog.agent_spec_version_id.label("ver_id"),
            func.count(UsageAuditLog.id).label("total_calls"),
            func.coalesce(func.sum(case((status_low == "failed", 1), else_=0)), 0).label("failed_calls"),
            func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec).label("total_cost_cny"),
            func.coalesce(func.sum(UsageAuditLog.input_tokens), 0).label("total_input_tokens"),
            func.coalesce(func.sum(UsageAuditLog.cache_read_tokens), 0).label("total_cache_read_tokens"),
            func.avg(UsageAuditLog.latency_ms).label("avg_latency_ms"),
        )
        .where(UsageAuditLog.agent_spec_version_id.in_(version_ids))
        .group_by(UsageAuditLog.agent_spec_version_id)
    )
    rows = (await db.execute(stmt)).all()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        vid = str(row.ver_id or "")
        if not vid:
            continue
        total_calls = int(row.total_calls or 0)
        failed_calls = int(row.failed_calls or 0)
        total_cost = _to_float(row.total_cost_cny, 6)
        in_tok = int(row.total_input_tokens or 0)
        cache_tok = int(row.total_cache_read_tokens or 0)
        out[vid] = {
            "total_calls": total_calls,
            "failed_calls": failed_calls,
            "error_rate": round(failed_calls / total_calls, 4) if total_calls > 0 else 0.0,
            "total_cost_cny": total_cost,
            "avg_cost_cny": round(total_cost / total_calls, 6) if total_calls > 0 else 0.0,
            "cache_hit_rate": round(min(1.0, cache_tok / in_tok), 4) if in_tok > 0 else 0.0,
            "avg_latency_ms": (
                int(round(float(row.avg_latency_ms))) if total_calls > 0 and row.avg_latency_ms is not None else None
            ),
        }
    return out


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class SpecSnapshotRequest(BaseModel):
    note: str | None = None


class SpecVersionPatchRequest(BaseModel):
    changelog_md: str | None = None
    version_tag: str | None = None
    is_baseline: bool | None = None


class EvalRunEstimateRequest(BaseModel):
    suites: list[str] = Field(default_factory=list)
    case_keys: list[str] = Field(default_factory=list)
    trials_per_case: int = Field(default=1, ge=1, le=5)
    enable_judge: bool = True
    execution_mode: str = "mock_media"
    concurrency: int | None = Field(default=None, ge=1, le=16)
    candidate_model_spec: str | None = Field(default=None, max_length=128)
    judge_model_spec: str | None = Field(default=None, max_length=128)


class EvalRunCreateRequest(BaseModel):
    name: str | None = None
    suites: list[str] = Field(default_factory=list)
    case_keys: list[str] = Field(default_factory=list)
    baseline_run_id: str | None = None
    candidate_model_spec: str | None = Field(default=None, max_length=128)
    judge_model_spec: str | None = Field(default=None, max_length=128)
    enable_judge: bool = True
    execution_mode: str = "mock_media"
    trials_per_case: int = 1
    concurrency: int | None = Field(default=None, ge=1, le=16)
    max_cost_cny: float | None = Field(default=None, gt=0.0, le=10000.0)
    max_total_tokens: int | None = Field(default=None, ge=1000, le=100_000_000)


class CloneEvalCaseRequest(BaseModel):
    case_key: str | None = None
    title: str | None = None
    suite: str | None = None


class EvalHumanReviewRequest(BaseModel):
    case_key: str = Field(min_length=1, max_length=128)
    baseline_run_id: str | None = None
    candidate_run_id: str | None = None
    left_trial_id: str | None = Field(default=None, max_length=64)
    right_trial_id: str | None = Field(default=None, max_length=64)
    verdict: Literal["left_better", "right_better", "tie", "both_bad", "pass", "fail", "note"]
    human_score: float | None = Field(default=None, ge=0.0, le=5.0)
    notes: str = Field(default="", max_length=4000)


# ---------------------------------------------------------------------------
# 1. Dedicated Eval Settings
# ---------------------------------------------------------------------------


@router.get("/settings")
async def get_eval_settings(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    resolved = await resolve_effective_eval_settings(db)
    return _build_settings_response(resolved)


@router.put("/settings")
async def put_eval_settings(
    payload: dict[str, Any] = Body(default_factory=dict),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    flat = _flatten_settings_payload(payload)
    try:
        resolved = await update_eval_settings(db, flat, updated_by=admin.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _build_settings_response(resolved)


@router.post("/settings/check")
async def check_eval_settings(
    payload: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    flat = _flatten_settings_payload(payload)
    try:
        return await test_eval_settings_connectivity(db, draft_overrides=flat or None)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 2. Agent Spec Versions & Production Telemetry
# ---------------------------------------------------------------------------


@router.get("/versions")
async def list_spec_versions(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    live_snap = build_current_agent_spec_snapshot()
    live_spec_hash = str(live_snap["spec_hash"])

    versions = list((await db.scalars(select(AgentSpecVersion).order_by(AgentSpecVersion.seq.desc()))).all())
    ver_ids = [v.id for v in versions]

    latest_runs_by_ver: dict[str, EvalRun] = {}
    if ver_ids:
        rn_col = (
            func.row_number()
            .over(
                partition_by=EvalRun.spec_version_id,
                order_by=(
                    EvalRun.completed_at.desc().nullslast(),
                    EvalRun.created_at.desc(),
                    EvalRun.id.desc(),
                ),
            )
            .label("rn")
        )
        ranked_subq = (
            select(EvalRun.id.label("run_id"), rn_col)
            .where(
                EvalRun.spec_version_id.in_(ver_ids),
                EvalRun.status.in_(_COMPLETED_RUN_STATUSES),
            )
            .subquery()
        )
        latest_runs = list(
            (
                await db.scalars(
                    select(EvalRun).join(ranked_subq, EvalRun.id == ranked_subq.c.run_id).where(ranked_subq.c.rn == 1)
                )
            ).all()
        )
        for run in latest_runs:
            if run.spec_version_id:
                latest_runs_by_ver[run.spec_version_id] = run

    prod_kpis_by_ver = await _load_prod_kpis_by_version(db, ver_ids)

    live_ver = next((v for v in versions if v.spec_hash == live_spec_hash), None)
    baseline_ver = next((v for v in versions if bool(v.is_baseline)), None)

    items = [
        _serialize_spec_version(
            v,
            live_spec_hash=live_spec_hash,
            latest_eval_run=latest_runs_by_ver.get(v.id),
            prod_kpis=prod_kpis_by_ver.get(v.id),
        )
        for v in versions
    ]
    return {
        "live_spec_hash": live_spec_hash,
        "live_version_recorded": live_ver is not None,
        "live_version_id": live_ver.id if live_ver is not None else None,
        "live_version_tag": live_ver.version_tag if live_ver is not None else None,
        "baseline_version_id": baseline_ver.id if baseline_ver is not None else None,
        "items": items,
    }


@router.post("/versions/snapshot")
async def snapshot_current_spec_version(
    body: SpecSnapshotRequest | None = Body(default=None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    note = (body.note or "").strip() if body is not None else ""
    ver = await ensure_current_agent_spec_version(
        db,
        note=note or None,
        note_source="manual_ui",
    )
    if note and ver.changelog_updated_by != admin.id:
        ver.changelog_updated_by = admin.id
        await db.commit()
        await db.refresh(ver)

    live_spec_hash = str(build_current_agent_spec_snapshot()["spec_hash"])
    prod_kpis_map = await _load_prod_kpis_by_version(db, [ver.id])
    latest_run = await db.scalar(
        select(EvalRun)
        .where(
            EvalRun.spec_version_id == ver.id,
            EvalRun.status.in_(_COMPLETED_RUN_STATUSES),
        )
        .order_by(EvalRun.completed_at.desc().nullslast(), EvalRun.created_at.desc())
        .limit(1)
    )
    return _serialize_spec_version(
        ver,
        live_spec_hash=live_spec_hash,
        latest_eval_run=latest_run,
        prod_kpis=prod_kpis_map.get(ver.id),
    )


@router.get("/versions/{version_id}/diff")
async def diff_spec_versions(
    version_id: str,
    compare_to: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    to_ver = await db.get(AgentSpecVersion, version_id)
    if to_ver is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的 Agent Spec 版本不存在")

    from_ver: AgentSpecVersion | None = None
    clean_compare = (compare_to or "").strip()
    if clean_compare:
        from_ver = await db.get(AgentSpecVersion, clean_compare)
        if from_ver is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="对比基准 Agent Spec 版本不存在")
    elif to_ver.parent_version_id:
        from_ver = await db.get(AgentSpecVersion, to_ver.parent_version_id)

    diff = compute_spec_diff(
        from_ver.snapshot_json if from_ver is not None else None,
        to_ver.snapshot_json,
    )
    return {
        "from_version": _serialize_spec_version_brief(from_ver) if from_ver is not None else None,
        "to_version": _serialize_spec_version_brief(to_ver),
        "diff": diff,
    }


@router.patch("/versions/{version_id}")
async def patch_spec_version(
    version_id: str,
    body: SpecVersionPatchRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ver = await db.get(AgentSpecVersion, version_id)
    if ver is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的 Agent Spec 版本不存在")

    if body.changelog_md is not None:
        ver.changelog_md = body.changelog_md
        ver.changelog_source = "manual_ui"
        ver.changelog_updated_by = admin.id
        ver.changelog_updated_at = datetime.now(UTC)

    if body.version_tag is not None:
        clean_tag = body.version_tag.strip()
        if not clean_tag or len(clean_tag) > 64:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="version_tag 不能为空且长度不得超过 64 字符",
            )
        ver.version_tag = clean_tag

    if body.is_baseline is False:
        ver.is_baseline = False

    await db.commit()
    await db.refresh(ver)

    if body.is_baseline is True:
        try:
            ver = await set_baseline_spec_version(db, ver.id)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    live_spec_hash = str(build_current_agent_spec_snapshot()["spec_hash"])
    prod_kpis_map = await _load_prod_kpis_by_version(db, [ver.id])
    latest_run = await db.scalar(
        select(EvalRun)
        .where(
            EvalRun.spec_version_id == ver.id,
            EvalRun.status.in_(_COMPLETED_RUN_STATUSES),
        )
        .order_by(EvalRun.completed_at.desc().nullslast(), EvalRun.created_at.desc())
        .limit(1)
    )
    return _serialize_spec_version(
        ver,
        live_spec_hash=live_spec_hash,
        latest_eval_run=latest_run,
        prod_kpis=prod_kpis_map.get(ver.id),
    )


# ---------------------------------------------------------------------------
# 3. Eval Cases Management, YAML Sync/Export & Audit-to-Case 2-Step Converter
# ---------------------------------------------------------------------------


@router.get("/cases")
async def list_eval_cases(
    suite: str | None = Query(None),
    source: str | None = Query(None),
    is_active: bool | None = Query(None),
    active_only: bool = Query(False),
    q: str | None = Query(None),
    include_archived: bool = Query(False),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    # Suite counts across all non-archived (or all when include_archived=True)
    count_stmt = select(EvalCase.suite, func.count(EvalCase.id)).group_by(EvalCase.suite)
    if not include_archived:
        count_stmt = count_stmt.where(EvalCase.is_archived.is_(False))
    suite_rows = (await db.execute(count_stmt)).all()
    suite_counts = {str(s): int(cnt or 0) for s, cnt in suite_rows if s}

    conditions: list[Any] = []
    if not include_archived:
        conditions.append(EvalCase.is_archived.is_(False))
    if suite and suite.strip():
        conditions.append(EvalCase.suite == suite.strip())
    if source and source.strip():
        conditions.append(EvalCase.source == source.strip())
    if is_active is not None:
        conditions.append(func.coalesce(EvalCase.ui_active_override, EvalCase.is_active).is_(is_active))
    elif active_only:
        conditions.append(func.coalesce(EvalCase.ui_active_override, EvalCase.is_active).is_(True))
    if q and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        conditions.append(
            or_(
                EvalCase.case_key.ilike(pattern, escape="\\"),
                EvalCase.title.ilike(pattern, escape="\\"),
                EvalCase.description.ilike(pattern, escape="\\"),
                EvalCase.suite.ilike(pattern, escape="\\"),
            )
        )

    rows = list(
        (
            await db.scalars(
                select(EvalCase).where(*conditions).order_by(EvalCase.suite.asc(), EvalCase.case_key.asc())
            )
        ).all()
    )

    visible_keys = {r.case_key for r in rows}
    recent_completed_runs = list(
        (
            await db.scalars(
                select(EvalRun)
                .where(EvalRun.status.in_(_COMPLETED_RUN_STATUSES))
                .order_by(EvalRun.completed_at.desc().nullslast(), EvalRun.created_at.desc())
                .limit(20)
            )
        ).all()
    )
    latest_run = recent_completed_runs[0] if recent_completed_runs else None
    latest_by_case: dict[str, dict[str, Any]] = {}

    if visible_keys and recent_completed_runs:
        missing_summary_run_ids = [
            run.id
            for run in recent_completed_runs
            if not isinstance((run.summary_metrics_json or {}).get("per_case"), dict)
            or not (run.summary_metrics_json or {}).get("per_case")
        ]
        trials_by_run: dict[str, list[EvalTrialResult]] = {}
        if missing_summary_run_ids:
            fallback_trials = list(
                (
                    await db.scalars(
                        select(EvalTrialResult).where(
                            EvalTrialResult.eval_run_id.in_(missing_summary_run_ids),
                            EvalTrialResult.case_key_snapshot.in_(visible_keys),
                        )
                    )
                ).all()
            )
            for tr in fallback_trials:
                trials_by_run.setdefault(tr.eval_run_id, []).append(tr)

        remaining_keys = set(visible_keys)
        for run in recent_completed_runs:
            if not remaining_keys:
                break
            per_case = (run.summary_metrics_json or {}).get("per_case")
            if not isinstance(per_case, dict) or not per_case:
                run_trials = trials_by_run.get(run.id) or []
                if not run_trials:
                    continue
                computed = compute_run_summary_metrics(run_trials, trials_per_case=run.trials_per_case)
                per_case = computed.get("per_case") or {}

            for ck in list(remaining_keys):
                stats = per_case.get(ck)
                if isinstance(stats, dict):
                    latest_by_case[ck] = {
                        "eval_run_id": run.id,
                        "trials": int(stats.get("trials") or 0),
                        "passed_count": int(stats.get("passed_count") or 0),
                        "pass_rate": float(stats.get("pass_rate") or 0.0),
                        "all_pass": bool(stats.get("all_pass")),
                        "is_flaky": bool(stats.get("is_flaky")),
                        "avg_judge_score": stats.get("avg_judge_score"),
                    }
                    remaining_keys.discard(ck)

    items = [_serialize_eval_case(r, latest_result=latest_by_case.get(r.case_key)) for r in rows]
    return {
        "items": items,
        "total": len(items),
        "suite_counts": suite_counts,
        "latest_run_id": latest_run.id if latest_run is not None else None,
    }


@router.post("/cases/sync-yaml")
async def sync_yaml_eval_cases(
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    try:
        return await sync_git_eval_cases(db)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/cases/export-yaml")
async def export_eval_cases_yaml(
    ids: str | None = Query(None),
    suite: str | None = Query(None),
    source: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> Response:
    conditions: list[Any] = []
    id_list = [x.strip() for x in (ids or "").split(",") if x.strip()]
    if id_list:
        conditions.append(EvalCase.id.in_(id_list))
    else:
        conditions.append(EvalCase.is_archived.is_(False))
    if suite and suite.strip():
        conditions.append(EvalCase.suite == suite.strip())
    if source and source.strip():
        conditions.append(EvalCase.source == source.strip())

    rows = list(
        (
            await db.scalars(
                select(EvalCase).where(*conditions).order_by(EvalCase.suite.asc(), EvalCase.case_key.asc())
            )
        ).all()
    )
    yaml_text = export_cases_to_yaml(rows, suite=suite.strip() if suite and suite.strip() else None)
    return Response(
        content=yaml_text,
        media_type="text/yaml; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="lumen_eval_cases.yaml"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/cases/from-audit/{audit_id}/preview")
async def preview_case_from_audit(
    audit_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await preview_eval_case_from_audit(db, audit_id)


@router.post("/cases/from-audit/{audit_id}")
async def create_case_from_audit(
    audit_id: str,
    payload: dict[str, Any] = Body(...),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="请求体必须为 JSON 对象")

    audit_row = await db.get(UsageAuditLog, audit_id)
    if audit_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="审计记录不存在")

    raw_payload = dict(payload)
    overwrite_if_exists = bool(raw_payload.pop("overwrite_if_exists", False))
    if isinstance(raw_payload.get("draft"), dict) and "overwrite_if_exists" in raw_payload["draft"]:
        draft_copy = dict(raw_payload["draft"])
        nested_overwrite = bool(draft_copy.pop("overwrite_if_exists", False))
        overwrite_if_exists = overwrite_if_exists or nested_overwrite
        raw_payload["draft"] = draft_copy

    existing_row = await db.scalar(select(EvalCase).where(EvalCase.source_audit_id == audit_id).limit(1))
    if existing_row is not None and (not overwrite_if_exists or existing_row.source == "git_yaml"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"该审计记录已沉淀为评测用例 ({existing_row.id})，请勿重复创建",
        )

    normalized = _normalize_case_payload(raw_payload)
    model = _validate_case_model(normalized)

    if existing_row is not None:
        dup_key = await db.scalar(
            select(EvalCase.id).where(EvalCase.case_key == model.case_key, EvalCase.id != existing_row.id).limit(1)
        )
        if dup_key is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"用例标识 case_key={model.case_key!r} 已被其他用例占用，请修改后重试",
            )

        cols = _model_to_case_columns(model)
        for col_name, col_val in cols.items():
            setattr(existing_row, col_name, col_val)
        existing_row.source_run_id = audit_row.run_id
        existing_row.ui_active_override = None
        existing_row.is_archived = False
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="评测用例唯一约束冲突（case_key 或 source_audit_id 已存在）",
            ) from exc
        await db.refresh(existing_row)
        return _serialize_eval_case(existing_row)

    dup_key = await db.scalar(select(EvalCase.id).where(EvalCase.case_key == model.case_key).limit(1))
    if dup_key is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"用例标识 case_key={model.case_key!r} 已存在，请修改后重试",
        )

    cols = _model_to_case_columns(model)
    row = EvalCase(
        **cols,
        source="prod_audit",
        source_audit_id=audit_id,
        source_run_id=audit_row.run_id,
        ui_active_override=None,
        is_archived=False,
        created_by=admin.id,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="评测用例唯一约束冲突（case_key 或 source_audit_id 已存在）",
        ) from exc
    await db.refresh(row)
    return _serialize_eval_case(row)


@router.post("/cases")
async def create_manual_eval_case(
    payload: dict[str, Any] = Body(...),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    normalized = _normalize_case_payload(payload)
    model = _validate_case_model(normalized)

    dup = await db.scalar(select(EvalCase.id).where(EvalCase.case_key == model.case_key).limit(1))
    if dup is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"用例标识 case_key={model.case_key!r} 已存在",
        )

    cols = _model_to_case_columns(model)
    row = EvalCase(
        **cols,
        source="manual",
        ui_active_override=None,
        is_archived=False,
        created_by=admin.id,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"用例标识 case_key={model.case_key!r} 已存在",
        ) from exc
    await db.refresh(row)
    return _serialize_eval_case(row)


@router.patch("/cases/{case_id}")
async def patch_eval_case(
    case_id: str,
    payload: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await db.get(EvalCase, case_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="评测用例不存在")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="请求体必须为 JSON 对象")

    if row.source == "git_yaml":
        disallowed_keys = set(payload.keys()) - {"is_active"}
        if disallowed_keys:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Git YAML 基线用例主体内容只读，仅允许切换启停状态（is_active）；如需定制请先克隆为手动用例。",
            )
        if "is_active" in payload:
            raw_active = payload["is_active"]
            if not isinstance(raw_active, bool):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="is_active 必须为布尔值（true 或 false）",
                )
            row.ui_active_override = raw_active
            row.is_active = raw_active
            await db.commit()
            await db.refresh(row)
        return _serialize_eval_case(row)

    # Full edit for `prod_audit` / `manual`
    base_doc: dict[str, Any] = {
        "case_key": row.case_key,
        "suite": row.suite,
        "title": row.title,
        "description": row.description or "",
        "tags": list(row.tags_json or []),
        "severity": row.severity or "normal",
        "execution_mode": row.execution_mode or "mock_media",
        "default_trials": int(row.default_trials or 1),
        "is_active": _effective_case_active(row),
        "run_config": copy.deepcopy(dict(row.run_config_json or {})),
        "initial_canvas": copy.deepcopy(dict(row.initial_canvas_json or {})),
        "turns": copy.deepcopy(list(row.turns_json or [])),
        "lifecycle_hooks": copy.deepcopy(dict(row.lifecycle_hooks_json or {})),
        "code_checks": copy.deepcopy(dict(row.code_checks_json or {})),
        "judge_rubric": copy.deepcopy(dict(row.judge_rubric_json or {})),
    }
    normalized_patch = _normalize_case_payload(payload)
    merged = {**base_doc, **normalized_patch}
    model = _validate_case_model(merged)

    if model.case_key != row.case_key:
        dup = await db.scalar(
            select(EvalCase.id).where(EvalCase.case_key == model.case_key, EvalCase.id != row.id).limit(1)
        )
        if dup is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"用例标识 case_key={model.case_key!r} 已被其他用例占用",
            )

    cols = _model_to_case_columns(model)
    for col_name, col_val in cols.items():
        setattr(row, col_name, col_val)
    row.ui_active_override = None

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"用例标识 case_key={model.case_key!r} 已存在",
        ) from exc
    await db.refresh(row)
    return _serialize_eval_case(row)


@router.delete("/cases/{case_id}")
async def delete_eval_case(
    case_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await db.get(EvalCase, case_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="评测用例不存在")
    if row.source == "git_yaml":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Git YAML 基线用例不可直接删除，请改为禁用或在 Git 仓库中移除。",
        )
    await db.delete(row)
    await db.commit()
    return {"deleted": True, "id": case_id}


@router.post("/cases/{case_id}/clone")
async def clone_eval_case(
    case_id: str,
    body: CloneEvalCaseRequest | None = Body(default=None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await db.get(EvalCase, case_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="评测用例不存在")

    req_key = (body.case_key or "").strip() if body is not None and body.case_key is not None else ""
    req_title = (body.title or "").strip() if body is not None and body.title is not None else ""
    req_suite = (body.suite or "").strip() if body is not None and body.suite is not None else ""

    if req_key:
        new_key = req_key
    else:
        base_prefix = row.case_key[:110].rstrip("._-") or "case"
        new_key = f"{base_prefix}_copy_{secrets.token_hex(3)}"
        for _ in range(5):
            exists = await db.scalar(select(EvalCase.id).where(EvalCase.case_key == new_key).limit(1))
            if exists is None:
                break
            new_key = f"{base_prefix}_copy_{secrets.token_hex(4)}"
        new_key = new_key[:128]

    new_title = req_title if req_title else f"{row.title} (副本)"[:255]
    new_suite = req_suite if req_suite else row.suite

    candidate_doc: dict[str, Any] = {
        "case_key": new_key,
        "suite": new_suite,
        "title": new_title,
        "description": row.description or "",
        "tags": copy.deepcopy(list(row.tags_json or [])),
        "severity": row.severity or "normal",
        "execution_mode": row.execution_mode or "mock_media",
        "default_trials": int(row.default_trials or 1),
        "is_active": True,
        "run_config": copy.deepcopy(dict(row.run_config_json or {})),
        "initial_canvas": copy.deepcopy(dict(row.initial_canvas_json or {})),
        "turns": copy.deepcopy(list(row.turns_json or [])),
        "lifecycle_hooks": copy.deepcopy(dict(row.lifecycle_hooks_json or {})),
        "code_checks": copy.deepcopy(dict(row.code_checks_json or {})),
        "judge_rubric": copy.deepcopy(dict(row.judge_rubric_json or {})),
    }
    model = _validate_case_model(candidate_doc)

    dup = await db.scalar(select(EvalCase.id).where(EvalCase.case_key == model.case_key).limit(1))
    if dup is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"用例标识 case_key={model.case_key!r} 已存在，请修改后重试",
        )

    cols = _model_to_case_columns(model)
    cloned = EvalCase(
        **cols,
        source="manual",
        source_audit_id=None,
        source_run_id=None,
        yaml_path=None,
        yaml_content_hash=None,
        ui_active_override=None,
        is_archived=False,
        created_by=admin.id,
    )
    db.add(cloned)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"用例标识 case_key={model.case_key!r} 已存在",
        ) from exc
    await db.refresh(cloned)
    return _serialize_eval_case(cloned)


# ---------------------------------------------------------------------------
# 4. Eval Runs, Estimate, Compare, Cancel, Retry Judge, Trials & Human Reviews
# ---------------------------------------------------------------------------


@router.get("/runs")
async def list_eval_runs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    spec_version_id: str | None = Query(None),
    status: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    conditions: list[Any] = []
    if spec_version_id and spec_version_id.strip():
        conditions.append(EvalRun.spec_version_id == spec_version_id.strip())
    if status and status.strip():
        conditions.append(EvalRun.status == status.strip())

    total = int((await db.scalar(select(func.count(EvalRun.id)).where(*conditions))) or 0)
    stmt = (
        select(EvalRun)
        .where(*conditions)
        .order_by(EvalRun.created_at.desc(), EvalRun.id.desc())
        .offset(offset)
        .limit(limit)
    )
    runs = list((await db.scalars(stmt)).all())

    active_run = await db.scalar(
        select(EvalRun).where(EvalRun.status.in_(_ACTIVE_RUN_STATUSES)).order_by(EvalRun.created_at.desc()).limit(1)
    )
    version_ids = [r.spec_version_id for r in runs]
    if active_run is not None:
        version_ids.append(active_run.spec_version_id)
    tags_map = await _load_version_tags_map(db, version_ids)

    return {
        "items": [_serialize_eval_run(r, spec_version_tag=tags_map.get(r.spec_version_id or "")) for r in runs],
        "total": total,
        "active_run_id": active_run.id if active_run is not None else None,
        "active_run": (
            _serialize_eval_run(
                active_run,
                spec_version_tag=tags_map.get(active_run.spec_version_id or ""),
            )
            if active_run is not None
            else None
        ),
    }


@router.post("/runs/estimate")
async def estimate_eval_run(
    body: EvalRunEstimateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    resolved = await resolve_effective_eval_settings(db)
    cases = await _resolve_matching_active_cases(
        db,
        suites=body.suites,
        case_keys=body.case_keys,
    )
    active_case_count = len(cases)
    trials_per_case = int(body.trials_per_case)
    total_trials = active_case_count * trials_per_case

    raw_cand_spec = (
        body.candidate_model_spec if body.candidate_model_spec is not None else resolved.default_candidate_model
    )
    cand_spec = _canonicalize_eval_llm_spec(raw_cand_spec, field_name="candidate_model_spec")
    if body.judge_model_spec is not None:
        judge_spec = _canonicalize_eval_llm_spec(body.judge_model_spec, field_name="judge_model_spec")
    elif body.enable_judge:
        judge_spec = _canonicalize_eval_llm_spec(resolved.default_judge_model, field_name="judge_model_spec")
    else:
        judge_spec = (resolved.default_judge_model or "").strip()
    agent_ready = _model_has_credentials(cand_spec, resolved)
    judge_ready = _model_has_credentials(judge_spec, resolved)

    concurrency = max(1, min(16, int(body.concurrency or resolved.default_concurrency or 4)))
    batches = math.ceil(total_trials / concurrency) if total_trials > 0 else 0

    # Illustrative token loads, not a model-independent flat fee or a bound on tool loops.
    candidate_turns = sum(max(1, len(case.turns_json or [])) for case in cases)
    judge_calls = sum(
        1
        for case in cases
        if body.enable_judge and case.judge_rubric_json and case.judge_rubric_json.get("enabled", True)
    )

    def estimate_cost(in_tokens: int, out_tokens: int) -> tuple[float, bool]:
        cost, unknown = calculate_eval_cost_cny("", cand_spec, in_tokens, out_tokens)
        total = cost * candidate_turns
        if judge_calls:
            judge_cost, judge_unknown = calculate_eval_cost_cny("", judge_spec, in_tokens, out_tokens)
            total += judge_cost * judge_calls
            unknown |= judge_unknown
        return round(total * trials_per_case, 6), unknown

    est_cost_min, fallback_min = estimate_cost(4000, 500)
    est_cost_max, fallback_max = estimate_cost(32000, 4000)
    assumptions = (
        "按每轮对话及每次启用的裁判分别试算输入/输出 4000/500 和 32000/4000 Token，不含缓存折扣和额外工具轮次。"
    )
    if fallback_min or fallback_max:
        assumptions += "部分模型使用参考费率。"

    est_dur_min = batches * (12 if body.enable_judge else 8)
    est_dur_max = batches * (35 if body.enable_judge else 25)

    active_run_id = await _get_active_eval_run_id(db)

    live_hash = str(build_current_agent_spec_snapshot()["spec_hash"])
    live_ver = await db.scalar(select(AgentSpecVersion).where(AgentSpecVersion.spec_hash == live_hash).limit(1))

    return {
        "active_case_count": active_case_count,
        "trials_per_case": trials_per_case,
        "total_trials": total_trials,
        "est_cost_cny_min": est_cost_min,
        "est_cost_cny_max": est_cost_max,
        "cost_assumptions": assumptions,
        "est_duration_sec_min": est_dur_min,
        "est_duration_sec_max": est_dur_max,
        "has_active_run": active_run_id is not None,
        "active_run_id": active_run_id,
        "agent_ready": agent_ready,
        "judge_ready": judge_ready,
        "candidate_model_spec": cand_spec,
        "judge_model_spec": judge_spec if body.enable_judge else None,
        "live_version_tag": live_ver.version_tag if live_ver is not None else None,
        "live_version_id": live_ver.id if live_ver is not None else None,
    }


@router.post("/runs")
async def create_eval_run(
    body: EvalRunCreateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if body.execution_mode != "mock_media":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="当前仅支持 mock_media 沙盒评测模式，live_media 暂未开放。",
        )
    if body.trials_per_case not in (1, 3, 5):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="trials_per_case 仅支持 1、3 或 5。",
        )

    resolved = await resolve_effective_eval_settings(db)
    raw_cand_spec = (
        body.candidate_model_spec if body.candidate_model_spec is not None else resolved.default_candidate_model
    )
    cand_spec = _canonicalize_eval_llm_spec(raw_cand_spec, field_name="candidate_model_spec")
    if body.enable_judge:
        raw_judge_spec = body.judge_model_spec if body.judge_model_spec is not None else resolved.default_judge_model
        judge_spec: str | None = _canonicalize_eval_llm_spec(raw_judge_spec, field_name="judge_model_spec")
    else:
        judge_spec = None

    if not _model_has_credentials(cand_spec, resolved):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"候选模型 {cand_spec!r} 对应的评测专用 API Key 未配置，请先在评测设置中完成配置。",
        )
    if body.enable_judge and not _model_has_credentials(judge_spec, resolved):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"裁判模型 {judge_spec!r} 对应的评测专用 API Key 未配置，请先配置或关闭 LLM 裁判。",
        )

    cases = await _resolve_matching_active_cases(
        db,
        suites=body.suites,
        case_keys=body.case_keys,
    )
    if not cases:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="所选范围下没有可执行的启用评测用例。",
        )

    clean_baseline_id = (body.baseline_run_id or "").strip() or None
    if clean_baseline_id:
        base_exists = await db.get(EvalRun, clean_baseline_id)
        if base_exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="指定的对比基线 EvalRun 不存在",
            )

    active_run_id = await _get_active_eval_run_id(db)
    if active_run_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"当前已有正在运行的评测批次 ({active_run_id})，请等待其完成或取消后再发起新评测。",
        )

    spec_ver = await ensure_current_agent_spec_version(db, note_source="auto")

    concurrency = max(1, min(16, int(body.concurrency or resolved.default_concurrency or 4)))
    max_cost = Decimal(str(body.max_cost_cny if body.max_cost_cny is not None else resolved.max_cost_cny_per_run))
    max_tokens = int(body.max_total_tokens if body.max_total_tokens is not None else resolved.max_total_tokens_per_run)
    if (
        not max_cost.is_finite()
        or not 0 < max_cost <= 10000
        or max_cost != max_cost.quantize(Decimal("0.0001"))
        or not 0 < max_tokens <= 100_000_000
    ):
        raise HTTPException(400, "费用或 Token 上限无效，费用最多支持四位小数")

    clean_suites = [s.strip() for s in body.suites if s and s.strip()]
    clean_keys = list(dict.fromkeys(k.strip() for k in body.case_keys if k and k.strip()))
    if clean_keys and len(clean_keys) != len(cases):
        raise HTTPException(400, "部分所选用例已不存在或已归档，请刷新后重试")
    default_name = (f"Eval {spec_ver.version_tag} · {','.join(clean_suites) if clean_suites else 'selected'}")[:255]
    run_name = (body.name or "").strip()[:255] or default_name

    run = EvalRun(
        name=run_name,
        spec_version_id=spec_ver.id,
        baseline_run_id=clean_baseline_id,
        suites_json=clean_suites,
        case_keys_json=clean_keys or [c.case_key for c in cases],
        case_snapshot_json=freeze_cases(cases),
        candidate_model_spec=cand_spec,
        judge_model_spec=judge_spec,
        enable_judge=bool(body.enable_judge),
        execution_mode="mock_media",
        trials_per_case=int(body.trials_per_case),
        concurrency=concurrency,
        max_cost_cny=max_cost,
        max_total_tokens=max_tokens,
        status="queued",
        total_trials=len(cases) * int(body.trials_per_case),
        created_by=admin.id,
    )
    db.add(run)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前已有正在运行的评测批次（单活约束冲突）。",
        ) from exc
    await db.refresh(run)

    try:
        pool = await get_arq_pool()
        job = await pool.enqueue_job("job_run_eval", run.id, _job_id=f"eval_{run.id}")
        if job is None:
            raise RuntimeError("ARQ job deduplicated / not enqueued")
    except Exception as exc:
        # A lost enqueue reply can race with a worker already claiming the batch.
        failed = await db.execute(
            update(EvalRun)
            .where(EvalRun.id == run.id, EvalRun.status == "queued", EvalRun.updated_at == run.updated_at)
            .values(status="failed", error_message=f"评测任务入队失败：{exc}"[:2000], completed_at=datetime.now(UTC))
        )
        await db.commit()
        if not failed.rowcount:
            await db.refresh(run)
            return _serialize_eval_run(run, spec_version_tag=spec_ver.version_tag)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="评测任务队列暂不可用（Redis/ARQ 入队失败），请稍后重试。",
        ) from exc

    return _serialize_eval_run(run, spec_version_tag=spec_ver.version_tag)


@router.get("/runs/compare")
async def compare_runs(
    candidate_run_id: str = Query(...),
    baseline_run_id: str | None = Query(None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    cand_run = await db.get(EvalRun, candidate_run_id)
    if cand_run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="候选 EvalRun 不存在")

    cand_trials = list(
        (
            await db.scalars(
                select(EvalTrialResult)
                .where(EvalTrialResult.eval_run_id == cand_run.id)
                .order_by(
                    EvalTrialResult.case_key_snapshot.asc(),
                    EvalTrialResult.trial_index.asc(),
                )
            )
        ).all()
    )

    clean_base_id = (baseline_run_id or "").strip() or None
    base_run: EvalRun | None = None
    base_trials: list[EvalTrialResult] = []
    if clean_base_id:
        base_run = await db.get(EvalRun, clean_base_id)
        if base_run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="基线 EvalRun 不存在")
        base_trials = list(
            (
                await db.scalars(
                    select(EvalTrialResult)
                    .where(EvalTrialResult.eval_run_id == base_run.id)
                    .order_by(
                        EvalTrialResult.case_key_snapshot.asc(),
                        EvalTrialResult.trial_index.asc(),
                    )
                )
            ).all()
        )

    # Gather metadata & human reviews for all involved case_keys
    all_keys = sorted({str(t.case_key_snapshot) for t in (*cand_trials, *base_trials) if t.case_key_snapshot})
    cases_map = await comparison_cases(db, all_keys, base_run, cand_run)

    reviews_by_key: dict[str, EvalHumanReview] = {}
    if all_keys:
        rev_stmt = (
            select(EvalHumanReview)
            .where(
                EvalHumanReview.case_key.in_(all_keys),
                EvalHumanReview.candidate_run_id == cand_run.id,
                EvalHumanReview.baseline_run_id == clean_base_id,
                EvalHumanReview.reviewer_user_id == admin.id,
            )
            .order_by(EvalHumanReview.updated_at.desc(), EvalHumanReview.created_at.desc())
        )
        # A standalone verdict or another reviewer's note is not this pair's verdict.
        for rev in await db.scalars(rev_stmt):
            reviews_by_key.setdefault(rev.case_key, rev)

    tags_map = await _load_version_tags_map(
        db, [cand_run.spec_version_id, base_run.spec_version_id if base_run else None]
    )

    cases_meta = {
        ck: {
            "suite": c.suite,
            "severity": c.severity,
            "tags": list(c.tags_json or []),
        }
        for ck, c in cases_map.items()
    }

    if base_run is not None:
        if "cases_meta" in inspect.signature(compare_eval_runs).parameters:
            result = compare_eval_runs(
                base_run,
                base_trials,
                cand_run,
                cand_trials,
                cases_meta=cases_meta,
            )
        else:
            result = compare_eval_runs(base_run, base_trials, cand_run, cand_trials)
        for item in result["cases"]:
            ck = str(item["case_key"])
            c_row = cases_map.get(ck)
            rev = reviews_by_key.get(ck)
            item["title"] = c_row.title if c_row is not None else ck
            item["severity"] = c_row.severity if c_row is not None else "normal"
            item["suite"] = item.get("suite") or (c_row.suite if c_row is not None else "")
            item["review_verdict"] = rev.verdict if rev is not None else None
            item["review_human_score"] = (
                float(rev.human_score) if rev is not None and rev.human_score is not None else None
            )
            item["review_notes"] = rev.notes if rev is not None else ""
        result["baseline_run"] = _serialize_eval_run(
            base_run, spec_version_tag=tags_map.get(base_run.spec_version_id or "")
        )
        result["candidate_run"] = _serialize_eval_run(
            cand_run, spec_version_tag=tags_map.get(cand_run.spec_version_id or "")
        )
        return result

    # Single-run breakdown when `baseline_run_id` is omitted
    cand_summary = compute_run_summary_metrics(
        cand_trials,
        trials_per_case=cand_run.trials_per_case,
        cases_meta=cases_meta,
    )
    counts = {
        "regressed": 0,
        "fixed": 0,
        "flaky": 0,
        "still_passing": 0,
        "still_failing": 0,
        "error": 0,
    }
    single_cases: list[dict[str, Any]] = []
    for ck, cc in sorted((cand_summary.get("per_case") or {}).items()):
        if cc["error_count"] > 0 and not cc["all_pass"]:
            st_lbl = "error"
        elif cc["is_flaky"]:
            st_lbl = "flaky"
        elif cc["all_pass"]:
            st_lbl = "still_passing"
        else:
            st_lbl = "still_failing"
        counts[st_lbl] += 1
        c_row = cases_map.get(ck)
        rev = reviews_by_key.get(ck)
        single_cases.append(
            {
                "case_key": ck,
                "title": c_row.title if c_row is not None else ck,
                "severity": c_row.severity if c_row is not None else "normal",
                "suite": cc.get("suite") or (c_row.suite if c_row is not None else ""),
                "status": st_lbl,
                "baseline": None,
                "candidate": cc,
                "pass_rate_delta": None,
                "judge_score_delta": None,
                "latency_ms_delta": None,
                "cost_cny_delta": None,
                "review_verdict": rev.verdict if rev is not None else None,
                "review_human_score": (
                    float(rev.human_score) if rev is not None and rev.human_score is not None else None
                ),
                "review_notes": rev.notes if rev is not None else "",
            }
        )

    return {
        "baseline_run_id": None,
        "candidate_run_id": cand_run.id,
        "baseline_run": None,
        "candidate_run": _serialize_eval_run(cand_run, spec_version_tag=tags_map.get(cand_run.spec_version_id or "")),
        "overlap_count": len(single_cases),
        "added_cases": [],
        "removed_cases": [],
        "comparison_warnings": [],
        "counts": counts,
        "has_regressions": False,
        "deltas": None,
        "baseline_summary": None,
        "candidate_summary": cand_summary,
        "cases": single_cases,
    }


@router.get("/runs/{run_id}")
async def get_eval_run(
    run_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    run = await db.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="EvalRun 不存在")
    tags_map = await _load_version_tags_map(db, [run.spec_version_id])
    return _serialize_eval_run(run, spec_version_tag=tags_map.get(run.spec_version_id or ""))


@router.post("/runs/{run_id}/cancel")
async def cancel_eval_run(
    run_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    run = await db.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="EvalRun 不存在")

    tags_map = await _load_version_tags_map(db, [run.spec_version_id])
    if run.status in _TERMINAL_RUN_STATUSES:
        return _serialize_eval_run(run, spec_version_tag=tags_map.get(run.spec_version_id or ""))

    with contextlib.suppress(Exception):
        await get_redis().set(eval_run_cancel_key(run_id), "1", ex=_CANCEL_KEY_TTL_SEC)

    now = datetime.now(UTC)
    res1 = await db.execute(
        update(EvalRun)
        .where(EvalRun.id == run_id, EvalRun.status == "queued")
        .values(
            status="cancelled",
            cancel_requested_at=now,
            completed_at=now,
            error_message="Cancelled by operator",
            updated_at=now,
        )
    )
    if res1.rowcount == 0:
        await db.execute(
            update(EvalRun)
            .where(EvalRun.id == run_id, EvalRun.status == "running")
            .values(
                status="cancelling",
                cancel_requested_at=func.coalesce(EvalRun.cancel_requested_at, now),
                updated_at=now,
            )
        )

    await db.commit()
    refreshed = await db.scalar(select(EvalRun).where(EvalRun.id == run_id).execution_options(populate_existing=True))
    if refreshed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="EvalRun 不存在")
    return _serialize_eval_run(refreshed, spec_version_tag=tags_map.get(refreshed.spec_version_id or ""))


@router.post("/runs/{run_id}/retry-judge")
async def retry_eval_run_judge(
    run_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    run = await db.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="EvalRun 不存在")

    if run.status in _ACTIVE_RUN_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"当前评测批次处于 {run.status!r} 状态，仅已完成（completed）的评测批次支持重试裁判。",
        )
    if run.status == "budget_stopped":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该评测已触发费用或 Token 熔断上限，无法直接重试裁判，请调高上限后重新发起评测",
        )
    if run.status in ("cancelled", "failed"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅支持对已完成（completed）的评测运行重试失败裁判，已取消或异常中止的部分评测请重新发起",
        )
    if run.status != "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"当前评测批次处于 {run.status!r} 状态，仅支持对已完成（completed）的评测运行重试失败裁判。",
        )

    active_run_id = await _get_active_eval_run_id(db)
    if active_run_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"当前已有正在运行的评测批次 ({active_run_id})，请等待其结束后再重试裁判。",
        )

    budget_agg = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(
                        func.coalesce(EvalTrialResult.candidate_cost_cny, Decimal("0"))
                        + func.coalesce(EvalTrialResult.judge_cost_cny, Decimal("0"))
                    ),
                    Decimal("0"),
                ).label("trials_cost_cny"),
                func.coalesce(
                    func.sum(
                        func.coalesce(EvalTrialResult.input_tokens, 0)
                        + func.coalesce(EvalTrialResult.output_tokens, 0)
                        + func.coalesce(EvalTrialResult.judge_input_tokens, 0)
                        + func.coalesce(EvalTrialResult.judge_output_tokens, 0)
                    ),
                    0,
                ).label("trials_tokens"),
            ).where(EvalTrialResult.eval_run_id == run.id)
        )
    ).one()
    run_cost_dec = (
        run.total_cost_cny if isinstance(run.total_cost_cny, Decimal) else Decimal(str(run.total_cost_cny or 0))
    )
    trials_cost_dec = (
        budget_agg.trials_cost_cny
        if isinstance(budget_agg.trials_cost_cny, Decimal)
        else Decimal(str(budget_agg.trials_cost_cny or 0))
    )
    existing_cost_cny = max(run_cost_dec, trials_cost_dec)
    existing_tokens = int(budget_agg.trials_tokens or 0)
    max_cost_cny = run.max_cost_cny if isinstance(run.max_cost_cny, Decimal) else Decimal(str(run.max_cost_cny or 0))
    max_total_tokens = int(run.max_total_tokens or 0)

    if max_cost_cny > 0 and existing_cost_cny >= max_cost_cny:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"该评测累计费用（¥{existing_cost_cny:.4f}）已达到或超过费用熔断上限（¥{max_cost_cny:.4f}），"
                "无法直接重试裁判，请调高上限后重新发起评测"
            ),
        )
    if max_total_tokens > 0 and existing_tokens >= max_total_tokens:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"该评测累计 Token（{existing_tokens}）已达到或超过 Token 熔断上限（{max_total_tokens}），"
                "无法直接重试裁判，请调高上限后重新发起评测"
            ),
        )

    retryable_count = int(
        (
            await db.scalar(
                select(func.count(EvalTrialResult.id)).where(
                    EvalTrialResult.eval_run_id == run.id,
                    EvalTrialResult.status == "completed",
                    EvalTrialResult.judge_status.in_(("error", "unknown")),
                )
            )
        )
        or 0
    )
    if retryable_count <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该评测批次没有处于 error/unknown 状态的裁判记录，无需重试。",
        )

    resolved = await resolve_effective_eval_settings(db)
    raw_judge_spec = (run.judge_model_spec or resolved.default_judge_model).strip()
    eff_judge_spec = _canonicalize_eval_llm_spec(raw_judge_spec, field_name="judge_model_spec")
    if not _model_has_credentials(eff_judge_spec, resolved):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"裁判模型 {eff_judge_spec!r} 对应的评测专用 API Key 未配置。",
        )

    prev_status = run.status
    prev_error = run.error_message
    prev_completed_at = run.completed_at
    prev_heartbeat_at = run.heartbeat_at
    prev_cancel_requested_at = run.cancel_requested_at

    now = datetime.now(UTC)
    try:
        claim_res = await db.execute(
            update(EvalRun)
            .where(
                EvalRun.id == run.id,
                EvalRun.status == "completed",
            )
            .values(
                status="queued",
                error_message=None,
                cancel_requested_at=None,
                completed_at=None,
                heartbeat_at=None,
                updated_at=now,
            )
        )
        if claim_res.rowcount == 0:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="该评测批次状态已变更或已被并发重试，请刷新后确认。",
            )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前已有正在运行的评测批次（单活约束冲突）。",
        ) from exc

    try:
        r_cli = get_redis()
        await r_cli.delete(
            eval_run_cancel_key(run.id),
            f"arq:job:eval_{run.id}",
            f"arq:in-progress:eval_{run.id}",
            f"arq:result:eval_{run.id}",
            f"arq:retry:eval_{run.id}",
        )
        pool = await get_arq_pool()
        job = await pool.enqueue_job("job_run_eval", run.id, True, _job_id=f"eval_{run.id}")
        if job is None:
            raise RuntimeError("ARQ job deduplicated / not enqueued")
    except Exception as exc:
        restored = await db.execute(
            update(EvalRun)
            .where(EvalRun.id == run.id, EvalRun.status == "queued", EvalRun.updated_at == now)
            .values(
                status=prev_status,
                error_message=prev_error,
                completed_at=prev_completed_at,
                heartbeat_at=prev_heartbeat_at,
                cancel_requested_at=prev_cancel_requested_at,
                updated_at=datetime.now(UTC),
            )
        )
        await db.commit()
        if restored.rowcount:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="评测任务队列暂不可用（Redis/ARQ 入队失败），已恢复批次原状态，请稍后重试。",
            ) from exc

    refreshed = await db.scalar(select(EvalRun).where(EvalRun.id == run.id).execution_options(populate_existing=True))
    if refreshed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="EvalRun 不存在")
    tags_map = await _load_version_tags_map(db, [refreshed.spec_version_id])
    return _serialize_eval_run(refreshed, spec_version_tag=tags_map.get(refreshed.spec_version_id or ""))


@router.get("/runs/{run_id}/cases/{case_key}/trials")
async def list_case_trials_for_run(
    run_id: str,
    case_key: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    run = await db.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="EvalRun 不存在")

    trials = list(
        (
            await db.scalars(
                select(EvalTrialResult)
                .where(
                    EvalTrialResult.eval_run_id == run_id,
                    EvalTrialResult.case_key_snapshot == case_key,
                )
                .order_by(EvalTrialResult.trial_index.asc(), EvalTrialResult.created_at.asc())
            )
        ).all()
    )
    reviews = list(
        (
            await db.scalars(
                select(EvalHumanReview)
                .where(
                    EvalHumanReview.case_key == case_key,
                    or_(
                        EvalHumanReview.candidate_run_id == run_id,
                        EvalHumanReview.baseline_run_id == run_id,
                    ),
                )
                .order_by(EvalHumanReview.updated_at.desc(), EvalHumanReview.created_at.desc())
            )
        ).all()
    )
    frozen = await frozen_cases(db, run)
    case_row = (
        frozen.get(case_key)
        if frozen is not None
        else await db.scalar(select(EvalCase).where(EvalCase.case_key == case_key).limit(1))
    )
    serialized_case = _serialize_eval_case(case_row) if case_row is not None else None

    return {
        "run_id": run_id,
        "case_key": case_key,
        "case": serialized_case,
        "case_meta": serialized_case,
        "trials": [_serialize_trial_result(t) for t in trials],
        "reviews": [_serialize_human_review(r) for r in reviews],
    }


@router.post("/reviews")
async def upsert_human_review(
    body: EvalHumanReviewRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    clean_base = (body.baseline_run_id or "").strip() or None
    clean_cand = (body.candidate_run_id or "").strip() or None
    clean_key = body.case_key.strip()
    if not clean_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="case_key 不能为空",
        )

    baseline = await db.get(EvalRun, clean_base) if clean_base else None
    candidate = await db.get(EvalRun, clean_cand) if clean_cand else None
    if clean_base is not None and baseline is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"基线 EvalRun ({clean_base}) 不存在",
        )
    if clean_cand is not None and candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"候选 EvalRun ({clean_cand}) 不存在",
        )

    for run, trial_id in ((baseline, body.left_trial_id), (candidate, body.right_trial_id)):
        if not await review_matches_run(db, run, clean_key, (trial_id or "").strip() or None):
            raise HTTPException(422, "人工复核的用例或试验与所选批次不一致，请重新加载")
    stmt = select(EvalHumanReview).where(
        EvalHumanReview.case_key == clean_key,
        EvalHumanReview.reviewer_user_id == admin.id,
        (
            EvalHumanReview.baseline_run_id == clean_base
            if clean_base is not None
            else EvalHumanReview.baseline_run_id.is_(None)
        ),
        (
            EvalHumanReview.candidate_run_id == clean_cand
            if clean_cand is not None
            else EvalHumanReview.candidate_run_id.is_(None)
        ),
    )
    existing = await db.scalar(stmt.limit(1))
    if existing is not None:
        existing.verdict = body.verdict
        existing.human_score = body.human_score
        existing.notes = body.notes
        existing.left_trial_id = (body.left_trial_id or "").strip() or None
        existing.right_trial_id = (body.right_trial_id or "").strip() or None
        rev = existing
    else:
        rev = EvalHumanReview(
            case_key=clean_key,
            baseline_run_id=clean_base,
            candidate_run_id=clean_cand,
            left_trial_id=(body.left_trial_id or "").strip() or None,
            right_trial_id=(body.right_trial_id or "").strip() or None,
            verdict=body.verdict,
            human_score=body.human_score,
            notes=body.notes,
            reviewer_user_id=admin.id,
        )
        db.add(rev)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="人工复核记录保存失败（引用约束或唯一约束冲突）",
        ) from exc
    await db.refresh(rev)
    return _serialize_human_review(rev)
