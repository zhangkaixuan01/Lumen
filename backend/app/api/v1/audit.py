"""Usage & cost audit query, analytics summary, filter facets, and CSV export API.

Implements strict 3-scope RBAC:
- `personal`: authenticated user's own invocation logs (`can_view_client_ip=True`).
- `team`: team-wide logs strictly for Team Owners (`can_view_client_ip=False` always).
- `global`: platform-wide logs strictly for Super Admins (`User.is_admin=True`, `can_view_client_ip=True`).
"""

from __future__ import annotations

import csv
import io
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import String, and_, case, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.database import get_db, get_session_factory
from app.core.security import (
    bearer_scheme,
    decode_access_token_payload,
    get_current_user,
    verify_token_password_fingerprint,
)
from app.models.audit import UsageAuditLog
from app.models.evals import AgentSpecVersion, EvalCase
from app.models.team import Team, TeamMember
from app.models.user import User

router = APIRouter(prefix="/audit", tags=["audit"])

AuditScope = Literal["personal", "team", "global"]
CostBasisFilter = Literal["pending", "unknown", "estimated", "exact_usage", "zero"]

_CN_TZ = timezone(timedelta(hours=8))
_TREND_BUCKETS: tuple[str, ...] = ("llm", "image", "video", "audio", "other")
_CSV_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\n")
_EXPORT_MAX_ROWS = 10_000
_EXPORT_CHUNK_ROWS = 200
_RANKING_LIMIT = 15
_RELATED_LOGS_LIMIT = 30
_FACET_SMALL_LIMIT = 200
_FACET_ENTITY_LIMIT = 500

_AUDIT_LIST_LOAD_ONLY = load_only(
    UsageAuditLog.id,
    UsageAuditLog.status,
    UsageAuditLog.user_id,
    UsageAuditLog.username_snapshot,
    UsageAuditLog.client_ip,
    UsageAuditLog.space_type,
    UsageAuditLog.team_id,
    UsageAuditLog.team_name_snapshot,
    UsageAuditLog.folder_id,
    UsageAuditLog.folder_name_snapshot,
    UsageAuditLog.canvas_id,
    UsageAuditLog.canvas_title_snapshot,
    UsageAuditLog.node_id,
    UsageAuditLog.node_title_snapshot,
    UsageAuditLog.run_id,
    UsageAuditLog.category,
    UsageAuditLog.action,
    UsageAuditLog.provider,
    UsageAuditLog.model_id,
    UsageAuditLog.vendor_task_id,
    UsageAuditLog.vendor_request_id,
    UsageAuditLog.parent_vendor_task_id,
    UsageAuditLog.input_summary,
    UsageAuditLog.params,
    UsageAuditLog.output_summary,
    UsageAuditLog.error_code,
    UsageAuditLog.error_message,
    UsageAuditLog.key_source,
    UsageAuditLog.input_tokens,
    UsageAuditLog.cache_read_tokens,
    UsageAuditLog.output_tokens,
    UsageAuditLog.reasoning_tokens,
    UsageAuditLog.billing_tokens,
    UsageAuditLog.media_count,
    UsageAuditLog.duration_sec,
    UsageAuditLog.cost_cny,
    UsageAuditLog.cost_basis,
    UsageAuditLog.started_at,
    UsageAuditLog.completed_at,
    UsageAuditLog.created_at,
    UsageAuditLog.latency_ms,
    UsageAuditLog.first_token_ms,
)


@dataclass(frozen=True)
class _ResolvedAuditScope:
    scope: AuditScope
    effective_team_id: str | None
    can_view_client_ip: bool
    owned_teams: list[Team]


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_utc(dt: datetime | None) -> str | None:
    utc_dt = _ensure_utc(dt)
    return utc_dt.isoformat() if utc_dt is not None else None


def _parse_iso_datetime(raw: str | None, *, is_end: bool = False) -> datetime | None:
    if raw is None:
        return None
    clean = raw.strip()
    if not clean:
        return None
    if len(clean) == 10 and clean[4] == "-" and clean[7] == "-":
        try:
            d = date.fromisoformat(clean)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"无效的日期格式: {clean}",
            ) from exc
        if is_end:
            return datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=_CN_TZ).astimezone(UTC)
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=_CN_TZ).astimezone(UTC)
    try:
        parsed = datetime.fromisoformat(clean)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"无效的时间格式: {clean}",
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _to_decimal(val: Any) -> Decimal:
    if val is None:
        return Decimal("0")
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal("0")


def _dialect_name(db: AsyncSession) -> str:
    bind = db.bind
    if bind is None:
        try:
            bind = db.get_bind()
        except Exception:
            bind = None
    return str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()


@asynccontextmanager
async def _short_lived_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Open and close a DB session before returning streaming responses (zero pool hold)."""
    override = request.app.dependency_overrides.get(get_db)
    if override is not None:
        gen = override()
        session = await anext(gen)
        try:
            yield session
        finally:
            await gen.aclose()
    else:
        async with get_session_factory()() as session:
            yield session


def _safe_csv_cell(val: Any) -> str:
    if val is None:
        return ""
    text = str(val)
    if not text:
        return ""
    stripped = text.lstrip(" \t\r\n")
    if text[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


async def _get_owned_teams(db: AsyncSession, user_id: str) -> list[Team]:
    owner_member_tids = select(TeamMember.team_id).where(
        TeamMember.user_id == user_id,
        TeamMember.role == "owner",
    )
    stmt = (
        select(Team)
        .where(or_(Team.owner_id == user_id, Team.id.in_(owner_member_tids)))
        .order_by(Team.is_default.desc(), Team.created_at.asc(), Team.id.asc())
    )
    return list((await db.scalars(stmt)).all())


async def _resolve_scope(
    db: AsyncSession,
    current_user: User,
    scope: AuditScope,
    team_id: str | None,
) -> _ResolvedAuditScope:
    owned_teams = await _get_owned_teams(db, current_user.id)
    clean_tid = (team_id or "").strip() or None

    if scope == "personal":
        return _ResolvedAuditScope(
            scope="personal",
            effective_team_id=None,
            can_view_client_ip=True,
            owned_teams=owned_teams,
        )

    if scope == "team":
        owned_ids = {t.id for t in owned_teams}
        if clean_tid:
            if clean_tid not in owned_ids:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅团队所有者可查看该团队的审计数据",
                )
            eff_tid = clean_tid
        else:
            if not owned_teams:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="您当前未拥有任何团队，无法查看团队审计数据",
                )
            eff_tid = owned_teams[0].id
        return _ResolvedAuditScope(
            scope="team",
            effective_team_id=eff_tid,
            can_view_client_ip=False,
            owned_teams=owned_teams,
        )

    # scope == "global"
    if not bool(getattr(current_user, "is_admin", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅超级管理员可查看全站审计数据",
        )
    return _ResolvedAuditScope(
        scope="global",
        effective_team_id=clean_tid,
        can_view_client_ip=True,
        owned_teams=owned_teams,
    )


def _apply_multi_or_single(col: Any, raw: str | None, *, lower: bool = True) -> Any | None:
    if raw is None:
        return None
    parts = [p.strip().lower() if lower else p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return None
    if len(parts) == 1:
        return col == parts[0]
    return col.in_(parts)


def _build_filter_conditions(
    *,
    resolved: _ResolvedAuditScope,
    current_user: User,
    start_at: str | None = None,
    end_at: str | None = None,
    category: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    status_filter: str | None = None,
    cost_basis: CostBasisFilter | None = None,
    key_source: str | None = None,
    folder_id: str | None = None,
    canvas_id: str | None = None,
    run_id: str | None = None,
    target_user_id: str | None = None,
    client_ip: str | None = None,
    q: str | None = None,
) -> list[Any]:
    conditions: list[Any] = []

    if resolved.scope == "personal":
        conditions.append(UsageAuditLog.user_id == current_user.id)
    elif resolved.scope == "team":
        conditions.append(UsageAuditLog.space_type == "team")
        conditions.append(UsageAuditLog.team_id == resolved.effective_team_id)
    elif resolved.effective_team_id:
        conditions.append(UsageAuditLog.team_id == resolved.effective_team_id)

    start_dt = _parse_iso_datetime(start_at, is_end=False)
    if start_dt is not None:
        conditions.append(UsageAuditLog.started_at >= start_dt)

    end_dt = _parse_iso_datetime(end_at, is_end=True)
    if end_dt is not None:
        conditions.append(UsageAuditLog.started_at <= end_dt)

    cat_cond = _apply_multi_or_single(UsageAuditLog.category, category, lower=True)
    if cat_cond is not None:
        conditions.append(cat_cond)

    prov_cond = _apply_multi_or_single(UsageAuditLog.provider, provider, lower=True)
    if prov_cond is not None:
        conditions.append(prov_cond)

    clean_model = (model_id or "").strip()
    if clean_model:
        conditions.append(UsageAuditLog.model_id == clean_model)

    status_cond = _apply_multi_or_single(UsageAuditLog.status, status_filter, lower=True)
    if status_cond is not None:
        conditions.append(status_cond)

    if cost_basis == "pending":
        conditions.append(UsageAuditLog.status == "running")
    elif cost_basis:
        conditions.append(UsageAuditLog.cost_basis == cost_basis)
        # A reopened paid poll may already carry a metered charge. Such
        # amounts appear in the exact/estimated KPI, not as zero or unknown.
        if cost_basis in ("zero", "unknown"):
            conditions.append(UsageAuditLog.status != "running")

    clean_key_src = (key_source or "").strip().lower()
    if clean_key_src:
        conditions.append(UsageAuditLog.key_source == clean_key_src)

    clean_folder = (folder_id or "").strip()
    if clean_folder:
        conditions.append(UsageAuditLog.folder_id == clean_folder)

    clean_canvas = (canvas_id or "").strip()
    if clean_canvas:
        conditions.append(UsageAuditLog.canvas_id == clean_canvas)

    if run_id and run_id.strip():
        conditions.append(UsageAuditLog.run_id == run_id.strip())

    # Personal scope ignores `target_user_id`
    clean_target_uid = (target_user_id or "").strip()
    if clean_target_uid and resolved.scope != "personal":
        conditions.append(UsageAuditLog.user_id == clean_target_uid)

    # Team scope ignores `client_ip` (`can_view_client_ip == False`)
    clean_ip = (client_ip or "").strip()
    if clean_ip and resolved.can_view_client_ip:
        conditions.append(UsageAuditLog.client_ip == clean_ip)

    clean_q = (q or "").strip()
    if clean_q:
        pattern = f"%{_escape_like(clean_q)}%"
        conditions.append(
            or_(
                UsageAuditLog.id.ilike(pattern, escape="\\"),
                UsageAuditLog.vendor_task_id.ilike(pattern, escape="\\"),
                UsageAuditLog.vendor_request_id.ilike(pattern, escape="\\"),
                UsageAuditLog.parent_vendor_task_id.ilike(pattern, escape="\\"),
                UsageAuditLog.input_summary.ilike(pattern, escape="\\"),
                UsageAuditLog.canvas_title_snapshot.ilike(pattern, escape="\\"),
                UsageAuditLog.folder_name_snapshot.ilike(pattern, escape="\\"),
                UsageAuditLog.node_title_snapshot.ilike(pattern, escape="\\"),
                UsageAuditLog.model_id.ilike(pattern, escape="\\"),
                UsageAuditLog.username_snapshot.ilike(pattern, escape="\\"),
            )
        )

    return conditions


def _serialize_log_item(row: UsageAuditLog, *, can_view_client_ip: bool) -> dict[str, Any]:
    return {
        "id": row.id,
        "status": row.status,
        "user_id": row.user_id,
        "username": row.username_snapshot,
        "client_ip": row.client_ip if can_view_client_ip else None,
        "space_type": row.space_type,
        "team_id": row.team_id,
        "team_name": row.team_name_snapshot,
        "folder_id": row.folder_id,
        "folder_name": row.folder_name_snapshot,
        "canvas_id": row.canvas_id,
        "canvas_title": row.canvas_title_snapshot,
        "node_id": row.node_id,
        "node_title": row.node_title_snapshot,
        "run_id": row.run_id,
        "category": row.category,
        "action": row.action,
        "provider": row.provider,
        "model_id": row.model_id,
        "vendor_task_id": row.vendor_task_id,
        "vendor_request_id": row.vendor_request_id,
        "parent_vendor_task_id": row.parent_vendor_task_id,
        "input_summary": row.input_summary,
        "params": row.params if isinstance(row.params, dict) else {},
        "output_summary": row.output_summary,
        "error_code": row.error_code,
        "error_message": row.error_message,
        "key_source": row.key_source,
        "input_tokens": int(row.input_tokens or 0),
        "cache_read_tokens": int(row.cache_read_tokens or 0),
        "output_tokens": int(row.output_tokens or 0),
        "reasoning_tokens": int(row.reasoning_tokens or 0),
        "billing_tokens": int(row.billing_tokens or 0),
        "media_count": int(row.media_count or 0),
        "duration_sec": float(row.duration_sec) if row.duration_sec is not None else None,
        "cost_cny": round(float(_to_decimal(row.cost_cny)), 6),
        "cost_basis": row.cost_basis,
        "started_at": _iso_utc(row.started_at),
        "completed_at": _iso_utc(row.completed_at),
        "created_at": _iso_utc(row.created_at),
        "latency_ms": row.latency_ms,
        "first_token_ms": row.first_token_ms,
    }


@router.get("/summary")
async def get_audit_summary(
    scope: AuditScope = Query("personal"),
    team_id: str | None = Query(None),
    start_at: str | None = Query(None),
    end_at: str | None = Query(None),
    category: str | None = Query(None),
    provider: str | None = Query(None),
    model_id: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    cost_basis: CostBasisFilter | None = None,
    key_source: str | None = Query(None),
    folder_id: str | None = Query(None),
    canvas_id: str | None = Query(None),
    run_id: str | None = Query(None, max_length=128),
    target_user_id: str | None = Query(None),
    client_ip: str | None = Query(None),
    q: str | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return KPIs, UTC+8 daily cost/call trend by category bucket, and top rankings."""
    resolved = await _resolve_scope(db, current_user, scope, team_id)
    conditions = _build_filter_conditions(
        resolved=resolved,
        current_user=current_user,
        start_at=start_at,
        end_at=end_at,
        category=category,
        provider=provider,
        model_id=model_id,
        status_filter=status_filter,
        cost_basis=cost_basis,
        key_source=key_source,
        folder_id=folder_id,
        canvas_id=canvas_id,
        run_id=run_id,
        target_user_id=target_user_id,
        client_ip=client_ip,
        q=q,
    )

    zero_dec = literal(Decimal("0"))
    status_low = func.lower(func.coalesce(UsageAuditLog.status, ""))
    key_src_low = func.lower(func.coalesce(UsageAuditLog.key_source, "platform"))
    basis_low = func.lower(func.coalesce(UsageAuditLog.cost_basis, "zero"))
    cat_low = func.lower(func.coalesce(UsageAuditLog.category, ""))

    # An unknown charge belongs to its actual group. Keep a known zero in
    # another group distinguishable without further round trips.
    unsettled = (status_low == "running") | basis_low.in_(("pending", "unknown"))
    unsettled_count = func.count(case((unsettled, 1))).label("unsettled_calls")

    # Query 1: KPI aggregate (pure SQL — zero full-table Python hydration)
    kpi_stmt = select(
        func.count(UsageAuditLog.id).label("total_calls"),
        func.count(case((unsettled & (key_src_low == "byok"), 1))).label("byok_unsettled"),
        func.count(case((unsettled & (key_src_low != "byok"), 1))).label("platform_unsettled"),
        func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec).label("total_cost_cny"),
        func.coalesce(
            func.sum(case((key_src_low == "byok", UsageAuditLog.cost_cny), else_=zero_dec)),
            zero_dec,
        ).label("byok_cost_cny"),
        func.coalesce(
            func.sum(case((key_src_low != "byok", UsageAuditLog.cost_cny), else_=zero_dec)),
            zero_dec,
        ).label("platform_cost_cny"),
        func.coalesce(
            func.sum(case((basis_low == "exact_usage", UsageAuditLog.cost_cny), else_=zero_dec)),
            zero_dec,
        ).label("exact_cost_cny"),
        func.coalesce(
            func.sum(case((basis_low == "estimated", UsageAuditLog.cost_cny), else_=zero_dec)),
            zero_dec,
        ).label("estimated_cost_cny"),
        func.coalesce(func.sum(case((status_low == "success", 1), else_=0)), 0).label("success_calls"),
        func.coalesce(func.sum(case((status_low == "failed", 1), else_=0)), 0).label("failed_calls"),
        func.coalesce(func.sum(case((status_low == "cancelled", 1), else_=0)), 0).label("cancelled_calls"),
        func.coalesce(func.sum(case((status_low == "running", 1), else_=0)), 0).label("running_calls"),
        func.count(case(((status_low != "running") & (basis_low == "unknown"), 1))).label("unknown_cost_calls"),
        func.max(
            case(((status_low != "running") & basis_low.in_(("estimated", "exact_usage")), UsageAuditLog.completed_at))
        ).label("last_settled_at"),
        func.coalesce(func.sum(UsageAuditLog.input_tokens), 0).label("total_input_tokens"),
        func.coalesce(func.sum(UsageAuditLog.cache_read_tokens), 0).label("total_cache_read_tokens"),
        func.coalesce(func.sum(UsageAuditLog.output_tokens), 0).label("total_output_tokens"),
        func.coalesce(func.sum(UsageAuditLog.billing_tokens), 0).label("total_billing_tokens"),
        func.coalesce(func.sum(case((cat_low == "image", UsageAuditLog.media_count), else_=0)), 0).label("image_count"),
        func.coalesce(func.sum(case((cat_low == "video", UsageAuditLog.media_count), else_=0)), 0).label("video_count"),
        func.coalesce(
            func.sum(
                case(
                    (cat_low == "video", func.coalesce(UsageAuditLog.duration_sec, 0.0)),
                    else_=0.0,
                )
            ),
            0.0,
        ).label("video_duration_sec"),
        func.coalesce(
            func.sum(case((cat_low.in_(("audio", "asr")), UsageAuditLog.media_count), else_=0)),
            0,
        ).label("audio_count"),
        func.coalesce(
            func.sum(
                case(
                    (
                        cat_low.in_(("audio", "asr")),
                        func.coalesce(UsageAuditLog.duration_sec, 0.0),
                    ),
                    else_=0.0,
                )
            ),
            0.0,
        ).label("audio_duration_sec"),
        func.avg(UsageAuditLog.latency_ms).label("avg_latency_ms"),
    ).where(*conditions)
    kpi_row = (await db.execute(kpi_stmt)).one()

    total_calls = int(kpi_row.total_calls or 0)
    total_cost = _to_decimal(kpi_row.total_cost_cny)
    platform_cost = _to_decimal(kpi_row.platform_cost_cny)
    byok_cost = _to_decimal(kpi_row.byok_cost_cny)
    exact_cost = _to_decimal(kpi_row.exact_cost_cny)
    estimated_cost = _to_decimal(kpi_row.estimated_cost_cny)
    success_calls = int(kpi_row.success_calls or 0)
    failed_calls = int(kpi_row.failed_calls or 0)
    cancelled_calls = int(kpi_row.cancelled_calls or 0)
    running_calls = int(kpi_row.running_calls or 0)
    total_input_tokens = int(kpi_row.total_input_tokens or 0)
    total_cache_read_tokens = int(kpi_row.total_cache_read_tokens or 0)
    total_output_tokens = int(kpi_row.total_output_tokens or 0)
    total_billing_tokens = int(kpi_row.total_billing_tokens or 0)
    image_count = int(kpi_row.image_count or 0)
    video_count = int(kpi_row.video_count or 0)
    video_duration_sec = float(kpi_row.video_duration_sec or 0.0)
    audio_count = int(kpi_row.audio_count or 0)
    audio_duration_sec = float(kpi_row.audio_duration_sec or 0.0)
    avg_latency_ms = int(round(float(kpi_row.avg_latency_ms))) if kpi_row.avg_latency_ms is not None else 0

    # Success rate is computed over terminal non-cancelled outcomes (`success + failed`) so
    # user-cancelled runs and still-running jobs do not distort reliability metrics.
    outcome_calls = success_calls + failed_calls
    success_rate = round(success_calls / outcome_calls, 4) if outcome_calls > 0 else 0.0
    cache_hit_rate = round(min(1.0, total_cache_read_tokens / total_input_tokens), 4) if total_input_tokens > 0 else 0.0

    # Query 2: Daily trend grouped in Asia/Shanghai (UTC+8) by category bucket
    if _dialect_name(db) == "postgresql":
        day_expr = func.to_char(
            func.timezone("Asia/Shanghai", UsageAuditLog.started_at),
            "YYYY-MM-DD",
        )
    else:
        day_expr = func.strftime(
            "%Y-%m-%d",
            func.datetime(UsageAuditLog.started_at, "+8 hours"),
        )
    bucket_expr = case(
        (cat_low.in_(("agent_chat", "text_gen", "vlm", "polish")), "llm"),
        (cat_low == "image", "image"),
        (cat_low == "video", "video"),
        (cat_low.in_(("audio", "asr")), "audio"),
        else_="other",
    )
    trend_stmt = (
        select(
            day_expr.label("day_key"),
            bucket_expr.label("bucket"),
            func.count(UsageAuditLog.id).label("calls"),
            func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec).label("cost_cny"),
            unsettled_count,
        )
        .where(*conditions, UsageAuditLog.started_at.is_not(None))
        .group_by(day_expr, bucket_expr)
        .order_by(day_expr.asc())
    )
    trend_rows = (await db.execute(trend_stmt)).all()
    daily_map: dict[str, dict[str, Any]] = {}
    for day_key_raw, bucket_raw, b_calls, b_cost, unsettled_calls in trend_rows:
        if not day_key_raw:
            continue
        day_key = str(day_key_raw)
        day_entry = daily_map.get(day_key)
        if day_entry is None:
            day_entry = {
                "date": day_key,
                "total_cost": Decimal("0"),
                "total_calls": 0,
                "unsettled_calls": 0,
                "buckets": {b: {"cost": Decimal("0"), "calls": 0} for b in _TREND_BUCKETS},
            }
            daily_map[day_key] = day_entry
        b_dec = _to_decimal(b_cost)
        b_cnt = int(b_calls or 0)
        bkt = str(bucket_raw) if str(bucket_raw) in _TREND_BUCKETS else "other"
        day_entry["total_cost"] += b_dec
        day_entry["total_calls"] += b_cnt
        day_entry["unsettled_calls"] += unsettled_calls
        day_entry["buckets"][bkt]["cost"] += b_dec
        day_entry["buckets"][bkt]["calls"] += b_cnt

    daily_trend = [
        {
            "date": day_key,
            "total_cost_cny": round(float(entry["total_cost"]), 6),
            "total_calls": entry["total_calls"],
            "unsettled_calls": entry["unsettled_calls"],
            "by_category": {
                b: {
                    "cost_cny": round(float(entry["buckets"][b]["cost"]), 6),
                    "calls": entry["buckets"][b]["calls"],
                }
                for b in _TREND_BUCKETS
            },
        }
        for day_key, entry in sorted(daily_map.items(), key=lambda kv: kv[0])
    ]

    # Query 3: Breakdown by category
    cat_cost_sum = func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec)
    cat_calls_cnt = func.count(UsageAuditLog.id)
    cat_stmt = (
        select(
            cat_low.label("category"),
            cat_calls_cnt.label("calls"),
            cat_cost_sum.label("cost_cny"),
            unsettled_count,
        )
        .where(*conditions)
        .group_by(cat_low)
        .order_by(cat_cost_sum.desc(), cat_calls_cnt.desc(), cat_low.asc())
    )
    cat_rows = (await db.execute(cat_stmt)).all()
    by_category = [
        {
            "key": str(c_name or "other"),
            "label": str(c_name or "other"),
            "calls": int(c_calls or 0),
            "unsettled_calls": unsettled_calls,
            "cost_cny": round(float(_to_decimal(c_cost)), 6),
        }
        for c_name, c_calls, c_cost, unsettled_calls in cat_rows
    ]

    # Query 4: Top models by cost desc
    prov_expr = func.coalesce(func.nullif(func.trim(UsageAuditLog.provider), ""), "unknown")
    mid_expr = func.coalesce(func.nullif(func.trim(UsageAuditLog.model_id), ""), "unknown")
    model_cost_sum = func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec)
    model_calls_cnt = func.count(UsageAuditLog.id)
    model_stmt = (
        select(
            prov_expr.label("provider"),
            mid_expr.label("model_id"),
            model_calls_cnt.label("calls"),
            model_cost_sum.label("cost_cny"),
            unsettled_count,
        )
        .where(*conditions)
        .group_by(prov_expr, mid_expr)
        .order_by(model_cost_sum.desc(), model_calls_cnt.desc(), prov_expr.asc(), mid_expr.asc())
        .limit(_RANKING_LIMIT)
    )
    model_rows = (await db.execute(model_stmt)).all()
    by_model = [
        {
            "key": f"{prov_s}:{mid_s}" if prov_s else mid_s,
            "label": str(mid_s),
            "provider": str(prov_s),
            "calls": int(m_calls or 0),
            "unsettled_calls": unsettled_calls,
            "cost_cny": round(float(_to_decimal(m_cost)), 6),
        }
        for prov_s, mid_s, m_calls, m_cost, unsettled_calls in model_rows
    ]

    # Query 5: Top canvases by cost desc — include deleted canvases grouped by snapshot label & folder
    trimmed_canvas_snap = func.nullif(func.trim(func.coalesce(UsageAuditLog.canvas_title_snapshot, "")), "")
    trimmed_folder_snap = func.nullif(func.trim(func.coalesce(UsageAuditLog.folder_name_snapshot, "")), "")
    deleted_canvas_label = case(
        (UsageAuditLog.canvas_id.is_(None), func.coalesce(trimmed_canvas_snap, "已删除画布")),
        else_=cast(None, String),
    )
    deleted_folder_id_key = case(
        (UsageAuditLog.canvas_id.is_(None), UsageAuditLog.folder_id),
        else_=cast(None, String),
    )
    deleted_folder_name_key = case(
        (UsageAuditLog.canvas_id.is_(None), trimmed_folder_snap),
        else_=cast(None, String),
    )
    canvas_cost_sum = func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec)
    canvas_calls_cnt = func.count(UsageAuditLog.id)
    canvas_stmt = (
        select(
            UsageAuditLog.canvas_id.label("canvas_id"),
            deleted_canvas_label.label("deleted_label"),
            func.max(UsageAuditLog.canvas_title_snapshot).label("title_snap"),
            func.max(UsageAuditLog.folder_name_snapshot).label("folder_snap"),
            canvas_calls_cnt.label("calls"),
            canvas_cost_sum.label("cost_cny"),
            unsettled_count,
        )
        .where(
            *conditions,
            or_(UsageAuditLog.canvas_id.is_not(None), trimmed_canvas_snap.is_not(None)),
        )
        .group_by(
            UsageAuditLog.canvas_id,
            deleted_canvas_label,
            deleted_folder_id_key,
            deleted_folder_name_key,
        )
        .order_by(
            canvas_cost_sum.desc(),
            canvas_calls_cnt.desc(),
            func.coalesce(UsageAuditLog.canvas_id, deleted_canvas_label).asc(),
            func.coalesce(deleted_folder_name_key, "").asc(),
            func.coalesce(deleted_folder_id_key, "").asc(),
        )
        .limit(_RANKING_LIMIT)
    )
    canvas_rows = (await db.execute(canvas_stmt)).all()
    by_canvas: list[dict[str, Any]] = []
    for c_id, del_lbl, title_snap, folder_snap, c_calls, c_cost, unsettled_calls in canvas_rows:
        if c_id:
            by_canvas.append(
                {
                    "key": c_id,
                    "canvas_id": c_id,
                    "label": title_snap or c_id,
                    "folder_name": folder_snap,
                    "is_deleted": False,
                    "calls": int(c_calls or 0),
                    "unsettled_calls": unsettled_calls,
                    "cost_cny": round(float(_to_decimal(c_cost)), 6),
                }
            )
        else:
            snap_name = str(del_lbl or title_snap or "已删除画布")
            by_canvas.append(
                {
                    "key": None,
                    "canvas_id": None,
                    "label": f"{snap_name} (已删除)",
                    "folder_name": folder_snap,
                    "is_deleted": True,
                    "calls": int(c_calls or 0),
                    "unsettled_calls": unsettled_calls,
                    "cost_cny": round(float(_to_decimal(c_cost)), 6),
                }
            )

    # Query 6: Top users by cost desc (team & global scopes only — include deleted user snapshots)
    by_user: list[dict[str, Any]] = []
    if resolved.scope in ("team", "global"):
        trimmed_user_snap = func.nullif(func.trim(func.coalesce(UsageAuditLog.username_snapshot, "")), "")
        deleted_user_label = case(
            (UsageAuditLog.user_id.is_(None), func.coalesce(trimmed_user_snap, "已删除用户")),
            else_=cast(None, String),
        )
        user_cost_sum = func.coalesce(func.sum(UsageAuditLog.cost_cny), zero_dec)
        user_calls_cnt = func.count(UsageAuditLog.id)
        user_stmt = (
            select(
                UsageAuditLog.user_id.label("user_id"),
                deleted_user_label.label("deleted_label"),
                func.max(UsageAuditLog.username_snapshot).label("uname_snap"),
                user_calls_cnt.label("calls"),
                user_cost_sum.label("cost_cny"),
                unsettled_count,
            )
            .where(
                *conditions,
                or_(UsageAuditLog.user_id.is_not(None), trimmed_user_snap.is_not(None)),
            )
            .group_by(UsageAuditLog.user_id, deleted_user_label)
            .order_by(
                user_cost_sum.desc(),
                user_calls_cnt.desc(),
                func.coalesce(UsageAuditLog.user_id, deleted_user_label).asc(),
            )
            .limit(_RANKING_LIMIT)
        )
        user_rows = (await db.execute(user_stmt)).all()
        for u_id, del_ulbl, uname_snap, u_calls, u_cost, unsettled_calls in user_rows:
            if u_id:
                by_user.append(
                    {
                        "key": u_id,
                        "user_id": u_id,
                        "label": uname_snap or u_id,
                        "is_deleted": False,
                        "calls": int(u_calls or 0),
                        "unsettled_calls": unsettled_calls,
                        "cost_cny": round(float(_to_decimal(u_cost)), 6),
                    }
                )
            else:
                snap_uname = str(del_ulbl or uname_snap or "已删除用户")
                by_user.append(
                    {
                        "key": None,
                        "user_id": None,
                        "label": f"{snap_uname} (已删除)",
                        "is_deleted": True,
                        "calls": int(u_calls or 0),
                        "unsettled_calls": unsettled_calls,
                        "cost_cny": round(float(_to_decimal(u_cost)), 6),
                    }
                )

    return {
        "scope": resolved.scope,
        "team_id": resolved.effective_team_id,
        "can_view_client_ip": resolved.can_view_client_ip,
        "kpi": {
            "total_cost_cny": round(float(total_cost), 6),
            "platform_cost_cny": round(float(platform_cost), 6),
            "byok_cost_cny": round(float(byok_cost), 6),
            "byok_unsettled": kpi_row.byok_unsettled,
            "platform_unsettled": kpi_row.platform_unsettled,
            "exact_cost_cny": round(float(exact_cost), 6),
            "estimated_cost_cny": round(float(estimated_cost), 6),
            "total_calls": total_calls,
            "success_calls": success_calls,
            "failed_calls": failed_calls,
            "cancelled_calls": cancelled_calls,
            "running_calls": running_calls,
            "unknown_cost_calls": int(kpi_row.unknown_cost_calls or 0),
            "last_settled_at": _iso_utc(kpi_row.last_settled_at),
            "success_rate": success_rate,
            "total_input_tokens": total_input_tokens,
            "total_cache_read_tokens": total_cache_read_tokens,
            "total_output_tokens": total_output_tokens,
            "cache_hit_rate": cache_hit_rate,
            "total_billing_tokens": total_billing_tokens,
            "image_count": image_count,
            "video_count": video_count,
            "video_duration_sec": round(video_duration_sec, 2),
            "audio_count": audio_count,
            "audio_duration_sec": round(audio_duration_sec, 2),
            "avg_latency_ms": avg_latency_ms,
        },
        "daily_trend": daily_trend,
        "rankings": {
            "by_category": by_category,
            "by_model": by_model,
            "by_canvas": by_canvas,
            "by_user": by_user,
        },
    }


@router.get("/logs")
async def list_audit_logs(
    scope: AuditScope = Query("personal"),
    team_id: str | None = Query(None),
    start_at: str | None = Query(None),
    end_at: str | None = Query(None),
    category: str | None = Query(None),
    provider: str | None = Query(None),
    model_id: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    cost_basis: CostBasisFilter | None = None,
    key_source: str | None = Query(None),
    folder_id: str | None = Query(None),
    canvas_id: str | None = Query(None),
    run_id: str | None = Query(None, max_length=128),
    target_user_id: str | None = Query(None),
    client_ip: str | None = Query(None),
    q: str | None = Query(None),
    page: int = Query(1, ge=1, le=10000),
    page_size: int = Query(25, ge=1, le=100),
    before_started_at: str | None = Query(None),
    before_id: str | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return paginated usage audit logs ordered by `started_at DESC, id DESC` (supports keyset cursor)."""
    resolved = await _resolve_scope(db, current_user, scope, team_id)
    conditions = _build_filter_conditions(
        resolved=resolved,
        current_user=current_user,
        start_at=start_at,
        end_at=end_at,
        category=category,
        provider=provider,
        model_id=model_id,
        status_filter=status_filter,
        cost_basis=cost_basis,
        key_source=key_source,
        folder_id=folder_id,
        canvas_id=canvas_id,
        run_id=run_id,
        target_user_id=target_user_id,
        client_ip=client_ip,
        q=q,
    )

    total = int((await db.scalar(select(func.count()).select_from(UsageAuditLog).where(*conditions))) or 0)

    cursor_dt = _parse_iso_datetime(before_started_at, is_end=False) if before_started_at else None
    clean_before_id = (before_id or "").strip()

    stmt = select(UsageAuditLog).options(_AUDIT_LIST_LOAD_ONLY).where(*conditions)
    if cursor_dt is not None:
        if clean_before_id:
            stmt = stmt.where(
                or_(
                    UsageAuditLog.started_at < cursor_dt,
                    and_(
                        UsageAuditLog.started_at == cursor_dt,
                        UsageAuditLog.id < clean_before_id,
                    ),
                )
            )
        else:
            stmt = stmt.where(UsageAuditLog.started_at < cursor_dt)
        stmt = stmt.order_by(UsageAuditLog.started_at.desc(), UsageAuditLog.id.desc()).limit(page_size + 1)
    else:
        offset = (page - 1) * page_size
        stmt = (
            stmt.order_by(UsageAuditLog.started_at.desc(), UsageAuditLog.id.desc()).offset(offset).limit(page_size + 1)
        )

    rows = list((await db.scalars(stmt)).all())
    has_more = len(rows) > page_size
    if has_more:
        rows = rows[:page_size]
    next_cursor = (
        {
            "before_started_at": _iso_utc(rows[-1].started_at),
            "before_id": rows[-1].id,
        }
        if (has_more and rows)
        else None
    )

    return {
        "items": [_serialize_log_item(row, can_view_client_ip=resolved.can_view_client_ip) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "can_view_client_ip": resolved.can_view_client_ip,
    }


@router.get("/logs/{audit_id}")
async def get_audit_log_detail(
    audit_id: str,
    scope: AuditScope = Query("personal"),
    team_id: str | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return full audit log detail (payloads, vendor usage, pricing breakdown, and sibling run logs)."""
    clean_tid = (team_id or "").strip() or None
    owned_ids: set[str] = set()

    if scope == "global":
        if not bool(getattr(current_user, "is_admin", False)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅超级管理员可查看全站审计数据",
            )
    elif scope == "team":
        owned_teams = await _get_owned_teams(db, current_user.id)
        owned_ids = {t.id for t in owned_teams}
        if not owned_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="您当前未拥有任何团队，无法查看团队审计数据",
            )
        if clean_tid and clean_tid not in owned_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅团队所有者可查看该团队的审计数据",
            )

    row = await db.get(UsageAuditLog, audit_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="审计记录不存在")

    related_conditions: list[Any] = []
    if scope == "personal":
        if row.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权查看该审计记录",
            )
        can_view_client_ip = True
        related_conditions.append(UsageAuditLog.user_id == current_user.id)
    elif scope == "team":
        if row.space_type != "team":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅团队空间的审计记录可在团队视角查看",
            )
        if clean_tid:
            if row.team_id != clean_tid:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="该审计记录不属于当前团队",
                )
            eff_tid = clean_tid
        else:
            if not row.team_id or row.team_id not in owned_ids:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅团队所有者可查看该团队的审计记录",
                )
            eff_tid = row.team_id
        can_view_client_ip = False
        related_conditions.append(UsageAuditLog.space_type == "team")
        related_conditions.append(UsageAuditLog.team_id == eff_tid)
    else:
        can_view_client_ip = True

    related_rows: list[UsageAuditLog] = []
    if row.run_id:
        related_rows = list(
            (
                await db.scalars(
                    select(UsageAuditLog)
                    .options(_AUDIT_LIST_LOAD_ONLY)
                    .where(
                        UsageAuditLog.run_id == row.run_id,
                        UsageAuditLog.id != row.id,
                        *related_conditions,
                    )
                    .order_by(UsageAuditLog.started_at.asc(), UsageAuditLog.id.asc())
                    .limit(_RELATED_LOGS_LIMIT)
                )
            ).all()
        )

    is_admin = bool(getattr(current_user, "is_admin", False))
    agent_spec_version_id: str | None = None
    agent_spec_version_tag: str | None = None
    existing_eval_case_id: str | None = None
    if is_admin:
        agent_spec_version_id = row.agent_spec_version_id
        if agent_spec_version_id:
            agent_spec_version_tag = await db.scalar(
                select(AgentSpecVersion.version_tag).where(AgentSpecVersion.id == agent_spec_version_id).limit(1)
            )
        existing_eval_case_id = await db.scalar(select(EvalCase.id).where(EvalCase.source_audit_id == row.id).limit(1))

    item = _serialize_log_item(row, can_view_client_ip=can_view_client_ip)
    item.update(
        {
            "input_payload": row.input_payload if isinstance(row.input_payload, dict) else {},
            "output_payload": row.output_payload if isinstance(row.output_payload, dict) else {},
            "vendor_usage": row.vendor_usage if isinstance(row.vendor_usage, dict) else {},
            "pricing_detail": row.pricing_detail if isinstance(row.pricing_detail, dict) else {},
            "thread_id": row.thread_id,
            "task_item_id": row.task_item_id,
            "agent_spec_version_id": agent_spec_version_id,
            "agent_spec_version_tag": agent_spec_version_tag,
            "existing_eval_case_id": existing_eval_case_id,
            "can_view_client_ip": can_view_client_ip,
            "related_logs": [_serialize_log_item(rel, can_view_client_ip=can_view_client_ip) for rel in related_rows],
        }
    )
    return item


@router.get("/filters")
async def get_audit_filters(
    scope: AuditScope = Query("personal"),
    team_id: str | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return distinct facet values visible in the requested scope plus the user's owned teams."""
    resolved = await _resolve_scope(db, current_user, scope, team_id)
    scope_conditions = _build_filter_conditions(
        resolved=resolved,
        current_user=current_user,
    )

    categories = sorted(
        {
            str(v)
            for v in (
                await db.scalars(
                    select(UsageAuditLog.category)
                    .distinct()
                    .where(
                        *scope_conditions,
                        UsageAuditLog.category.is_not(None),
                        UsageAuditLog.category != "",
                    )
                    .order_by(UsageAuditLog.category.asc())
                    .limit(_FACET_SMALL_LIMIT)
                )
            ).all()
            if v
        }
    )
    providers = sorted(
        {
            str(v)
            for v in (
                await db.scalars(
                    select(UsageAuditLog.provider)
                    .distinct()
                    .where(
                        *scope_conditions,
                        UsageAuditLog.provider.is_not(None),
                        UsageAuditLog.provider != "",
                    )
                    .order_by(UsageAuditLog.provider.asc())
                    .limit(_FACET_SMALL_LIMIT)
                )
            ).all()
            if v
        }
    )
    models = sorted(
        {
            str(v)
            for v in (
                await db.scalars(
                    select(UsageAuditLog.model_id)
                    .distinct()
                    .where(
                        *scope_conditions,
                        UsageAuditLog.model_id.is_not(None),
                        UsageAuditLog.model_id != "",
                    )
                    .order_by(UsageAuditLog.model_id.asc())
                    .limit(_FACET_SMALL_LIMIT)
                )
            ).all()
            if v
        }
    )

    folder_rows = (
        await db.execute(
            select(
                UsageAuditLog.folder_id,
                func.max(UsageAuditLog.folder_name_snapshot),
            )
            .where(
                *scope_conditions,
                UsageAuditLog.folder_id.is_not(None),
                UsageAuditLog.folder_id != "",
            )
            .group_by(UsageAuditLog.folder_id)
            .order_by(func.max(UsageAuditLog.started_at).desc())
            .limit(_FACET_ENTITY_LIMIT)
        )
    ).all()
    folders_list = sorted(
        [{"id": str(fid), "name": str(fname or fid)} for fid, fname in folder_rows if fid],
        key=lambda x: (x["name"].lower(), x["id"]),
    )

    canvas_rows = (
        await db.execute(
            select(
                UsageAuditLog.canvas_id,
                func.max(UsageAuditLog.canvas_title_snapshot),
                func.max(UsageAuditLog.folder_id),
                func.max(UsageAuditLog.folder_name_snapshot),
            )
            .where(
                *scope_conditions,
                UsageAuditLog.canvas_id.is_not(None),
                UsageAuditLog.canvas_id != "",
            )
            .group_by(UsageAuditLog.canvas_id)
            .order_by(func.max(UsageAuditLog.started_at).desc())
            .limit(_FACET_ENTITY_LIMIT)
        )
    ).all()
    canvases_list = sorted(
        [
            {
                "id": str(cid),
                "title": str(ctitle or cid),
                "folder_id": fid,
                "folder_name": fname,
            }
            for cid, ctitle, fid, fname in canvas_rows
            if cid
        ],
        key=lambda x: (x["title"].lower(), x["id"]),
    )

    user_rows = (
        await db.execute(
            select(
                UsageAuditLog.user_id,
                func.max(UsageAuditLog.username_snapshot),
            )
            .where(
                *scope_conditions,
                UsageAuditLog.user_id.is_not(None),
                UsageAuditLog.user_id != "",
            )
            .group_by(UsageAuditLog.user_id)
            .order_by(func.max(UsageAuditLog.started_at).desc())
            .limit(_FACET_ENTITY_LIMIT)
        )
    ).all()
    users_list = sorted(
        [{"id": str(uid), "username": str(uname or uid)} for uid, uname in user_rows if uid],
        key=lambda x: (x["username"].lower(), x["id"]),
    )

    teams_by_id: dict[str, str] = {}
    team_log_rows = (
        await db.execute(
            select(
                UsageAuditLog.team_id,
                func.max(UsageAuditLog.team_name_snapshot),
            )
            .where(
                *scope_conditions,
                UsageAuditLog.team_id.is_not(None),
                UsageAuditLog.team_id != "",
            )
            .group_by(UsageAuditLog.team_id)
            .order_by(func.max(UsageAuditLog.started_at).desc())
            .limit(_FACET_SMALL_LIMIT)
        )
    ).all()
    for tid, tname in team_log_rows:
        if tid:
            teams_by_id[str(tid)] = str(tname or tid)

    if resolved.scope == "global":
        all_teams = (
            await db.execute(
                select(Team.id, Team.name).order_by(Team.name.asc(), Team.id.asc()).limit(_FACET_ENTITY_LIMIT)
            )
        ).all()
        for tid, tname in all_teams:
            if tid and (tid not in teams_by_id or teams_by_id[tid] == tid):
                teams_by_id[str(tid)] = str(tname or tid)
    elif resolved.scope == "team":
        for t in resolved.owned_teams:
            if t.id == resolved.effective_team_id:
                teams_by_id[t.id] = t.name

    owned_teams_list = [{"id": t.id, "name": t.name} for t in resolved.owned_teams]
    teams_list = sorted(
        [{"id": tid, "name": tname} for tid, tname in teams_by_id.items()],
        key=lambda x: (x["name"].lower(), x["id"]),
    )

    return {
        "owned_teams": owned_teams_list,
        "categories": categories,
        "providers": providers,
        "models": models,
        "folders": folders_list,
        "canvases": canvases_list,
        "users": users_list,
        "teams": teams_list,
    }


@router.get("/export")
async def export_audit_logs_csv(
    request: Request,
    scope: AuditScope = Query("personal"),
    team_id: str | None = Query(None),
    start_at: str | None = Query(None),
    end_at: str | None = Query(None),
    category: str | None = Query(None),
    provider: str | None = Query(None),
    model_id: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    cost_basis: CostBasisFilter | None = None,
    key_source: str | None = Query(None),
    folder_id: str | None = Query(None),
    canvas_id: str | None = Query(None),
    run_id: str | None = Query(None, max_length=128),
    target_user_id: str | None = Query(None),
    client_ip: str | None = Query(None),
    q: str | None = Query(None),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> StreamingResponse:
    """Stream filtered usage audit logs as UTF-8 BOM CSV (up to 10,000 rows) with formula sanitization.

    Uses an explicit short-lived DB session so the database connection is returned to the pool
    BEFORE `StreamingResponse` starts sending chunks.
    """
    raw_token = credentials.credentials if credentials else None
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="请先登录",
        )
    token_payload = decode_access_token_payload(raw_token)
    user_id = str(token_payload["sub"])

    async with _short_lived_db_session(request) as exp_db:
        current_user = await exp_db.get(User, user_id)
        if current_user is None or not current_user.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="用户不存在或已被禁用",
            )
        if not verify_token_password_fingerprint(token_payload, current_user):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="密码已变更或登录已失效，请重新登录",
            )
        if bool(getattr(current_user, "must_change_password", False)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="首次登录请先修改默认密码后再继续使用",
                headers={"X-Lumen-Error-Code": "PASSWORD_CHANGE_REQUIRED"},
            )

        resolved = await _resolve_scope(exp_db, current_user, scope, team_id)
        conditions = _build_filter_conditions(
            resolved=resolved,
            current_user=current_user,
            start_at=start_at,
            end_at=end_at,
            category=category,
            provider=provider,
            model_id=model_id,
            status_filter=status_filter,
            cost_basis=cost_basis,
            key_source=key_source,
            folder_id=folder_id,
            canvas_id=canvas_id,
            run_id=run_id,
            target_user_id=target_user_id,
            client_ip=client_ip,
            q=q,
        )

        can_view_ip = resolved.can_view_client_ip

        stmt = (
            select(
                UsageAuditLog.id,
                UsageAuditLog.started_at,
                UsageAuditLog.completed_at,
                UsageAuditLog.status,
                UsageAuditLog.username_snapshot,
                UsageAuditLog.user_id,
                UsageAuditLog.client_ip,
                UsageAuditLog.space_type,
                UsageAuditLog.team_name_snapshot,
                UsageAuditLog.folder_name_snapshot,
                UsageAuditLog.canvas_title_snapshot,
                UsageAuditLog.node_title_snapshot,
                UsageAuditLog.category,
                UsageAuditLog.action,
                UsageAuditLog.provider,
                UsageAuditLog.model_id,
                UsageAuditLog.key_source,
                UsageAuditLog.input_tokens,
                UsageAuditLog.cache_read_tokens,
                UsageAuditLog.output_tokens,
                UsageAuditLog.reasoning_tokens,
                UsageAuditLog.billing_tokens,
                UsageAuditLog.media_count,
                UsageAuditLog.duration_sec,
                UsageAuditLog.cost_cny,
                UsageAuditLog.cost_basis,
                UsageAuditLog.latency_ms,
                UsageAuditLog.first_token_ms,
                UsageAuditLog.vendor_task_id,
                UsageAuditLog.vendor_request_id,
                UsageAuditLog.parent_vendor_task_id,
                UsageAuditLog.run_id,
                UsageAuditLog.input_summary,
                UsageAuditLog.output_summary,
                UsageAuditLog.error_code,
                UsageAuditLog.error_message,
            )
            .where(*conditions)
            .order_by(UsageAuditLog.started_at.desc(), UsageAuditLog.id.desc())
            .limit(_EXPORT_MAX_ROWS + 1)
        )
        raw_rows = (await exp_db.execute(stmt)).all()

    truncated = len(raw_rows) > _EXPORT_MAX_ROWS
    rows = raw_rows[:_EXPORT_MAX_ROWS]

    columns: list[str] = [
        "id",
        "started_at",
        "completed_at",
        "status",
        "username",
        "user_id",
    ]
    if can_view_ip:
        columns.append("client_ip")
    columns.extend(
        [
            "space_type",
            "team_name",
            "folder_name",
            "canvas_title",
            "node_title",
            "category",
            "action",
            "provider",
            "model_id",
            "key_source",
            "input_tokens",
            "cache_read_tokens",
            "output_tokens",
            "reasoning_tokens",
            "billing_tokens",
            "media_count",
            "duration_sec",
            "cost_cny",
            "cost_basis",
            "latency_ms",
            "first_token_ms",
            "vendor_task_id",
            "vendor_request_id",
            "parent_vendor_task_id",
            "run_id",
            "input_summary",
            "output_summary",
            "error_code",
            "error_message",
        ]
    )

    def _csv_stream() -> Iterator[bytes]:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(columns)
        yield ("\ufeff" + buf.getvalue()).encode("utf-8")

        buf.seek(0)
        buf.truncate(0)
        buffered_rows = 0
        for r in rows:
            (
                r_id,
                r_started,
                r_completed,
                r_status,
                r_username,
                r_uid,
                r_ip,
                r_space,
                r_team,
                r_folder,
                r_canvas,
                r_node,
                r_cat,
                r_action,
                r_prov,
                r_mid,
                r_key_src,
                r_in_tok,
                r_cache_tok,
                r_out_tok,
                r_reason_tok,
                r_bill_tok,
                r_media_cnt,
                r_dur,
                r_cost,
                r_basis,
                r_lat,
                r_ft_ms,
                r_vtask,
                r_vreq,
                r_parent_vtask,
                r_run_id,
                r_in_sum,
                r_out_sum,
                r_err_code,
                r_err_msg,
            ) = r
            values: list[Any] = [
                r_id,
                _iso_utc(r_started),
                _iso_utc(r_completed),
                r_status,
                r_username,
                r_uid,
            ]
            if can_view_ip:
                values.append(r_ip)
            values.extend(
                [
                    r_space,
                    r_team,
                    r_folder,
                    r_canvas,
                    r_node,
                    r_cat,
                    r_action,
                    r_prov,
                    r_mid,
                    r_key_src,
                    int(r_in_tok or 0),
                    int(r_cache_tok or 0),
                    int(r_out_tok or 0),
                    int(r_reason_tok or 0),
                    int(r_bill_tok or 0),
                    int(r_media_cnt or 0),
                    "" if r_dur is None else round(float(r_dur), 3),
                    # A paid poll can reopen with a previously metered charge.
                    ""
                    if (r_basis or "").lower() in ("pending", "unknown")
                    or ((r_status or "").lower() == "running" and not _to_decimal(r_cost))
                    else f"{_to_decimal(r_cost):.6f}",
                    r_basis,
                    "" if r_lat is None else int(r_lat),
                    "" if r_ft_ms is None else int(r_ft_ms),
                    r_vtask,
                    r_vreq,
                    r_parent_vtask,
                    r_run_id,
                    r_in_sum,
                    r_out_sum,
                    r_err_code,
                    r_err_msg,
                ]
            )
            writer.writerow([_safe_csv_cell(v) for v in values])
            buffered_rows += 1
            if buffered_rows >= _EXPORT_CHUNK_ROWS:
                yield buf.getvalue().encode("utf-8")
                buf.seek(0)
                buf.truncate(0)
                buffered_rows = 0

        if buffered_rows > 0:
            yield buf.getvalue().encode("utf-8")

    return StreamingResponse(
        _csv_stream(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="lumen_usage_audit.csv"',
            "X-Audit-Export-Truncated": "true" if truncated else "false",
            "X-Content-Type-Options": "nosniff",
        },
    )
