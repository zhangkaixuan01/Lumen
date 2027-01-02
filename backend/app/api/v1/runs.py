"""Main Conversation (主对话) orchestration endpoints — start/steer, stop, approve, revert, confirm & compact."""

from __future__ import annotations

import math
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import execute_confirmed_delete, revert_run_changeset
from app.agents.character_cards import (
    exclude_literal_characters,
    match_character_cards_in_prompt,
    merge_character_cards,
    normalize_ark_asset_id,
)
from app.agents.context import compact_thread_history
from app.agents.deps import RunCostTracker, normalize_generation_mode
from app.agents.model_policy import (
    can_downgrade_audio_model,
    can_downgrade_image_model,
    can_downgrade_video_model,
    clamp_video_params_for_model,
    is_voice_clone_audio_model,
    vcl_row_matches_target_audio_model,
)
from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.agents.steer_state import steer_preferences
from app.agents.title_generator import (
    is_untitled_canvas_name,
    schedule_auto_title_generation,
)
from app.agents.turn_intent import classify_turn_intent
from app.api.deps import (
    can_manage_canvas,
    cancel_agent_run_in_tx,
    flush_pending_user_revocations,
    get_accessible_canvas,
    get_editable_canvas,
)
from app.core.canvas_values import _as_str_list
from app.core.canvas_values import sanitize_viewport_rect as _sanitize_viewport_rect
from app.core.client_ip import get_current_client_ip
from app.core.config import get_settings
from app.core.database import get_db, get_session_factory
from app.core.events import CanvasEvent
from app.core.media_receipt import candidate_matches, content_key
from app.core.media_versions import effective_version
from app.core.model_catalog import format_node_model_label, normalize_node_model_spec
from app.core.redis import (
    clear_run_cancelled,
    get_arq_pool,
    get_redis,
    is_node_locked,
    is_run_lease_held,
    publish_canvas_event,
)
from app.core.security import get_current_user
from app.core.user_credentials import (
    read_user_credentials,
    registry_for_user,
    require_user_credentials_for_generation,
)
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.direct_job import DirectJob
from app.models.evals import AgentSpecVersion
from app.models.folder import CanvasFolder
from app.models.task import AgentRun, TaskItem
from app.models.team import Team, TeamMember
from app.models.thread import Message, Thread
from app.models.user import User
from app.models.voice_clone import UserVoiceClone
from app.orchestration.agent_runner import (
    TERMINAL_RUN_STATUSES,
    _recompute_task_costs_ssot,
    approve_run_pending_generations,
    reject_run_pending_generations,
)
from app.orchestration.approval_scope import load_scope
from app.orchestration.approvals import (
    _refresh_changeset_node_timestamps,
    _rollback_rejected_auto_edges,
    allows_empty_generation_prompt,
    clamp_image_4k_params_in_place,
    normalize_modality_approval_param_patch,
    sanitize_approval_task_params,
    select_approval_scoped_tasks,
    should_clamp_image_4k_to_2k_for_override,
    stamp_node_skip_reason,
)
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.orchestration.task_executor import (
    _cascade_cancel_dependents_and_sync_cost,
    _try_wake_run_if_ready,
)
from app.schemas.execution import (
    ReceptionPromptRequest,
    ReceptionRunResponse,
    RunBatchApproveRequest,
    RunConfirmRequest,
    RunRevertResponse,
    ThreadCompactResponse,
)
from app.services import direct_jobs
from app.services.canvas_lock import begin_sqlite_canvas_write
from app.services.home_import import verify_home_sources
from app.services.run_termination import sync_cancelled_run
from app.services.task_cancellation import prune_task_journal
from app.services.usage_audit import audit_scope
from app.storage import get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import is_safe_remote_http_url

router = APIRouter(prefix="/canvases", tags=["runs"])

MAX_ACTIVE_RUNS_PER_USER = 3
_FORBIDDEN_ATTACHMENT_EXTS = (".svg", ".svgz", ".html", ".htm", ".xhtml")
_FORBIDDEN_ATTACHMENT_MIMES = frozenset(
    {
        "image/svg+xml",
        "text/html",
        "application/xhtml+xml",
        "application/javascript",
        "text/javascript",
    }
)
_FORBIDDEN_ATTACHMENT_SCHEMES = ("javascript:", "vbscript:", "data:", "file:", "blob:")


_AGENT_MODEL_SPEC_ALIASES: dict[str, str] = {
    "deepseek-flash": "deepseek:deepseek-flash",
    "deepseek:deepseek-flash": "deepseek:deepseek-flash",
    "deepseek-v4-pro": "deepseek:deepseek-v4-pro",
    "deepseek:deepseek-v4-pro": "deepseek:deepseek-v4-pro",
    "doubao-seed-evolving": "volcengine:doubao-seed-evolving",
    "seed-evolving": "volcengine:doubao-seed-evolving",
    "volcengine:doubao-seed-evolving": "volcengine:doubao-seed-evolving",
    "ark:doubao-seed-evolving": "volcengine:doubao-seed-evolving",
}


def _resolve_effective_user_agent_model(
    user: User,
    requested_model: str | None,
) -> str:
    """Resolve user's effective Agent model, auto-falling back to `volcengine:doubao-seed-evolving`
    when default `deepseek-flash` (or empty) is requested by an Ark-only user without `deepseek_api_key`."""
    reg = registry_for_user(user)
    m_set = getattr(reg, "settings", None)
    has_ds = bool((getattr(m_set, "deepseek_api_key", "") or "").strip())
    has_ark = bool((getattr(m_set, "volcengine_ark_api_key", "") or "").strip())

    raw = str(requested_model or "").strip()
    norm = _AGENT_MODEL_SPEC_ALIASES.get(raw.lower(), raw) if raw else ""
    if norm in ("", "deepseek:deepseek-flash", "deepseek-flash") and not has_ds and has_ark:
        return "volcengine:doubao-seed-evolving"
    if norm:
        return norm
    def_m = str(get_settings().default_agent_model or "deepseek:deepseek-flash").strip()
    norm_def = _AGENT_MODEL_SPEC_ALIASES.get(def_m.lower(), def_m)
    if norm_def in ("deepseek:deepseek-flash", "deepseek-flash") and not has_ds and has_ark:
        return "volcengine:doubao-seed-evolving"
    return norm_def or "deepseek:deepseek-flash"


class ThreadCompactRequest(BaseModel):
    model: str | None = Field(default=None, max_length=120)


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    try:
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


async def _safe_set_task_cancelled(task_id: str) -> None:
    if not task_id:
        return
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "set_task_cancelled", None)
        if fn is not None:
            await fn(task_id)
    except Exception:
        pass


async def _snapshot_turn_node_refs(
    db: AsyncSession,
    *,
    canvas_id: str,
    selected_node_ids: list[str] | None,
    annotations: list[dict[str, Any]] | None,
    is_pg: bool,
) -> tuple[dict[str, str], list[str], list[dict[str, Any]]]:
    """Snapshot node titles and group IDs for `selected_node_ids ∪ annotations` (Zone-3 KV stability)."""
    clean_annotations: list[dict[str, Any]] = []
    ref_ids: list[str] = []
    seen_ids: set[str] = set()

    def _add_ref(raw_id: Any) -> None:
        s = str(raw_id or "").strip()
        if s and s not in seen_ids:
            seen_ids.add(s)
            ref_ids.append(s)

    for sid in list(selected_node_ids or []):
        _add_ref(sid)

    for raw_ann in list(annotations or []):
        if isinstance(raw_ann, dict):
            ann_copy = dict(raw_ann)
            clean_annotations.append(ann_copy)
            _add_ref(ann_copy.get("source_node_id"))
            _add_ref(ann_copy.get("target_node_id") or ann_copy.get("node_id"))
            raw_tids = ann_copy.get("target_node_ids")
            if isinstance(raw_tids, list):
                for tid in raw_tids:
                    _add_ref(tid)
        else:
            clean_annotations.append(raw_ann)  # type: ignore[arg-type]

    selected_node_titles: dict[str, str] = {}
    selected_group_ids: list[str] = []
    if not ref_ids:
        return selected_node_titles, selected_group_ids, clean_annotations

    is_grp_col = (
        CanvasNode.config.op("->>")("is_group").label("is_grp")
        if is_pg
        else func.json_extract(CanvasNode.config, "$.is_group").label("is_grp")
    )
    rows = (
        await db.execute(
            select(
                CanvasNode.id,
                CanvasNode.title,
                CanvasNode.node_type,
                is_grp_col,
            ).where(
                CanvasNode.canvas_id == canvas_id,
                CanvasNode.id.in_(ref_ids),
            )
        )
    ).all()

    group_set: set[str] = set()
    for nid, title, ntype, is_grp_raw in rows:
        nid_s = str(nid)
        is_grp = (str(ntype or "") == "group") or (
            is_grp_raw.strip().lower() == "true" if isinstance(is_grp_raw, str) else bool(is_grp_raw)
        )
        if is_grp:
            group_set.add(nid_s)
        resolved_title = (str(title or "") or ("新建组" if is_grp else str(ntype or ""))).strip()
        if resolved_title:
            selected_node_titles[nid_s] = resolved_title

    selected_group_ids = [rid for rid in ref_ids if rid in group_set]

    for ann in clean_annotations:
        if not isinstance(ann, dict):
            continue
        snid = str(ann.get("source_node_id") or "").strip()
        if snid and not str(ann.get("source_node_title") or "").strip():
            src_snap_t = selected_node_titles.get(snid)
            if src_snap_t:
                ann["source_node_title"] = src_snap_t
        anid = str(ann.get("target_node_id") or ann.get("node_id") or "").strip()
        if anid and not str(ann.get("target_node_title") or "").strip():
            snap_t = selected_node_titles.get(anid)
            if snap_t:
                ann["target_node_title"] = snap_t

    return selected_node_titles, selected_group_ids, clean_annotations


def _run_last_activity_utc_from_parts(
    hb_raw: str | None,
    updated_at: datetime | None,
    created_at: datetime | None,
) -> datetime | None:
    candidates: list[datetime] = []
    hb_s = str(hb_raw or "").strip()
    if hb_s:
        try:
            hb_dt = datetime.fromisoformat(hb_s.replace("Z", "+00:00"))
            candidates.append(hb_dt.replace(tzinfo=UTC) if hb_dt.tzinfo is None else hb_dt.astimezone(UTC))
        except ValueError:
            pass
    upd = updated_at or created_at
    if upd is not None:
        candidates.append(upd.replace(tzinfo=UTC) if upd.tzinfo is None else upd.astimezone(UTC))
    return max(candidates) if candidates else None


async def _count_user_live_active_runs(
    db: AsyncSession,
    *,
    user_id: str,
    canvas_id: str,
    is_pg: bool,
) -> int:
    """Count live active runs for `user_id` using a lightweight projection at admission."""
    owned_team_ids_subq = select(Team.id).where(Team.owner_id == user_id)
    member_team_ids_subq = select(TeamMember.team_id).where(TeamMember.user_id == user_id)
    perm_canvas_ids_subq = select(EditPermissionGrant.resource_id).where(
        EditPermissionGrant.grantee_user_id == user_id,
        EditPermissionGrant.resource_type == "canvas",
    )
    perm_folder_ids_subq = select(EditPermissionGrant.resource_id).where(
        EditPermissionGrant.grantee_user_id == user_id,
        EditPermissionGrant.resource_type == "folder",
    )
    accessible_canvas_ids_subq = select(Canvas.id).where(
        or_(
            Canvas.user_id == user_id,
            Canvas.team_id.in_(owned_team_ids_subq),
            Canvas.team_id.in_(member_team_ids_subq),
            Canvas.id.in_(perm_canvas_ids_subq),
            Canvas.folder_id.in_(perm_folder_ids_subq),
        )
    )
    req_uid_expr = (
        AgentRun.state.op("->")("run_config").op("->>")("requester_user_id")
        if is_pg
        else func.json_extract(AgentRun.state, "$.run_config.requester_user_id")
    )
    hb_expr = AgentRun.state.op("->>")("heartbeat_at") if is_pg else func.json_extract(AgentRun.state, "$.heartbeat_at")
    candidate_rows = (
        await db.execute(
            select(
                AgentRun.id,
                AgentRun.status,
                AgentRun.updated_at,
                AgentRun.created_at,
                hb_expr.label("hb_at"),
            )
            .where(
                AgentRun.status.in_(("planning", "running", "waiting_generation")),
                req_uid_expr == user_id,
                or_(
                    AgentRun.canvas_id == canvas_id,
                    AgentRun.canvas_id.in_(accessible_canvas_ids_subq),
                ),
            )
            .order_by(AgentRun.created_at.desc())
            .limit(32)
        )
    ).all()

    now_utc = datetime.now(UTC)
    dead_cutoff = now_utc - timedelta(seconds=180)
    my_active_count = 0
    for rid, rstatus, r_upd, r_cre, r_hb in candidate_rows:
        last_ts = _run_last_activity_utc_from_parts(r_hb, r_upd, r_cre)
        if (last_ts is None or last_ts < dead_cutoff) and not await _check_run_lease_fail_closed(str(rid)):
            if rstatus in ("planning", "running"):
                continue
            if rstatus == "waiting_generation":
                r_tasks = list(
                    (
                        await db.scalars(
                            select(TaskItem).where(
                                TaskItem.run_id == rid,
                                TaskItem.status.in_(("pending", "ready", "running")),
                            )
                        )
                    ).all()
                )
                has_live_task = False
                for rt in r_tasks:
                    rt_ts = rt.updated_at or rt.created_at
                    if rt_ts is not None:
                        rt_utc = rt_ts.replace(tzinfo=UTC) if rt_ts.tzinfo is None else rt_ts.astimezone(UTC)
                        if rt_utc >= dead_cutoff:
                            has_live_task = True
                            break
                    if (
                        rt.status == "running"
                        and rt.target_node_id
                        and await _check_node_locked_fail_closed(rt.target_node_id)
                    ):
                        has_live_task = True
                        break
                if not has_live_task:
                    continue
        my_active_count += 1
        if my_active_count >= MAX_ACTIVE_RUNS_PER_USER:
            break
    return my_active_count


def _require_run_requester(run: AgentRun, user: User) -> None:
    """Enforce personal API key & ownership isolation: only the Run's requester may act."""
    req_uid = ((run.state or {}).get("run_config") or {}).get("requester_user_id")
    if req_uid and req_uid != user.id:
        raise HTTPException(status_code=403, detail="仅该任务的发起人可执行此操作（密钥与计费严格按个人隔离）")


def _validate_request_viewport_rect(raw: Any) -> dict[str, float] | None:
    """Validate incoming request `viewport_rect` (reject non-finite or excessive dimensions > 20000)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="Invalid viewport_rect format")
    for k, val in raw.items():
        if isinstance(val, bool):
            raise HTTPException(status_code=422, detail=f"Invalid viewport_rect value for {k}")
        try:
            fval = float(val)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid viewport_rect value for {k}") from exc
        if not math.isfinite(fval):
            raise HTTPException(status_code=422, detail=f"Non-finite viewport_rect coordinate: {k}")
    return _sanitize_viewport_rect(raw)


def _has_forbidden_active_attachment_ext(raw: str) -> bool:
    s = str(raw or "").strip()
    if not s:
        return False
    for cand in (s, unquote(s)):
        path_only = cand.split("?", 1)[0].split("#", 1)[0].strip().lower()
        if any(path_only.endswith(ext) for ext in _FORBIDDEN_ATTACHMENT_EXTS):
            return True
    return False


async def _validate_request_attachments(
    db: AsyncSession,
    canvas: Canvas,
    current_user: User,
    attachments: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Fail-closed validation of request attachments before persisting Message or Run state.

    Rejects active SVG/HTML/`javascript:`/`data:` URLs, non-public/SSRF URLs, and
    unauthorized internal storage keys.
    """
    if not attachments:
        return []
    storage = get_storage_provider()
    validated: list[dict[str, Any]] = []

    async def _validate_url_field(raw_u: str, *, field_name: str) -> str | None:
        clean_u = raw_u.strip()
        if not clean_u:
            return None
        low_u = clean_u.lower()
        if low_u.startswith(_FORBIDDEN_ATTACHMENT_SCHEMES):
            raise HTTPException(
                status_code=400,
                detail=f"附件 {field_name} 包含不受支持的危险协议",
            )
        if _has_forbidden_active_attachment_ext(clean_u):
            raise HTTPException(
                status_code=400,
                detail="不允许附带 SVG/HTML 等可执行文档作为附件",
            )
        if is_internal_storage_url(clean_u, storage=storage) or not low_u.startswith(("http://", "https://")):
            url_key = extract_storage_object_key(clean_u, storage=storage)
            if not url_key or _has_forbidden_active_attachment_ext(url_key):
                raise HTTPException(
                    status_code=400,
                    detail="附件包含非法的内部存储地址",
                )
            if not await is_storage_object_key_authorized(
                url_key,
                db=db,
                requester_user_id=current_user.id,
                canvas_id=canvas.id,
                allow_unauthenticated_same_canvas=False,
            ):
                raise HTTPException(
                    status_code=403,
                    detail="无权引用未授权的内部存储附件",
                )
            return url_key
        if not await is_safe_remote_http_url(clean_u):
            raise HTTPException(
                status_code=400,
                detail="附件链接不合法或指向受限内网地址",
            )
        return None

    for raw_item in attachments:
        if not isinstance(raw_item, dict):
            raise HTTPException(status_code=400, detail="附件格式无效")
        item = dict(raw_item)
        raw_mime = str(item.get("mime_type") or "").split(";", 1)[0].strip().lower()
        if raw_mime in _FORBIDDEN_ATTACHMENT_MIMES:
            raise HTTPException(
                status_code=400,
                detail="不允许附带 SVG/HTML 等可执行文档作为附件",
            )
        for name_field in ("name", "filename"):
            raw_name = str(item.get(name_field) or "").strip()
            if raw_name and _has_forbidden_active_attachment_ext(raw_name):
                raise HTTPException(
                    status_code=400,
                    detail="不允许附带 SVG/HTML 等可执行文档作为附件",
                )

        norm_obj_key: str | None = None
        raw_obj_key = str(item.get("object_key") or "").strip()
        if raw_obj_key:
            norm_obj_key = normalize_storage_object_key(raw_obj_key)
            if not norm_obj_key or _has_forbidden_active_attachment_ext(norm_obj_key):
                raise HTTPException(status_code=400, detail="附件包含非法的内部存储路径")
            if not await is_storage_object_key_authorized(
                norm_obj_key,
                db=db,
                requester_user_id=current_user.id,
                canvas_id=canvas.id,
                allow_unauthenticated_same_canvas=False,
            ):
                raise HTTPException(
                    status_code=403,
                    detail="无权引用未授权的内部存储附件",
                )

        url_key: str | None = None
        for url_field in ("url", "public_url"):
            raw_u = str(item.get(url_field) or "").strip()
            if raw_u:
                k = await _validate_url_field(raw_u, field_name=url_field)
                if k is not None:
                    if url_key is not None and url_key.lower() != k.lower():
                        raise HTTPException(status_code=400, detail="附件媒体链接不一致")
                    url_key = k

        if norm_obj_key and url_key and norm_obj_key.lower() != url_key.lower():
            raise HTTPException(status_code=400, detail="附件存储键值与媒体链接不一致")

        raw_thumb = str(item.get("thumbnail_url") or "").strip()
        if raw_thumb:
            await _validate_url_field(raw_thumb, field_name="thumbnail_url")

        validated.append(item)
    return validated


async def _check_run_lease_fail_closed(run_id: str) -> bool:
    try:
        return await is_run_lease_held(run_id, default_on_error=True)
    except TypeError:
        return await is_run_lease_held(run_id)


async def _check_node_locked_fail_closed(node_id: str) -> bool:
    try:
        return await is_node_locked(node_id, default_on_error=True)
    except TypeError:
        return await is_node_locked(node_id)


def _run_last_activity_utc(run: AgentRun) -> datetime | None:
    st = dict(run.state or {})
    candidates: list[datetime] = []
    hb_raw = str(st.get("heartbeat_at") or "").strip()
    if hb_raw:
        try:
            hb_dt = datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))
            candidates.append(hb_dt.replace(tzinfo=UTC) if hb_dt.tzinfo is None else hb_dt.astimezone(UTC))
        except ValueError:
            pass
    upd = run.updated_at or run.created_at
    if upd is not None:
        candidates.append(upd.replace(tzinfo=UTC) if upd.tzinfo is None else upd.astimezone(UTC))
    return max(candidates) if candidates else None


def _sanitize_focused_node_ids(raw: Any) -> list[str]:
    """Sanitize ambient canvas `focused_node_ids` (non-empty trimmed strings <= 64 chars, max 24)."""
    if not isinstance(raw, (list, tuple)):
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = (item if isinstance(item, str) else str(item or "")).strip()[:64]
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
            if len(cleaned) >= 24:
                break
    return cleaned


class CandidateChoice(BaseModel):
    node_id: str = Field(min_length=1, max_length=64)
    slot: str = Field(pattern="^[A-F]$")
    version: int | None = Field(default=None, ge=1, strict=True)
    version_id: str | None = Field(default=None, max_length=256)
    evaluation_version: int | None = Field(default=None, ge=1, strict=True)
    draft: int | None = Field(default=None, ge=0, strict=True)
    preview_checksum: int = Field(ge=0, le=4294967295, strict=True)
    confirm_only: bool = Field(strict=True)
    content: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    source_run_id: str | None = Field(default=None, max_length=64)


class TurnBinding(BaseModel):
    candidate: CandidateChoice | None = None
    ambiguous_pair: bool = False
    image_order: list[str] = Field(default_factory=list, max_length=2)
    image_versions: dict[str, str] = Field(default_factory=dict, max_length=2)
    literal_character_ids: list[str] = Field(default_factory=list, max_length=200)


class TriggerRunRequest(ReceptionPromptRequest):
    home_import: bool = Field(default=False, strict=True)
    turn_binding: TurnBinding | None = None
    focused_node_ids: list[str] = Field(
        default_factory=list,
        max_length=24,
        description="Optional ambient canvas selection node IDs (distinct from explicit Message attachment chips).",
    )

    @field_validator("focused_node_ids")
    @classmethod
    def validate_focused_node_ids(cls, v: list[str]) -> list[str]:
        return _sanitize_focused_node_ids(v)


@router.post(
    "/{canvas_id}/runs",
    response_model=ReceptionRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@router.post(
    "/{canvas_id}/reception/runs",
    response_model=ReceptionRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_reception_run(
    canvas_id: str,
    payload: TriggerRunRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReceptionRunResponse:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    eff_start_agent_model = _resolve_effective_user_agent_model(
        current_user,
        payload.model or (current_user.preferences or {}).get("agent_model"),
    )
    require_user_credentials_for_generation(
        current_user,
        requires_agent=True,
        model_spec=str(eff_start_agent_model),
    )
    client_ip = get_current_client_ip()

    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"

    # Validate attachments (may perform DNS checks), snapshot node titles/groups for Zone-3 KV
    # stability, and run the lightweight per-user active-run count BEFORE taking any FOR UPDATE locks!
    clean_viewport_rect = _validate_request_viewport_rect(getattr(payload, "viewport_rect", None))
    clean_attachments = await _validate_request_attachments(db, canvas, current_user, payload.attachments)
    clean_character_ids = [
        str(cid).strip()[:64] for cid in list(getattr(payload, "character_ids", None) or []) if str(cid or "").strip()
    ][:30]
    raw_style_card_ids = [
        str(sid).strip()[:60] for sid in list(getattr(payload, "style_card_ids", None) or []) if str(sid or "").strip()
    ][:3]
    clean_style_card_ids: list[str] = []
    clean_style_titles: list[str] = []
    if raw_style_card_ids:
        from app.services.style_library import resolve_style_card_by_id

        only_tid = canvas.team_id if (canvas.space_type == "team" and canvas.team_id) else None
        for sid_cand in raw_style_card_ids:
            resolved_sc = await resolve_style_card_by_id(
                db,
                sid_cand,
                requester_user_id=current_user.id,
                only_team_id=only_tid,
            )
            if resolved_sc is not None and resolved_sc.style_id not in clean_style_card_ids:
                clean_style_card_ids.append(resolved_sc.style_id)
                clean_style_titles.append(resolved_sc.title)
    clean_comment_ids = list(
        dict.fromkeys(
            str(cid).strip()[:64] for cid in list(getattr(payload, "comment_ids", None) or []) if str(cid or "").strip()
        )
    )[:50]
    clean_mcp_ids: list[str] | None = (
        [str(x).strip() for x in payload.mcp_connector_ids if str(x or "").strip()][:10]
        if payload.mcp_connector_ids is not None
        else None
    )
    effective_selected_node_ids = list(
        dict.fromkeys(str(sid).strip() for sid in list(payload.selected_node_ids or []) if str(sid or "").strip())
    )
    clean_focused_node_ids = _sanitize_focused_node_ids(getattr(payload, "focused_node_ids", None))
    if clean_comment_ids:
        comment_by_id = {
            str(c.get("id") or "").strip(): c
            for c in list((canvas.settings or {}).get("comments") or [])
            if isinstance(c, dict) and str(c.get("id") or "").strip()
        }
        clean_comment_ids = [cid for cid in clean_comment_ids if cid in comment_by_id]
        for cid in clean_comment_ids:
            cmt = comment_by_id[cid]
            linked_nid = str(cmt.get("node_id") or "").strip()
            if linked_nid and linked_nid not in effective_selected_node_ids:
                effective_selected_node_ids.append(linked_nid)
    selected_node_titles, selected_group_ids, clean_annotations = await _snapshot_turn_node_refs(
        db,
        canvas_id=canvas_id,
        selected_node_ids=effective_selected_node_ids,
        annotations=payload.annotations,
        is_pg=is_pg,
    )
    await begin_sqlite_canvas_write(db, canvas_id)
    target_thread: Thread | None = None
    if payload.thread_id:
        t_stmt = select(Thread).where(Thread.id == payload.thread_id, Thread.canvas_id == canvas_id)
        if is_pg:
            t_stmt = t_stmt.with_for_update()
        target_thread = await db.scalar(t_stmt)
    if getattr(payload, "home_import", False):
        if target_thread is None:
            raise HTTPException(409, "原会话已移除，请核对画布")
        await verify_home_sources(db, canvas, current_user.id, effective_selected_node_ids, clean_attachments)
    if target_thread is None:
        t_stmt = select(Thread).where(Thread.canvas_id == canvas_id, Thread.role == "reception_desk")
        if is_pg:
            t_stmt = t_stmt.with_for_update()
        target_thread = await db.scalar(t_stmt)
    if target_thread is None:
        target_thread = Thread(canvas_id=canvas_id, role="reception_desk", title="主对话")
        db.add(target_thread)
        await db.flush()

    need_canvas_title = False
    if is_untitled_canvas_name(canvas.title):
        prior_canvas_user_msgs = int(
            await db.scalar(
                select(func.count(Message.id))
                .join(Thread, Message.thread_id == Thread.id)
                .where(Thread.canvas_id == canvas_id, Message.sender_role == "user")
            )
            or 0
        )
        need_canvas_title = prior_canvas_user_msgs <= 1

    need_thread_title = False
    if target_thread.role == "general" and (target_thread.title or "").startswith("新对话"):
        prior_thread_user_msgs = int(
            await db.scalar(
                select(func.count(Message.id)).where(
                    Message.thread_id == target_thread.id,
                    Message.sender_role == "user",
                )
            )
            or 0
        )
        need_thread_title = prior_thread_user_msgs <= 1
    title_intent = (
        classify_turn_intent(
            payload.message,
            has_attachments=bool(payload.attachments),
            has_spatial_annotations=bool(clean_annotations),
            has_assigned_comments=bool(clean_comment_ids),
            selected_count=len(effective_selected_node_ids),
            has_style_cards=bool(clean_style_card_ids),
        )
        if (need_canvas_title or need_thread_title)
        else None
    )
    allow_auto_title = bool(
        title_intent is not None and not title_intent.is_internal_probe and title_intent.label != "chitchat"
    )
    fallback_thread_title = ""
    if need_thread_title and allow_auto_title:
        lines = payload.message.strip().splitlines()
        first_line = lines[0].strip() if lines else ""
        if first_line:
            target_thread.title = first_line[:22]
            fallback_thread_title = target_thread.title

    # Check active run on this thread BEFORE inserting Message so we can guard cross-user collisions cleanly
    ar_stmt = (
        select(AgentRun)
        .where(
            AgentRun.canvas_id == canvas_id,
            AgentRun.thread_id == target_thread.id,
            AgentRun.status.in_(("planning", "running", "waiting_generation", "waiting_approval")),
        )
        .order_by(AgentRun.created_at.desc())
    )
    if is_pg:
        ar_stmt = ar_stmt.with_for_update()
    active_run = await db.scalar(ar_stmt)

    if active_run is not None:
        active_req_uid = ((active_run.state or {}).get("run_config") or {}).get("requester_user_id")
        if active_req_uid and active_req_uid != current_user.id:
            raise HTTPException(
                status_code=409,
                detail="当前对话有其他协作者的任务正在执行中，请等待其完成或新建独立对话标签页。",
            )

    turn_binding = getattr(payload, "turn_binding", None)
    binding = turn_binding.model_dump(exclude_none=True) if turn_binding else {}
    if payload.retry_of_run_id:
        previous = await db.get(AgentRun, payload.retry_of_run_id)
        if (
            previous is None
            or previous.canvas_id != canvas_id
            or previous.thread_id != target_thread.id
            or previous.status != "failed"
            or active_run is not None
        ):
            raise HTTPException(status_code=409, detail="原任务状态或会话已变化，请核对当前结果后重新发送")
        _require_run_requester(previous, current_user)
        prior_state = previous.state or {}
        if prior_state.get("changeset") or (prior_state.get("generation_outcomes") or {}).get("completed"):
            raise HTTPException(status_code=409, detail="原任务已留下画布变更或生成结果，请核对画布并单独重试失败节点")
        prior_config = prior_state.get("run_config") or {}
        binding = prior_config.get("turn_binding", binding)
        if binding and (binding.get("image_order") or binding.get("ambiguous_pair")):
            # A reload restores the message, which deliberately has no ambient
            # selection chips. A retry still owns its original focus, never the
            # current viewport selection, and must not promote it to an attachment.
            clean_focused_node_ids = _sanitize_focused_node_ids(prior_config.get("focused_node_ids"))
    if binding:
        if choice := binding.get("candidate"):
            nid = choice["node_id"]
            selected = await db.scalar(
                select(CanvasNode)
                .where(CanvasNode.id == nid, CanvasNode.canvas_id == canvas_id)
                .execution_options(populate_existing=True)
            )
            if (
                effective_selected_node_ids != [nid]
                or clean_focused_node_ids
                or selected is None
                or not candidate_matches(selected, choice)
            ):
                raise HTTPException(409, "候选内容或版本已变化，请重新选择方案")
            binding = {
                **binding,
                "candidate": {
                    **choice,
                    "version": effective_version(selected.output or {}, selected.version),
                    "content": content_key(selected),
                },
            }
        order = binding.get("image_order") or []
        versions = binding.get("image_versions") or {}
        candidates = set(effective_selected_node_ids + clean_focused_node_ids)
        if (
            (order and len(set(order)) != 2)
            or not set(order).union(versions).issubset(candidates)
            or any(len(k) > 64 or len(v) > 256 for k, v in versions.items())
            or any(len(v) > 64 for v in binding.get("literal_character_ids", []))
        ):
            raise HTTPException(409, "指定的对象已变化，请重新核对本轮范围")
        clean_character_ids = [i for i in clean_character_ids if i not in binding.get("literal_character_ids", [])]
    msg_now = datetime.now(UTC)
    user_msg = Message(
        thread_id=target_thread.id,
        sender_role="user",
        content=payload.message,
        attachments=clean_attachments,
        created_at=msg_now,
        metadata_json={
            **({"retry_of_run_id": payload.retry_of_run_id} if payload.retry_of_run_id else {}),
            "selected_node_ids": effective_selected_node_ids,
            "turn_binding": binding,
            "selected_node_titles": selected_node_titles,
            "selected_group_ids": selected_group_ids,
            "character_ids": clean_character_ids,
            **(
                {
                    "style_card_ids": clean_style_card_ids,
                    "style_titles": clean_style_titles,
                }
                if clean_style_card_ids
                else {}
            ),
            "comment_ids": clean_comment_ids,
            "model": eff_start_agent_model if (payload.model or "").strip() else None,
            "thinking_effort": payload.thinking_effort,
            "web_search": payload.web_search,
            **({"mcp_connector_ids": clean_mcp_ids} if clean_mcp_ids is not None else {}),
            "generation_mode": payload.generation_mode,
            "media_tier": payload.media_tier,
            "point_anchor": payload.point_anchor,
            "viewport_rect": clean_viewport_rect,
            "annotations": clean_annotations,
            "client_id": payload.client_id,
        },
    )
    db.add(user_msg)
    await db.flush()

    if active_run is not None and active_run.status == "waiting_approval":
        # Atomic transition preventing race with concurrent `/approve`!
        now_wake = datetime.now(UTC)
        upd = await db.execute(
            update(AgentRun)
            .where(AgentRun.id == active_run.id, AgentRun.status == "waiting_approval")
            .values(status="running", goal=payload.message, updated_at=now_wake)
        )
        if (upd.rowcount or 0) == 1:
            pending_tasks = list(
                (
                    await db.scalars(
                        select(TaskItem).where(
                            TaskItem.run_id == active_run.id,
                            TaskItem.status.in_(("pending", "ready")),
                        )
                    )
                ).all()
            )
            scoped_tasks = select_approval_scoped_tasks(pending_tasks)
            scoped_target_nids = list(dict.fromkeys(str(pt.target_node_id) for pt in scoped_tasks if pt.target_node_id))
            scoped_nodes_by_id: dict[str, CanvasNode] = {}
            if scoped_target_nids:
                scoped_node_rows = (
                    await db.scalars(select(CanvasNode).where(CanvasNode.id.in_(scoped_target_nids)))
                ).all()
                scoped_nodes_by_id = {n.id: n for n in scoped_node_rows}
            cancelled_tasks_sse: list[TaskItem] = []
            reset_nodes_sse: list[CanvasNode] = []
            for pt in scoped_tasks:
                pt_pl = dict(pt.result_payload or {})
                pt_pl["superseded_unapproved"] = True
                pt_pl["awaiting_approval"] = False
                pt.result_payload = pt_pl
                flag_modified(pt, "result_payload")
                pt.status = "cancelled"
                cancelled_tasks_sse.append(pt)
                if pt.target_node_id:
                    nd = scoped_nodes_by_id.get(str(pt.target_node_id))
                    if nd and nd.status in ("needs_review", "queued"):
                        nd.status = _reset_cancelled_node_status(nd)
                        reset_nodes_sse.append(nd)

            def _norm_utc_ts(val: datetime | str | None) -> datetime | None:
                if val is None:
                    return None
                if isinstance(val, str):
                    try:
                        val = datetime.fromisoformat(val)
                    except ValueError:
                        return None
                if not isinstance(val, datetime):
                    return None
                return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)

            prev_max_ts = _norm_utc_ts(
                await db.scalar(
                    select(func.max(Message.created_at)).where(
                        Message.thread_id == target_thread.id,
                        Message.id != user_msg.id,
                    )
                )
            )
            user_msg_ts = _norm_utc_ts(user_msg.created_at) or msg_now
            if prev_max_ts is not None and user_msg_ts <= prev_max_ts + timedelta(milliseconds=2):
                user_msg_ts = prev_max_ts + timedelta(milliseconds=4)
                user_msg.created_at = user_msg_ts
            rep_created_at = user_msg_ts - timedelta(milliseconds=2)

            replaced_notice_text = (
                f"已取消上一版 {len(cancelled_tasks_sse)} 项待确认生成，按新指令重新调整"
                if cancelled_tasks_sse
                else "已取消上一版待确认生成，按新指令重新调整"
            )
            replaced_msg = Message(
                id=f"msg_rep_{user_msg.id}"[:64],
                thread_id=target_thread.id,
                sender_role="system_stopped",
                content=replaced_notice_text,
                metadata_json={"run_id": active_run.id, "approval_replaced": True},
                created_at=rep_created_at,
            )
            db.add(replaced_msg)
            await db.flush()

            await db.refresh(active_run)
            st = dict(active_run.state or {})
            rcfg = dict(st.get("run_config") or {})
            rcfg["requester_user_id"] = current_user.id
            rcfg["trigger_message_id"] = user_msg.id
            if (payload.model or "").strip():
                rcfg["model"] = eff_start_agent_model
            elif rcfg.get("model"):
                rcfg["model"] = _resolve_effective_user_agent_model(current_user, str(rcfg.get("model")))
            rcfg.update(steer_preferences([user_msg.metadata_json]))
            if clean_mcp_ids is not None:
                st.pop("mcp_connector_ids", None)
            rcfg["selected_node_ids"] = effective_selected_node_ids
            rcfg["focused_node_ids"] = clean_focused_node_ids
            st.pop("focused_node_ids", None)
            rcfg["character_ids"] = clean_character_ids
            rcfg["turn_binding"] = binding
            if clean_style_card_ids:
                rcfg["style_card_ids"] = clean_style_card_ids
                st.pop("explicit_style_card_ids", None)
            rcfg["comment_ids"] = clean_comment_ids
            rcfg["attachments"] = clean_attachments
            rcfg["point_anchor"] = payload.point_anchor
            if clean_viewport_rect is not None:
                rcfg["viewport_rect"] = clean_viewport_rect
            rcfg["annotations"] = clean_annotations
            if payload.client_id:
                rcfg["client_id"] = payload.client_id
            st["run_config"] = rcfg
            if client_ip:
                st["client_ip"] = client_ip
            st["unapproved_spent_cny"] = 0.0
            st["waiting_approval_task_ids"] = []
            st["approval_plan_note"] = ""
            st["partial_text"] = ""
            st["partial_thinking"] = ""
            st["throttler_emitted"] = False
            st["throttler_thinking_sec"] = 0.0
            st["pending_wake_reason"] = "approval_replaced"
            st["heartbeat_at"] = datetime.now(UTC).isoformat()
            st.pop("resume_prompt", None)
            cancelled_task_ids = {pt.id for pt in cancelled_tasks_sse}
            if st.get("active_generation_task_ids") and cancelled_task_ids:
                st["active_generation_task_ids"] = [
                    tid for tid in list(st.get("active_generation_task_ids") or []) if tid not in cancelled_task_ids
                ]
            cancelled_node_ids = {pt.target_node_id for pt in cancelled_tasks_sse if pt.target_node_id}
            _refresh_changeset_node_timestamps(st, reset_nodes_sse)
            if (cancelled_task_ids or cancelled_node_ids) and st.get("changeset"):
                st["changeset"] = [
                    cs
                    for cs in list(st.get("changeset") or [])
                    if not (
                        cs.get("kind") == "generate"
                        and (
                            cs.get("task_id") in cancelled_task_ids
                            if cs.get("task_id")
                            else cs.get("node_id") in cancelled_node_ids
                        )
                    )
                ]
            removed_auto_edge_ids: list[str] = []
            if cancelled_task_ids or cancelled_node_ids:
                removed_auto_edge_ids = await _rollback_rejected_auto_edges(
                    db,
                    canvas_id=canvas_id,
                    state=st,
                    cancelled_tasks=cancelled_tasks_sse,
                    cancelled_task_ids=cancelled_task_ids,
                    cancelled_node_ids=cancelled_node_ids,
                )
            cost_obj = RunCostTracker.from_dict(st.get("cost"))
            await _recompute_task_costs_ssot(db, active_run.id, cost_obj)
            st["cost"] = cost_obj.to_dict()
            active_run.state = st
            flag_modified(active_run, "state")
            await db.commit()

            for pt in cancelled_tasks_sse:
                await _safe_set_task_cancelled(pt.id)

            if removed_auto_edge_ids:
                await _safe_publish(
                    canvas_id,
                    CanvasEvent(
                        type="canvas.remove",
                        canvas_id=canvas_id,
                        run_id=active_run.id,
                        thread_id=target_thread.id,
                        data={
                            "actor": "agent",
                            "run_id": active_run.id,
                            "node_ids": [],
                            "edge_ids": removed_auto_edge_ids,
                        },
                    ),
                )
            for pt in cancelled_tasks_sse:
                await _safe_publish(
                    canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=canvas_id,
                        run_id=active_run.id,
                        node_id=pt.target_node_id,
                        data={
                            "task_id": pt.id,
                            "status": "cancelled",
                            "progress": 0,
                            "superseded_unapproved": True,
                        },
                    ),
                )
            for nd in reset_nodes_sse:
                await _safe_publish(
                    canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=canvas_id,
                        run_id=active_run.id,
                        node_id=nd.id,
                        data={"status": nd.status, "progress": 0},
                    ),
                )
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="run.started",
                    canvas_id=canvas_id,
                    run_id=active_run.id,
                    thread_id=target_thread.id,
                    data={
                        "run_id": active_run.id,
                        "thread_id": target_thread.id,
                        "requester_user_id": current_user.id,
                        "approval_replaced": True,
                        "replaced_message_id": replaced_msg.id,
                        "replaced_message_text": replaced_notice_text,
                        "before_user_message_id": user_msg.id,
                    },
                ),
            )
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job(
                    "job_run_reception",
                    active_run.id,
                    current_user.id,
                    "approval_replaced",
                    expected_epoch=int(st.get("lease_epoch") or 0),
                )
            except Exception as exc:
                from app.orchestration.lease import (
                    cleanup_run_messages_checkpoints,
                    pop_run_messages_checkpoint_meta,
                )

                cp_targets = pop_run_messages_checkpoint_meta(st)
                active_run.state = st
                flag_modified(active_run, "state")
                active_run.status = "failed"
                active_run.summary = f"后台队列连接失败: {exc}"
                await db.commit()
                await cleanup_run_messages_checkpoints(active_run.id, cp_targets)
                raise HTTPException(status_code=503, detail=f"后台任务队列不可用: {exc}") from exc
            return ReceptionRunResponse(
                run_id=active_run.id,
                canvas_id=canvas_id,
                thread_id=target_thread.id,
                thread_title=target_thread.title,
                message_id=user_msg.id,
                status="running",
            )
        # Lost race to `/approve` or `/reject-approval` — re-fetch with `populate_existing=True`!
        refetch_stmt = select(AgentRun).where(AgentRun.id == active_run.id).execution_options(populate_existing=True)
        if is_pg:
            refetch_stmt = refetch_stmt.with_for_update()
        active_run = await db.scalar(refetch_stmt)

    if (
        active_run is not None
        and active_run.status == "waiting_generation"
        and not await _check_run_lease_fail_closed(active_run.id)
    ):
        st_wg = dict(active_run.state or {})
        steers_wg = list(st_wg.get("queued_steers") or [])
        steers_wg.append(
            {
                "message_id": user_msg.id,
                "user_id": current_user.id,
                "content": payload.message,
                "selected_node_ids": list(effective_selected_node_ids),
                "focused_node_ids": list(clean_focused_node_ids),
                "turn_binding": binding,
                "selected_node_titles": selected_node_titles,
                "selected_group_ids": selected_group_ids,
                "character_ids": clean_character_ids,
                "style_card_ids": list(clean_style_card_ids),
                "style_titles": list(clean_style_titles),
                "comment_ids": clean_comment_ids,
                **steer_preferences([user_msg.metadata_json]),
                "point_anchor": payload.point_anchor,
                "viewport_rect": clean_viewport_rect,
                "attachments": list(clean_attachments),
                "annotations": list(clean_annotations),
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        now_wg = datetime.now(UTC)
        rcfg_wg = dict(st_wg.get("run_config") or {})
        if (payload.model or "").strip():
            rcfg_wg["model"] = eff_start_agent_model
            st_wg["run_config"] = rcfg_wg
        elif rcfg_wg.get("model"):
            resolved_wg_m = _resolve_effective_user_agent_model(current_user, str(rcfg_wg.get("model")))
            if resolved_wg_m != rcfg_wg.get("model"):
                rcfg_wg["model"] = resolved_wg_m
                st_wg["run_config"] = rcfg_wg
        st_wg["queued_steers"] = steers_wg
        st_wg["pending_wake_reason"] = "user_steer"
        st_wg["heartbeat_at"] = now_wg.isoformat()
        if client_ip:
            st_wg["client_ip"] = client_ip
        upd_wg = await db.execute(
            update(AgentRun)
            .where(AgentRun.id == active_run.id, AgentRun.status == "waiting_generation")
            .values(status="running", state=st_wg, updated_at=now_wg)
        )
        if (upd_wg.rowcount or 0) == 1:
            canvas.updated_at = datetime.now(UTC)
            await db.commit()
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="run.steer.queued",
                    canvas_id=canvas_id,
                    run_id=active_run.id,
                    thread_id=target_thread.id,
                    data={
                        "run_id": active_run.id,
                        "thread_id": target_thread.id,
                        "message_id": user_msg.id,
                        "content": payload.message,
                        **({"style_card_ids": list(clean_style_card_ids)} if clean_style_card_ids else {}),
                        **({"style_titles": list(clean_style_titles)} if clean_style_titles else {}),
                    },
                ),
            )
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job(
                    "job_run_reception",
                    active_run.id,
                    current_user.id,
                    "user_steer",
                    expected_epoch=int(st_wg.get("lease_epoch") or 0),
                )
            except Exception as exc:
                # Never kill a live `waiting_generation` Run on a transient Redis blip!
                # Restore `waiting_generation` (keeping `queued_steers` durable for cron wake) and return 503.
                try:
                    await db.execute(
                        update(AgentRun)
                        .where(AgentRun.id == active_run.id, AgentRun.status == "running")
                        .values(status="waiting_generation")
                    )
                    await db.commit()
                except Exception:
                    await db.rollback()
                raise HTTPException(status_code=503, detail=f"后台任务队列不可用: {exc}") from exc
            return ReceptionRunResponse(
                run_id=active_run.id,
                canvas_id=canvas_id,
                thread_id=target_thread.id,
                thread_title=target_thread.title,
                message_id=user_msg.id,
                status="running",
            )
        # Lost race to `_try_wake_run_if_ready` -> re-fetch and fall through to `queued_steers`
        refetch_wg = select(AgentRun).where(AgentRun.id == active_run.id).execution_options(populate_existing=True)
        if is_pg:
            refetch_wg = refetch_wg.with_for_update()
        active_run = await db.scalar(refetch_wg)

    if active_run is not None and active_run.status in ("planning", "running", "waiting_generation"):
        st = dict(active_run.state or {})
        steers = list(st.get("queued_steers") or [])
        steers.append(
            {
                "message_id": user_msg.id,
                "user_id": current_user.id,
                "content": payload.message,
                "selected_node_ids": list(effective_selected_node_ids),
                "focused_node_ids": list(clean_focused_node_ids),
                "turn_binding": binding,
                "selected_node_titles": selected_node_titles,
                "selected_group_ids": selected_group_ids,
                "character_ids": clean_character_ids,
                "style_card_ids": list(clean_style_card_ids),
                "style_titles": list(clean_style_titles),
                "comment_ids": clean_comment_ids,
                **steer_preferences([user_msg.metadata_json]),
                "point_anchor": payload.point_anchor,
                "viewport_rect": clean_viewport_rect,
                "attachments": list(clean_attachments),
                "annotations": list(clean_annotations),
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        rcfg_st = dict(st.get("run_config") or {})
        if (payload.model or "").strip():
            rcfg_st["model"] = eff_start_agent_model
            st["run_config"] = rcfg_st
        elif rcfg_st.get("model"):
            resolved_st_m = _resolve_effective_user_agent_model(current_user, str(rcfg_st.get("model")))
            if resolved_st_m != rcfg_st.get("model"):
                rcfg_st["model"] = resolved_st_m
                st["run_config"] = rcfg_st
        st["queued_steers"] = steers
        if client_ip:
            st["client_ip"] = client_ip
        active_run.state = st
        flag_modified(active_run, "state")
        canvas.updated_at = datetime.now(UTC)
        await db.commit()

        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="run.steer.queued",
                canvas_id=canvas_id,
                run_id=active_run.id,
                thread_id=target_thread.id,
                data={
                    "run_id": active_run.id,
                    "thread_id": target_thread.id,
                    "message_id": user_msg.id,
                    "content": payload.message,
                    **({"style_card_ids": list(clean_style_card_ids)} if clean_style_card_ids else {}),
                    **({"style_titles": list(clean_style_titles)} if clean_style_titles else {}),
                },
            ),
        )
        return ReceptionRunResponse(
            run_id=active_run.id,
            canvas_id=canvas_id,
            thread_id=target_thread.id,
            thread_title=target_thread.title,
            message_id=user_msg.id,
            status="queued",
        )

    # Serialize admission across threads/canvases without locking unrelated user profile writes.
    # Re-count in a new READ COMMITTED statement after acquiring the transaction-scoped lock.
    if is_pg:
        await db.scalar(select(func.pg_advisory_xact_lock(func.hashtextextended("lumen:run:" + current_user.id, 0))))
    active_count = await _count_user_live_active_runs(
        db,
        user_id=current_user.id,
        canvas_id=canvas_id,
        is_pg=is_pg,
    )

    if active_count >= MAX_ACTIVE_RUNS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail=f"你当前已有 {MAX_ACTIVE_RUNS_PER_USER} 个任务正在执行，请等待其中一个完成或先停止后再发起新任务。",
        )

    user_prefs = dict(current_user.preferences or {})
    run_kwargs: dict[str, Any] = {
        "canvas_id": canvas_id,
        "thread_id": target_thread.id,
        "goal": payload.message,
        "status": "planning",
        "state": {
            "run_config": {
                "requester_user_id": current_user.id,
                "trigger_message_id": user_msg.id,
                "client_id": payload.client_id,
                "model": eff_start_agent_model,
                "thinking_effort": payload.thinking_effort or user_prefs.get("agent_thinking_effort") or "auto",
                "web_search": (
                    bool(payload.web_search)
                    if payload.web_search is not None
                    else bool(user_prefs.get("agent_web_search", False))
                ),
                **({"mcp_connector_ids": list(clean_mcp_ids)} if clean_mcp_ids is not None else {}),
                "generation_mode": normalize_generation_mode(
                    next(
                        (
                            v
                            for v in (
                                payload.generation_mode,
                                (canvas.settings or {}).get("generation_mode"),
                                user_prefs.get("generation_mode"),
                            )
                            if v is not None and (not isinstance(v, str) or bool(v.strip()))
                        ),
                        "smart",
                    )
                ),
                "media_tier": payload.media_tier
                or (canvas.settings or {}).get("media_tier")
                or user_prefs.get("media_tier")
                or "auto",
                "budget_cny": user_prefs.get("agent_budget_cny"),
                "selected_node_ids": effective_selected_node_ids,
                "focused_node_ids": clean_focused_node_ids,
                "character_ids": clean_character_ids,
                "turn_binding": binding,
                "style_card_ids": clean_style_card_ids,
                "comment_ids": clean_comment_ids,
                "point_anchor": payload.point_anchor,
                "viewport_rect": clean_viewport_rect,
                "annotations": clean_annotations,
                "attachments": clean_attachments,
            },
            **({"client_ip": client_ip} if client_ip else {}),
        },
    }
    if hasattr(AgentRun, "agent_spec_version_id"):
        sb_mod = sys.modules.get("app.evals.sandbox_context")
        cand_spec_id = sb_mod.get_active_spec_version_id() if sb_mod is not None else None
        if cand_spec_id:
            spec_exists = await db.scalar(select(AgentSpecVersion.id).where(AgentSpecVersion.id == cand_spec_id))
            run_kwargs["agent_spec_version_id"] = spec_exists
        else:
            run_kwargs["agent_spec_version_id"] = None
    run = AgentRun(**run_kwargs)
    db.add(run)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(run)

    if (need_canvas_title or need_thread_title) and allow_auto_title:
        user_creds = current_user.provider_credentials if isinstance(current_user.provider_credentials, dict) else None
        with audit_scope(
            user_id=current_user.id,
            canvas_id=canvas_id,
            thread_id=target_thread.id,
            run_id=run.id,
            client_ip=client_ip,
            user_provider_credentials=user_creds,
        ):
            schedule_auto_title_generation(
                session_factory=get_session_factory(),
                canvas_id=canvas_id,
                thread_id=target_thread.id,
                first_message=payload.message,
                models=registry_for_user(current_user),
                update_canvas=need_canvas_title,
                update_thread=need_thread_title,
                fallback_thread_title=fallback_thread_title,
            )

    await clear_run_cancelled(run.id)
    try:
        pool = await get_arq_pool()
        await pool.enqueue_job("job_run_reception", run.id, current_user.id, _job_id=f"run_{run.id}_init")
    except Exception as exc:
        run.status = "failed"
        run.summary = f"后台队列连接失败: {exc}"
        await db.commit()
        raise HTTPException(status_code=503, detail=f"后台任务队列暂不可用: {exc}") from exc

    return ReceptionRunResponse(
        run_id=run.id,
        canvas_id=canvas_id,
        thread_id=target_thread.id,
        thread_title=target_thread.title,
        message_id=user_msg.id,
        status=run.status,
    )


class RunStopRequest(BaseModel):
    force: bool = False


async def _cancel_single_task_for_run(
    db: AsyncSession,
    *,
    canvas_id: str,
    run: AgentRun,
    task: TaskItem,
    cancel_msg: str = "用户已手动放弃该生成任务",
) -> dict[str, Any]:
    """Force-abandon a single pending/ready/running (including graceful-landing) TaskItem."""
    if task.status in ("completed", "failed", "cancelled"):
        if task.status == "cancelled":
            await _safe_set_task_cancelled(task.id)
        return {
            "status": task.status,
            "task_id": task.id,
            "run_id": run.id,
            "node_id": task.target_node_id,
            "already_terminal": True,
            "woke_run": False,
        }

    was_waiting_generation = run.status == "waiting_generation"
    pl = dict(task.result_payload or {})
    pl.pop("stop_after_land", None)
    pl["awaiting_approval"] = False
    pl["force_abandoned"] = True
    task.status = "cancelled"
    task.progress = 0
    task.error_message = cancel_msg
    task.result_payload = pl
    flag_modified(task, "result_payload")

    extra_updated_nodes: list[CanvasNode] = []
    target_node: CanvasNode | None = None
    if task.target_node_id:
        target_node = await db.get(CanvasNode, task.target_node_id)
        if target_node is not None and target_node.status in (
            "queued",
            "planning",
            "needs_review",
            "generating",
        ):
            target_node.status = _reset_cancelled_node_status(target_node)
            if target_node.status == "idle":
                stamp_node_skip_reason(target_node, "cancelled")
            extra_updated_nodes.append(target_node)

    await _cascade_cancel_dependents_and_sync_cost(
        db,
        run_id=run.id,
        canvas_id=canvas_id,
        failed_or_cancelled_ids={task.id},
        reason_prefix=f"前置任务「{task.title or '生成任务'}」已手动放弃",
        extra_updated_nodes=extra_updated_nodes or None,
        prune_cancelled_changeset=True,
    )

    await _safe_set_task_cancelled(task.id)

    if target_node is not None:
        t_skip_rsn = (target_node.config or {}).get("last_skip_reason")
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                run_id=run.id,
                node_id=target_node.id,
                data={
                    "status": target_node.status,
                    "progress": 0,
                    "message": cancel_msg,
                    "graceful_landing": False,
                    **({"last_skip_reason": t_skip_rsn} if t_skip_rsn else {}),
                },
            ),
        )
    await _safe_publish(
        canvas_id,
        CanvasEvent(
            type="task.item.updated",
            canvas_id=canvas_id,
            run_id=run.id,
            node_id=task.target_node_id,
            data={
                "task_id": task.id,
                "status": "cancelled",
                "progress": 0,
                "error": cancel_msg,
                "agent_name": pl.get("agent_name", "Agent"),
                "graceful_landing": False,
            },
        ),
    )

    woke_run = False
    if was_waiting_generation or run.status == "waiting_generation":
        woke_run = await _try_wake_run_if_ready(run.id)

    return {
        "status": "cancelled",
        "task_id": task.id,
        "run_id": run.id,
        "node_id": task.target_node_id,
        "node_status": target_node.status if target_node is not None else None,
        "already_terminal": False,
        "woke_run": woke_run,
    }


@router.post("/{canvas_id}/runs/{run_id}/stop")
async def stop_reception_run(
    canvas_id: str,
    run_id: str,
    force: bool = Query(default=False),
    payload: RunStopRequest | None = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    effective_force = bool(force or (payload is not None and payload.force))
    await begin_sqlite_canvas_write(db, canvas_id)

    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    r_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
    if is_pg:
        r_stmt = r_stmt.with_for_update()
    run = await db.scalar(r_stmt)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    if not await can_manage_canvas(db, canvas, current_user.id):
        _require_run_requester(run, current_user)

    # Never overwrite an already completed/failed/cancelled Run!
    if run.status in TERMINAL_RUN_STATUSES:
        landing_count = 0
        landing_titles: list[str] = []
        if run.status == "cancelled":
            candidate_tasks = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(
                            TaskItem.run_id == run.id,
                            TaskItem.status.in_(("running", "ready")),
                        )
                        .order_by(TaskItem.created_at.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            landing_tasks = [
                t
                for t in candidate_tasks
                if (t.result_payload or {}).get("stop_after_land")
                and (t.status == "running" or bool((t.result_payload or {}).get("provider_task_id")))
            ]
            if effective_force and candidate_tasks:
                force_msg = "用户已强制放弃等待"
                reset_nodes: list[CanvasNode] = []
                affected_nodes_by_id: dict[str, CanvasNode] = {}
                forced_ids: set[str] = set()
                for lt in candidate_tasks:
                    pl_lt = dict(lt.result_payload or {})
                    pl_lt.pop("stop_after_land", None)
                    pl_lt["force_abandoned"] = True
                    lt.status = "cancelled"
                    lt.progress = 0
                    lt.error_message = force_msg
                    lt.result_payload = pl_lt
                    flag_modified(lt, "result_payload")
                    forced_ids.add(lt.id)
                    if lt.target_node_id and lt.target_node_id not in affected_nodes_by_id:
                        nd = await db.get(CanvasNode, lt.target_node_id)
                        if nd is not None:
                            if nd.status in ("queued", "planning", "needs_review", "generating"):
                                nd.status = _reset_cancelled_node_status(nd)
                                if nd.status == "idle":
                                    stamp_node_skip_reason(nd, "cancelled")
                                reset_nodes.append(nd)
                            affected_nodes_by_id[nd.id] = nd
                await db.flush()

                st = dict(run.state or {})
                _refresh_changeset_node_timestamps(st, reset_nodes)
                edge_events: list[tuple[str, CanvasEvent]] = []
                await prune_task_journal(db, canvas_id, run.id, st, candidate_tasks, forced_ids, edge_events)
                run.state = st
                flag_modified(run, "state")
                cost_data = await sync_cancelled_run(db, run)
                await db.commit()

                for target, event in edge_events:
                    await _safe_publish(target, event)
                for lt in candidate_tasks:
                    await _safe_set_task_cancelled(lt.id)
                    await _safe_publish(
                        canvas_id,
                        CanvasEvent(
                            type="task.item.updated",
                            canvas_id=canvas_id,
                            run_id=run_id,
                            node_id=lt.target_node_id,
                            data={
                                "task_id": lt.id,
                                "status": "cancelled",
                                "progress": 0,
                                "error": force_msg,
                                "agent_name": (lt.result_payload or {}).get("agent_name", "Agent"),
                                "graceful_landing": False,
                            },
                        ),
                    )
                for nd in affected_nodes_by_id.values():
                    nd_skip_rsn = (nd.config or {}).get("last_skip_reason")
                    await _safe_publish(
                        canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=canvas_id,
                            run_id=run_id,
                            node_id=nd.id,
                            data={
                                "status": nd.status,
                                "progress": 0,
                                "message": force_msg,
                                "graceful_landing": False,
                                **({"last_skip_reason": nd_skip_rsn} if nd_skip_rsn else {}),
                            },
                        ),
                    )
                await _safe_publish(
                    canvas_id,
                    CanvasEvent(
                        type="run.cost",
                        canvas_id=canvas_id,
                        run_id=run_id,
                        thread_id=run.thread_id,
                        data=cost_data,
                    ),
                )
                return {
                    "status": run.status,
                    "run_id": run_id,
                    "landing_count": 0,
                    "landing_titles": [],
                    "abandoned_count": len(candidate_tasks),
                }
            landing_count = len(landing_tasks)
            landing_titles = [str(lt.title or "生成任务") for lt in landing_tasks[:6]]
        return {
            "status": run.status,
            "run_id": run_id,
            "landing_count": landing_count,
            "landing_titles": landing_titles,
        }

    cancel_events = await cancel_agent_run_in_tx(
        db,
        run,
        reason="manual_stop",
        actor_user_id=current_user.id,
        task_error_message="用户已强制放弃等待" if effective_force else "任务已手动停止",
        graceful_land_running=not effective_force,
        defer_run_cancel_redis=True,
    )
    await db.commit()
    try:
        from app.core.redis import set_run_cancelled

        await set_run_cancelled(run_id)
    except Exception:
        pass
    await flush_pending_user_revocations(db)

    landing_count = 0
    landing_titles: list[str] = []
    receipt: dict[str, Any] = {}
    for ev in cancel_events:
        if ev.type == "run.stopped" and isinstance(ev.data, dict):
            landing_count = int(ev.data.get("landing_count") or 0)
            landing_titles = list(ev.data.get("landing_titles") or [])
            receipt = {
                k: ev.data[k]
                for k in (
                    "stop_content",
                    "changeset_summary",
                    "selected_node_ids",
                    "cost_cny",
                    "cost_basis",
                    "cost_breakdown",
                    "has_unpriced",
                    "generation_outcomes",
                )
                if k in ev.data
            }
        await _safe_publish(ev.canvas_id, ev)
    return {
        **receipt,
        "status": "cancelled",
        "run_id": run_id,
        "landing_count": landing_count,
        "landing_titles": landing_titles,
    }


@router.post("/{canvas_id}/runs/{run_id}/tasks/{task_id}/cancel")
async def cancel_run_task(
    canvas_id: str,
    run_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Force-abandon a single stalled, queued, or graceful-landing generation task."""
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    r_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
    if is_pg:
        r_stmt = r_stmt.with_for_update()
    run = await db.scalar(r_stmt)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    if not await can_manage_canvas(db, canvas, current_user.id):
        _require_run_requester(run, current_user)

    task = await db.scalar(
        select(TaskItem)
        .where(TaskItem.id == task_id, TaskItem.run_id == run_id)
        .execution_options(populate_existing=True)
    )
    if task is None or task.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Task not found")

    return await _cancel_single_task_for_run(
        db,
        canvas_id=canvas_id,
        run=run,
        task=task,
    )


@router.get("/{canvas_id}/direct-jobs")
async def direct_job_statuses(
    canvas_id: str,
    requests: str = Query(min_length=1, max_length=5000),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, dict[str, str]]:
    """Read only the caller's own receipts. Missing is not evidence of success."""
    await get_accessible_canvas(db, canvas_id, current_user.id)
    ids = requests.split(",")
    if len(ids) > 50:
        raise HTTPException(400, "一次最多查询 50 个生成请求")
    rows = await db.execute(
        # Avoid transferring full node histories on every poll of unfinished work.
        select(DirectJob, CanvasNode.status, CanvasNode.version, case((DirectJob.status == "done", CanvasNode.output)))
        .join(CanvasNode, CanvasNode.id == DirectJob.node_id)
        .where(CanvasNode.canvas_id == canvas_id, DirectJob.user_id == current_user.id, DirectJob.request_id.in_(ids))
    )
    return {
        job.request_id: {
            "node_id": job.node_id,
            "job_id": job.id,
            "status": "superseded"
            if job.status == "done"
            and (status != "done" or job.result_hash != direct_jobs.output_digest(version, output or {}))
            else job.status,
        }
        for job, status, version, output in rows
    }


@router.post("/{canvas_id}/nodes/{node_id}/cancel-generation")
async def cancel_node_generation(
    canvas_id: str,
    node_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Node-level fallback to force-abandon any active or graceful-landing generation on a node."""
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    node = await db.get(CanvasNode, node_id)
    if node is None or node.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Node not found")

    # Serialize with successful output commits. A queued message has no
    # ability to revive a cancelled job, even after Redis restarts.
    selected = await db.scalar(
        select(DirectJob.id).where(DirectJob.node_id == node_id, DirectJob.status.in_(direct_jobs.ACTIVE))
    )
    if selected:
        locked = await direct_jobs.locked_node(db, node_id)
        if locked is None:
            raise HTTPException(404, "Node not found")
        manual = await direct_jobs.active_job(db, node_id)
        if manual is None or manual.id != selected:
            raise HTTPException(409, "任务已结束，请刷新后核对")
        if manual.user_id != current_user.id and not await can_manage_canvas(db, canvas, current_user.id):
            raise HTTPException(403, "仅发起人或管理者可取消本次生成")
        final = await direct_jobs.terminate(db, node_id, manual.id, "已取消生成", cancel=True)
        if not final:
            raise HTTPException(409, "生成状态已改变，请刷新")
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                node_id=node_id,
                data={
                    "status": final,
                    "progress": 0,
                    "message": "已取消生成",
                    **direct_jobs.event_owner(manual.id, manual.created_at),
                },
            ),
        )
        return {
            "status": "cancelled",
            "node_id": node_id,
            "node_status": final,
            "cancelled_task_ids": [],
            "woke_run": False,
        }

    active_rows = list(
        (
            await db.execute(
                select(TaskItem.id, TaskItem.run_id)
                .where(
                    TaskItem.canvas_id == canvas_id,
                    TaskItem.target_node_id == node_id,
                    TaskItem.status.in_(("running", "ready", "pending")),
                )
                .order_by(TaskItem.created_at.desc())
            )
        ).all()
    )

    can_manage = await can_manage_canvas(db, canvas, current_user.id)
    if active_rows and not can_manage:
        for _, rid in active_rows:
            r_chk = await db.get(AgentRun, rid)
            if r_chk is not None:
                _require_run_requester(r_chk, current_user)

    cancelled_task_ids: list[str] = []
    any_woke = False
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    for tid, rid in active_rows:
        r_stmt = select(AgentRun).where(AgentRun.id == rid).execution_options(populate_existing=True)
        if is_pg:
            r_stmt = r_stmt.with_for_update()
        run_obj = await db.scalar(r_stmt)
        task_obj = await db.scalar(
            select(TaskItem).where(TaskItem.id == tid, TaskItem.run_id == rid).execution_options(populate_existing=True)
        )
        if run_obj is None or task_obj is None:
            continue
        res = await _cancel_single_task_for_run(
            db,
            canvas_id=canvas_id,
            run=run_obj,
            task=task_obj,
        )
        if not res.get("already_terminal"):
            cancelled_task_ids.append(tid)
        if res.get("woke_run"):
            any_woke = True

    # Do not let a stale legacy cancellation reset a newer queued job.
    if not cancelled_task_ids:
        await direct_jobs.locked_node(db, node_id)
        if await direct_jobs.active_job(db, node_id):
            raise HTTPException(409, "已有新任务，请刷新后核对")

    # P1-5: Signal any in-flight manual `job_execute_node_direct` worker via Redis cancel marker.
    try:
        rds = get_redis()
        raw_nonce = await rds.get(f"lumen:node_direct_nonce:{node_id}")
        active_nonce = (
            raw_nonce.decode("utf-8", errors="ignore").strip()
            if isinstance(raw_nonce, bytes)
            else str(raw_nonce or "").strip()
        )
        if active_nonce:
            await rds.set(f"lumen:cancel:node_direct:{node_id}:{active_nonce}", "1", ex=600)
        elif not cancelled_task_ids:
            await rds.set(f"lumen:cancel:node_direct:{node_id}", "1", ex=120)
    except Exception as exc:
        if not cancelled_task_ids:
            raise HTTPException(503, "未确认取消，请稍后核对任务状态") from exc

    fresh_node = await db.scalar(
        select(CanvasNode).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
    )
    final_node_status = fresh_node.status if fresh_node is not None else node.status
    if not cancelled_task_ids and fresh_node is not None:
        if fresh_node.status in ("generating", "queued", "planning", "needs_review"):
            fresh_node.status = _reset_cancelled_node_status(fresh_node)
            if fresh_node.status == "idle":
                stamp_node_skip_reason(fresh_node, "cancelled")
            final_node_status = fresh_node.status
            await db.commit()
        f_skip_rsn = (fresh_node.config or {}).get("last_skip_reason")
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                node_id=fresh_node.id,
                data={
                    "status": final_node_status,
                    "progress": 0,
                    "message": "已取消生成",
                    "graceful_landing": False,
                    **({"last_skip_reason": f_skip_rsn} if f_skip_rsn else {}),
                },
            ),
        )

    return {
        "status": "cancelled",
        "node_id": node_id,
        "node_status": final_node_status,
        "cancelled_task_ids": cancelled_task_ids,
        "woke_run": any_woke,
    }


@router.post("/{canvas_id}/runs/{run_id}/approve")
@router.post("/{canvas_id}/reception/runs/{run_id}/approve")
async def approve_reception_run(
    canvas_id: str,
    run_id: str,
    payload: RunBatchApproveRequest | None = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    approve_canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")

    run = await db.get(AgentRun, run_id)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    _require_run_requester(run, current_user)
    run_state_dict = run.state if isinstance(run.state, dict) else {}
    run_cfg_dict = run_state_dict.get("run_config") if isinstance(run_state_dict.get("run_config"), dict) else {}
    eff_approve_agent_model = _resolve_effective_user_agent_model(
        current_user,
        run_state_dict.get("model") or run_cfg_dict.get("model") or (current_user.preferences or {}).get("agent_model"),
    )
    require_user_credentials_for_generation(
        current_user,
        requires_agent=True,
        model_spec=str(eff_approve_agent_model),
    )

    # Guard video model overrides in `task_models` against hard per-model limits
    # (e.g. Flash 10/5/5 + no 1080p/4K/draft; Seedance 2.0 9/3/3 + <=15s + no mov/draft/pure-audio)
    clean_task_models = (
        {
            str(k).strip(): str(v).strip()
            for k, v in (payload.task_models or {}).items()
            if str(k or "").strip() and str(v or "").strip()
        }
        if payload is not None and payload.task_models
        else {}
    )
    clean_task_params = sanitize_approval_task_params(payload.task_params if payload is not None else None)
    if run.status != "waiting_approval":
        if payload and payload.reviewed_tasks is not None:
            raise HTTPException(409, "审批状态已变化，请刷新后重新核对")
        return {"status": run.status, "run_id": run_id, "approved_task_ids": []}
    approved = payload.approved_task_ids if payload is not None else None
    skipped = payload.skipped_task_ids if payload is not None else None
    initial = await load_scope(db, run, approved, skipped, lock=False)
    revision = initial.revision()
    cand_nodes_by_id = initial.nodes
    candidate_tasks = initial.approved
    pending_video_clamps: list[tuple[TaskItem, CanvasNode | None, str]] = []
    pending_image_clamps: list[tuple[TaskItem, CanvasNode | None]] = []
    if candidate_tasks:
        media_checks: list[tuple[TaskItem, CanvasNode | None, str, str, dict[str, Any], bool]] = []
        target_node_ids: list[str] = []
        for pt in candidate_tasks:
            pl_ov = dict(pt.result_payload or {})
            nd_ov = cand_nodes_by_id.get(pt.target_node_id) if pt.target_node_id else None
            eff_mod = nd_ov.node_type if nd_ov is not None else str(pl_ov.get("modality") or "").strip().lower()
            if eff_mod not in ("image", "video", "audio"):
                continue
            explicit_override_raw = clean_task_models.get(pt.id)
            param_override_pt = clean_task_params.get(pt.id)
            canvas_node_model_raw = (nd_ov.config or {}).get("model") if nd_ov is not None else None
            norm_canvas_m, _ = (
                normalize_node_model_spec(eff_mod, canvas_node_model_raw) if canvas_node_model_raw else (None, None)
            )
            raw_orig_task_m = str(pl_ov.get("model_spec") or "").strip()
            orig_task_m = (
                (normalize_node_model_spec(eff_mod, raw_orig_task_m)[0] or raw_orig_task_m) if raw_orig_task_m else ""
            )

            validate_full_override = False
            if explicit_override_raw:
                norm_m, m_err = normalize_node_model_spec(eff_mod, explicit_override_raw)
                if m_err is not None or not norm_m:
                    raise HTTPException(
                        status_code=400,
                        detail=m_err or f"无效的模型规格: {explicit_override_raw}",
                    )
                require_user_credentials_for_generation(current_user, modality=eff_mod, model_spec=norm_m)
                validate_full_override = True
            elif norm_canvas_m and norm_canvas_m != orig_task_m:
                norm_m = norm_canvas_m
                require_user_credentials_for_generation(current_user, modality=eff_mod, model_spec=norm_m)
                validate_full_override = True
            else:
                eff_m = norm_canvas_m or orig_task_m
                if param_override_pt and eff_m:
                    norm_m = eff_m
                    validate_full_override = True
                elif eff_mod == "video" and eff_m in ("kling:kling-v3", "kling:kling-4.5-preview"):
                    norm_m = eff_m
                    validate_full_override = False
                else:
                    continue

            ncfg_ov = dict(nd_ov.config or {}) if nd_ov is not None else {}
            norm_param_override_pt = normalize_modality_approval_param_patch(eff_mod, param_override_pt)
            merged_p = {
                **dict(pl_ov.get("params") or {}),
                **dict(ncfg_ov.get("params") or {}),
                **norm_param_override_pt,
            }
            media_checks.append((pt, nd_ov, eff_mod, norm_m, merged_p, validate_full_override))
            if nd_ov is not None:
                target_node_ids.append(nd_ov.id)

        if media_checks:
            edges_rows: list[CanvasEdge] = []
            src_by_id: dict[str, CanvasNode] = dict(cand_nodes_by_id)
            if target_node_ids:
                edges_rows = list(
                    (
                        await db.scalars(
                            select(CanvasEdge).where(
                                CanvasEdge.canvas_id == canvas_id,
                                CanvasEdge.target_node_id.in_(target_node_ids),
                            )
                        )
                    ).all()
                )
                missing_src_ids = list(
                    {e.source_node_id for e in edges_rows if e.source_node_id and e.source_node_id not in src_by_id}
                )
                if missing_src_ids:
                    src_nodes = list(
                        (
                            await db.scalars(
                                select(CanvasNode).where(
                                    CanvasNode.canvas_id == canvas_id,
                                    CanvasNode.id.in_(missing_src_ids),
                                )
                            )
                        ).all()
                    )
                    for sn_r in src_nodes:
                        src_by_id[sn_r.id] = sn_r

            has_audio_media_check = any(
                eff_m_chk == "audio" and v_full for _, _, eff_m_chk, _, _, v_full in media_checks
            )
            u_creds_ov: dict[str, str] = read_user_credentials(current_user) if has_audio_media_check else {}
            eff_set_ov = (
                (getattr(registry_for_user(current_user), "settings", None) or get_settings())
                if has_audio_media_check
                else None
            )
            has_volc_speech_ov = bool(
                has_audio_media_check
                and (
                    str(
                        u_creds_ov.get("volcengine_speech_api_key")
                        or getattr(eff_set_ov, "volcengine_speech_api_key", "")
                        or ""
                    ).strip()
                    or (
                        str(
                            u_creds_ov.get("volcengine_speech_app_id")
                            or getattr(eff_set_ov, "volcengine_speech_app_id", "")
                            or ""
                        ).strip()
                        and str(
                            u_creds_ov.get("volcengine_speech_access_token")
                            or getattr(eff_set_ov, "volcengine_speech_access_token", "")
                            or ""
                        ).strip()
                    )
                )
            )
            volc_icl_slot_ov = (
                str(
                    u_creds_ov.get("volcengine_icl_speaker_id")
                    or getattr(eff_set_ov, "volcengine_icl_speaker_id", "")
                    or ""
                ).strip()
                if has_audio_media_check
                else ""
            )

            approve_char_cards_loaded = False
            approve_char_cards: list[dict[str, Any]] = []

            async def _get_approve_char_cards(task: TaskItem | None = None) -> list[dict[str, Any]]:
                nonlocal approve_char_cards_loaded, approve_char_cards
                if not approve_char_cards_loaded:
                    approve_char_cards_loaded = True
                    fld_cards_ov: list[dict[str, Any]] = []
                    if approve_canvas.folder_id:
                        fld_ov = await db.get(CanvasFolder, approve_canvas.folder_id)
                        if fld_ov is not None:
                            fld_cards_ov = [
                                dict(c)
                                for c in list((fld_ov.settings or {}).get("character_cards") or [])
                                if isinstance(c, dict)
                            ]
                    cvs_cards_ov = [
                        dict(c)
                        for c in list((approve_canvas.settings or {}).get("character_cards") or [])
                        if isinstance(c, dict)
                    ]
                    approve_char_cards = merge_character_cards(fld_cards_ov, cvs_cards_ov)
                literal = (task.result_payload or {}).get("literal_character_ids") if task else None
                return exclude_literal_characters(approve_char_cards, literal)

            vcl_rows_by_id_ov: dict[str, UserVoiceClone | None] = {}
            if has_audio_media_check:
                candidate_vcl_ids_ov: set[str] = set()
                needs_card_vcl_preload = False
                for _, _, eff_m_chk, norm_m_chk, mp_chk, v_full_chk in media_checks:
                    if eff_m_chk != "audio" or not v_full_chk:
                        continue
                    has_direct_vc_chk = False
                    for vk_chk in ("voice_clone_id", "voice_id", "speaker_id"):
                        vtok_chk = str(mp_chk.get(vk_chk) or "").strip()
                        if vtok_chk.lower().startswith("vcl_"):
                            candidate_vcl_ids_ov.add(vtok_chk)
                            has_direct_vc_chk = True
                        elif vk_chk in ("voice_clone_id", "speaker_id") and vtok_chk:
                            has_direct_vc_chk = True
                        elif vk_chk == "voice_id" and vtok_chk.startswith(
                            ("cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_")
                        ):
                            has_direct_vc_chk = True
                    if str(mp_chk.get("voice_reference_audio_url") or "").strip():
                        has_direct_vc_chk = True
                    if is_voice_clone_audio_model(norm_m_chk) and not has_direct_vc_chk:
                        needs_card_vcl_preload = True
                if needs_card_vcl_preload:
                    for cc_ov in await _get_approve_char_cards():
                        for cc_vk in ("voice_clone_id", "voice_id"):
                            cc_vtok = str(cc_ov.get(cc_vk) or "").strip()
                            if cc_vtok.lower().startswith("vcl_"):
                                candidate_vcl_ids_ov.add(cc_vtok)
                if candidate_vcl_ids_ov:
                    vcl_fetched_ov = (
                        await db.scalars(
                            select(UserVoiceClone).where(
                                UserVoiceClone.id.in_(list(candidate_vcl_ids_ov)),
                                UserVoiceClone.user_id == current_user.id,
                                UserVoiceClone.status == "ready",
                            )
                        )
                    ).all()
                    for r_vcl in vcl_fetched_ov:
                        vcl_rows_by_id_ov[r_vcl.id] = r_vcl
                    for miss_vid in candidate_vcl_ids_ov:
                        vcl_rows_by_id_ov.setdefault(miss_vid, None)

            for pt, nd_ov, eff_mod, norm_m, merged_p, validate_full_override in media_checks:
                nd_label = ((nd_ov.title if nd_ov is not None else "") or pt.title or pt.id).strip()
                eff_prompt_ov = (
                    str(pt.instruction or "").strip()
                    or str(((nd_ov.config or {}).get("prompt") if nd_ov is not None else "") or "").strip()
                )
                if validate_full_override and not eff_prompt_ov:
                    if not allows_empty_generation_prompt(eff_mod, norm_m, merged_p):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"节点「{nd_label}」当前提示词为空，无法切换至需要文本提示词的模型"
                                f"（{format_node_model_label(norm_m) or norm_m}），请先补充提示词后再切换。"
                            ),
                        )

                img_keys: set[str] = set()
                vid_keys: set[str] = set()
                aud_keys: set[str] = set()
                img_aliases: dict[str, str] = {}
                vid_aliases: dict[str, str] = {}
                aud_aliases: dict[str, str] = {}
                frame_edge_canon_keys: set[str] = set()
                frame_edge_img_aliases: dict[str, str] = {}
                has_first_frame_edge = False
                has_last_frame_edge = False
                last_frame_edge_tokens: set[str] = set()
                frame_edge_count = 0
                if nd_ov is not None:
                    for e in edges_rows:
                        if e.target_node_id != nd_ov.id or _is_derived_provenance_edge(e):
                            continue
                        slot_norm, _ = normalize_edge_slot((e.edge_meta or {}).get("slot"))
                        sn = src_by_id.get(e.source_node_id)
                        s_type = str(sn.node_type or "").strip().lower() if sn is not None else ""
                        if (
                            eff_mod == "video"
                            and slot_norm in ("first_frame", "last_frame")
                            and sn is not None
                            and s_type in ("image", "video")
                        ):
                            frame_edge_count += 1
                            if slot_norm == "first_frame":
                                has_first_frame_edge = True
                            elif slot_norm == "last_frame":
                                has_last_frame_edge = True
                                last_frame_edge_tokens.update({sn.id, f"node://{sn.id}"})
                                sn_out_lf = dict(sn.output or {})
                                for lf_uk in ("url", "last_frame_url"):
                                    lf_uv = str(sn_out_lf.get(lf_uk) or "").strip()
                                    if lf_uv:
                                        last_frame_edge_tokens.add(lf_uv)
                                if (sn.title or "").strip():
                                    last_frame_edge_tokens.add((sn.title or "").strip())
                            if s_type == "image":
                                sn_url_f = str((sn.output or {}).get("url") or "").strip()
                                canon_key_f = sn_url_f or sn.id
                                sn_title_f = (sn.title or "").strip()
                                frame_edge_canon_keys.add(canon_key_f)
                                frame_edge_img_aliases[sn.id] = canon_key_f
                                frame_edge_img_aliases[f"node://{sn.id}"] = canon_key_f
                                if sn_url_f:
                                    frame_edge_img_aliases[sn_url_f] = canon_key_f
                                if sn_title_f:
                                    frame_edge_img_aliases[sn_title_f] = canon_key_f
                                    frame_edge_img_aliases[sn_title_f.lower()] = canon_key_f
                            continue
                        if sn is None:
                            continue
                        sn_url = str((sn.output or {}).get("url") or "").strip()
                        canon_key = sn_url or sn.id
                        sn_title = (sn.title or "").strip()
                        target_keys: set[str] | None = None
                        target_aliases: dict[str, str] | None = None
                        if s_type == "image":
                            target_keys, target_aliases = img_keys, img_aliases
                        elif s_type == "video":
                            target_keys, target_aliases = vid_keys, vid_aliases
                        elif s_type == "audio":
                            target_keys, target_aliases = aud_keys, aud_aliases
                        if target_keys is not None and target_aliases is not None:
                            target_keys.add(canon_key)
                            target_aliases[sn.id] = canon_key
                            target_aliases[f"node://{sn.id}"] = canon_key
                            if sn_url:
                                target_aliases[sn_url] = canon_key
                            if sn_title:
                                target_aliases[sn_title] = canon_key
                                target_aliases[sn_title.lower()] = canon_key

                param_ref_specs: tuple[tuple[tuple[str, ...], set[str], dict[str, str]], ...] = (
                    (
                        ("reference_images", "reference_image_url", "image_url")
                        if eff_mod in ("image", "audio")
                        else ("reference_images",),
                        img_keys,
                        img_aliases,
                    ),
                    (
                        ("reference_videos", "reference_video_url") if eff_mod == "audio" else ("reference_videos",),
                        vid_keys,
                        vid_aliases,
                    ),
                    (
                        ("reference_audios", "reference_audio_urls", "reference_audio_url")
                        if eff_mod == "audio"
                        else ("reference_audios",),
                        aud_keys,
                        aud_aliases,
                    ),
                )
                for param_keys, mod_keys, mod_aliases in param_ref_specs:
                    for param_key in param_keys:
                        raw_val = merged_p.get(param_key)
                        if isinstance(raw_val, list):
                            raw_tokens = raw_val
                        elif isinstance(raw_val, str) and raw_val.strip():
                            raw_tokens = [raw_val]
                        else:
                            continue
                        for raw_tok in raw_tokens:
                            tok = str(raw_tok or "").strip()
                            if not tok:
                                continue
                            if tok.startswith(("asset://", "asset-")):
                                norm_ark = normalize_ark_asset_id(tok)
                                if norm_ark:
                                    mod_keys.add(norm_ark)
                                continue
                            if mod_keys is img_keys and frame_edge_canon_keys:
                                clean_ftok = tok.lstrip("@").strip("[]「」【】").strip()
                                if clean_ftok.startswith("node://"):
                                    clean_ftok = clean_ftok[7:].strip()
                                f_mapped = (
                                    frame_edge_img_aliases.get(tok)
                                    or frame_edge_img_aliases.get(clean_ftok)
                                    or frame_edge_img_aliases.get(clean_ftok.lower())
                                )
                                if (
                                    f_mapped is not None
                                    or tok in frame_edge_canon_keys
                                    or clean_ftok in frame_edge_canon_keys
                                ):
                                    continue
                            mapped = mod_aliases.get(tok)
                            if mapped is None:
                                clean_tok = tok.lstrip("@").strip("[]「」【】").strip()
                                if clean_tok.startswith("node://"):
                                    clean_tok = clean_tok[7:].strip()
                                mapped = mod_aliases.get(clean_tok) or mod_aliases.get(clean_tok.lower())
                            mod_keys.add(mapped if mapped is not None else tok)

                check_params = dict(merged_p)
                if isinstance(check_params.get("reference_images"), list):
                    check_params["reference_images"] = list(img_keys)
                if isinstance(check_params.get("reference_videos"), list):
                    check_params["reference_videos"] = list(vid_keys)
                if isinstance(check_params.get("reference_audios"), list):
                    check_params["reference_audios"] = list(aud_keys)
                if eff_mod == "image":
                    if (
                        "prompt" not in check_params
                        and nd_ov is not None
                        and str((nd_ov.config or {}).get("prompt") or "").strip()
                    ):
                        check_params["prompt"] = str((nd_ov.config or {}).get("prompt") or "").strip()
                    if len(img_keys) == 1 and not check_params.get("source_mime_type"):
                        inferred_src_mime = ""
                        if nd_ov is not None:
                            for e in edges_rows:
                                if e.target_node_id == nd_ov.id and not _is_derived_provenance_edge(e):
                                    sn_i = src_by_id.get(e.source_node_id)
                                    if sn_i is not None and sn_i.node_type == "image":
                                        s_out_i = dict(sn_i.output or {})
                                        sm = str(s_out_i.get("mime_type") or "").strip()
                                        if sm:
                                            inferred_src_mime = sm
                                        if "source_has_alpha" not in check_params and isinstance(
                                            s_out_i.get("has_alpha"), bool
                                        ):
                                            check_params["source_has_alpha"] = s_out_i["has_alpha"]
                                        break
                        if not inferred_src_mime:
                            sole_img_ref = next(iter(img_keys), "")
                            raw_ref_list = merged_p.get("reference_images")
                            if (
                                not sole_img_ref.startswith(("data:", "http://", "https://", "/"))
                                and isinstance(raw_ref_list, list)
                                and len(raw_ref_list) == 1
                            ):
                                sole_img_ref = str(raw_ref_list[0] or "").strip()
                            ref_low = sole_img_ref.lower()
                            if ref_low.startswith("data:"):
                                hdr = ref_low.split(",", 1)[0]
                                mime_part = hdr[5:].split(";", 1)[0].strip()
                                if mime_part.startswith("image/"):
                                    inferred_src_mime = "image/jpeg" if mime_part == "image/jpg" else mime_part
                            else:
                                clean_ref_path = ref_low.split("?", 1)[0].split("#", 1)[0]
                                if clean_ref_path.endswith((".jpg", ".jpeg")):
                                    inferred_src_mime = "image/jpeg"
                                elif clean_ref_path.endswith(".webp"):
                                    inferred_src_mime = "image/webp"
                                elif clean_ref_path.endswith(".png"):
                                    inferred_src_mime = "image/png"
                        if inferred_src_mime:
                            check_params["source_mime_type"] = inferred_src_mime
                    if validate_full_override:
                        pl_im_d_pre = dict(pt.result_payload or {})
                        has_img_refs_chk = bool(
                            img_keys
                            or str(check_params.get("mask_url") or check_params.get("annotated_ref_url") or "").strip()
                            or (
                                isinstance(check_params.get("_ephemeral_inpaint"), dict)
                                and check_params["_ephemeral_inpaint"].get("mask_url")
                            )
                            or (
                                isinstance(pl_im_d_pre.get("ephemeral_inpaint"), dict)
                                and pl_im_d_pre["ephemeral_inpaint"].get("mask_url")
                            )
                        )
                        if not has_img_refs_chk and "wan2.7-image" in norm_m.lower().replace("_", "-"):
                            cards_im_ov = await _get_approve_char_cards(pt)
                            if cards_im_ov:
                                pl_im_d = dict(pt.result_payload or {})
                                exp_cids_im = list(
                                    dict.fromkeys(
                                        _as_str_list(pl_im_d.get("explicit_character_ids"))
                                        + _as_str_list(check_params.get("character_ids"))
                                        + _as_str_list(check_params.get("_explicit_character_ids"))
                                    )
                                )
                                matched_im_cards = match_character_cards_in_prompt(
                                    eff_prompt_ov,
                                    cards_im_ov,
                                    explicit_ids=exp_cids_im or None,
                                )
                                for mc_im in matched_im_cards:
                                    if isinstance(mc_im, dict) and (
                                        any(str(u or "").strip() for u in list(mc_im.get("reference_image_urls") or []))
                                        or any(
                                            str(sid or "").strip() and (nd_ov is None or str(sid).strip() != nd_ov.id)
                                            for sid in list(mc_im.get("source_node_ids") or [])
                                        )
                                    ):
                                        has_img_refs_chk = True
                                        break
                        if should_clamp_image_4k_to_2k_for_override(norm_m, has_reference_images=has_img_refs_chk):
                            if clamp_image_4k_params_in_place(check_params):
                                pending_image_clamps.append((pt, nd_ov))
                    ok_down, down_reason = can_downgrade_image_model(
                        norm_m,
                        ref_image_count=len(img_keys),
                        params=check_params,
                    )
                elif eff_mod == "video":
                    if norm_m in ("kling:kling-v3", "kling:kling-4.5-preview"):
                        raw_vmode_kl = (
                            str(check_params.get("omni_reference_task_type") or check_params.get("video_mode") or "")
                            .strip()
                            .lower()
                        )
                        raw_ff_kl = (
                            str(merged_p.get("first_frame_url") or merged_p.get("first_frame") or "").strip()
                            if raw_vmode_kl not in ("edit", "extend")
                            else ""
                        )
                        raw_lf_kl = (
                            str(merged_p.get("last_frame_url") or merged_p.get("last_frame") or "").strip()
                            if raw_vmode_kl not in ("edit", "extend")
                            else ""
                        )
                        if has_last_frame_edge or raw_lf_kl:
                            lf_all_toks = set(last_frame_edge_tokens)
                            if raw_lf_kl:
                                lf_all_toks.add(raw_lf_kl)
                            valid_ff_param_kl = bool(
                                raw_ff_kl
                                and not raw_ff_kl.lower().startswith(("asset://", "asset-"))
                                and raw_ff_kl not in lf_all_toks
                            )
                            has_any_ff_kl = bool(
                                has_first_frame_edge
                                or valid_ff_param_kl
                                or any(
                                    k not in lf_all_toks and not k.lower().startswith(("asset://", "asset-"))
                                    for k in img_keys
                                )
                            )
                            if not has_any_ff_kl:
                                cards_kl = await _get_approve_char_cards(pt)
                                if cards_kl:
                                    pl_kl_d = dict(pt.result_payload or {})
                                    exp_cids_kl = list(
                                        dict.fromkeys(
                                            _as_str_list(pl_kl_d.get("explicit_character_ids"))
                                            + _as_str_list(check_params.get("character_ids"))
                                            + _as_str_list(check_params.get("_explicit_character_ids"))
                                        )
                                    )
                                    matched_kl_cards = match_character_cards_in_prompt(
                                        eff_prompt_ov,
                                        cards_kl,
                                        explicit_ids=exp_cids_kl or None,
                                    )
                                    for mc_kl in matched_kl_cards:
                                        if not isinstance(mc_kl, dict):
                                            continue
                                        if any(
                                            str(u or "").strip()
                                            and not str(u).strip().lower().startswith(("asset://", "asset-"))
                                            and str(u).strip() not in lf_all_toks
                                            for u in list(mc_kl.get("reference_image_urls") or [])
                                        ) or any(
                                            str(sid or "").strip()
                                            and (nd_ov is None or str(sid).strip() != nd_ov.id)
                                            and str(sid).strip() not in lf_all_toks
                                            for sid in list(mc_kl.get("source_node_ids") or [])
                                        ):
                                            has_any_ff_kl = True
                                            break
                            if not has_any_ff_kl:
                                raise HTTPException(
                                    status_code=400,
                                    detail=(
                                        "可灵 Kling 3.0 / 4.5 使用尾帧（last_frame）时必须同时绑定首帧画面"
                                        "（first_frame），请补充首帧或改连至首帧槽位"
                                    ),
                                )
                    if not validate_full_override:
                        continue
                    if has_first_frame_edge and not check_params.get("first_frame_url"):
                        check_params["first_frame_url"] = "__connected_frame__"
                    if has_last_frame_edge and not check_params.get("last_frame_url"):
                        check_params["last_frame_url"] = "__connected_last_frame__"
                    ok_down, down_reason = can_downgrade_video_model(
                        norm_m,
                        ref_image_count=len(img_keys) + frame_edge_count,
                        ref_video_count=len(vid_keys),
                        ref_audio_count=len(aud_keys),
                        params=check_params,
                    )
                    if ok_down:
                        pending_video_clamps.append((pt, nd_ov, norm_m))
                else:
                    if has_volc_speech_ov and volc_icl_slot_ov.startswith("S_"):
                        check_params["_has_default_volc_icl_slot"] = True

                    if len(aud_keys) == 0 and is_voice_clone_audio_model(norm_m):
                        has_direct_vc_param = bool(
                            str(check_params.get("voice_reference_audio_url") or "").strip()
                            or str(check_params.get("voice_clone_id") or "").strip()
                            or str(check_params.get("speaker_id") or "").strip()
                            or str(check_params.get("voice_id") or "")
                            .strip()
                            .startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_"))
                        )
                        if not has_direct_vc_param:
                            cards_ov = await _get_approve_char_cards(pt)
                            if cards_ov:
                                pl_ov_d = dict(pt.result_payload or {})
                                exp_cids_ov = list(
                                    dict.fromkeys(
                                        _as_str_list(pl_ov_d.get("explicit_character_ids"))
                                        + _as_str_list(check_params.get("character_ids"))
                                        + _as_str_list(check_params.get("_explicit_character_ids"))
                                    )
                                )
                                matched_ov_cards = match_character_cards_in_prompt(
                                    eff_prompt_ov,
                                    cards_ov,
                                    explicit_ids=exp_cids_ov or None,
                                )
                                for mc_ov in matched_ov_cards:
                                    if not isinstance(mc_ov, dict):
                                        continue
                                    mc_vref = str(mc_ov.get("voice_reference_audio_url") or "").strip()
                                    mc_vcl = str(mc_ov.get("voice_clone_id") or "").strip()
                                    mc_vid = str(mc_ov.get("voice_id") or "").strip()
                                    if mc_vref and not check_params.get("voice_reference_audio_url"):
                                        check_params["voice_reference_audio_url"] = mc_vref
                                    if mc_vcl and not check_params.get("voice_clone_id"):
                                        check_params["voice_clone_id"] = mc_vcl
                                    if mc_vid.startswith(
                                        (
                                            "vcl_",
                                            "cosyvoice-",
                                            "qwen-tts-vc-",
                                            "qwen3-tts-vc-",
                                            "S_",
                                        )
                                    ) and (
                                        not str(check_params.get("voice_id") or "").strip()
                                        or str(check_params.get("voice_id") or "").strip().lower() == "auto"
                                    ):
                                        check_params["voice_id"] = mc_vid
                                    if (
                                        check_params.get("voice_reference_audio_url")
                                        or check_params.get("voice_clone_id")
                                        or str(check_params.get("voice_id") or "").startswith(
                                            (
                                                "vcl_",
                                                "cosyvoice-",
                                                "qwen-tts-vc-",
                                                "qwen3-tts-vc-",
                                                "S_",
                                            )
                                        )
                                    ):
                                        break

                    raw_vcl_ov = next(
                        (
                            tok
                            for tok in (
                                str(check_params.get("voice_clone_id") or "").strip(),
                                str(check_params.get("voice_id") or "").strip(),
                                str(check_params.get("speaker_id") or "").strip(),
                            )
                            if tok.lower().startswith("vcl_")
                        ),
                        "",
                    )
                    if raw_vcl_ov:
                        if raw_vcl_ov not in vcl_rows_by_id_ov:
                            vcl_rows_by_id_ov[raw_vcl_ov] = await db.scalar(
                                select(UserVoiceClone).where(
                                    UserVoiceClone.id == raw_vcl_ov,
                                    UserVoiceClone.user_id == current_user.id,
                                    UserVoiceClone.status == "ready",
                                )
                            )
                        row_vcl_ov = vcl_rows_by_id_ov[raw_vcl_ov]
                        check_params["_vcl_db_compatible"] = vcl_row_matches_target_audio_model(row_vcl_ov, norm_m)
                    ok_down, down_reason = can_downgrade_audio_model(
                        norm_m,
                        ref_image_count=len(img_keys),
                        ref_video_count=len(vid_keys),
                        ref_audio_count=len(aud_keys),
                        params=check_params,
                    )
                if not ok_down:
                    raise HTTPException(
                        status_code=400,
                        detail=f"节点「{nd_label}」无法切换至所选模型：{down_reason}",
                    )

    # Expensive credential and media checks happen before the short write transaction.
    try:
        prepared = await load_scope(db, run, approved, skipped, lock=True)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if prepared.revision() != revision:
        raise HTTPException(status_code=409, detail="待审批任务或节点配置已变化，请刷新后重新确认")
    _require_run_requester(run, current_user)

    for pt_cl, nd_cl, norm_vid_m in pending_video_clamps:
        pl_cl = dict(pt_cl.result_payload or {})
        if isinstance(pl_cl.get("params"), dict):
            pl_p_cl = dict(pl_cl["params"])
            clamp_video_params_for_model(norm_vid_m, pl_p_cl)
            pl_cl["params"] = pl_p_cl
            pt_cl.result_payload = pl_cl
            flag_modified(pt_cl, "result_payload")
        if nd_cl is not None and isinstance((nd_cl.config or {}).get("params"), dict):
            ncfg_cl = dict(nd_cl.config or {})
            np_cl = dict(ncfg_cl.get("params") or {})
            clamp_video_params_for_model(norm_vid_m, np_cl)
            ncfg_cl["params"] = np_cl
            nd_cl.config = ncfg_cl
            flag_modified(nd_cl, "config")

    for pt_im_cl, nd_im_cl in pending_image_clamps:
        pl_im_cl = dict(pt_im_cl.result_payload or {})
        pl_im_p = dict(pl_im_cl.get("params") or {})
        clamp_image_4k_params_in_place(pl_im_p)
        if "size" not in pl_im_p and "resolution" not in pl_im_p:
            pl_im_p["size"] = "2K"
        pl_im_cl["params"] = pl_im_p
        pt_im_cl.result_payload = pl_im_cl
        flag_modified(pt_im_cl, "result_payload")
        if nd_im_cl is not None and not bool((nd_im_cl.config or {}).get("locked")):
            ncfg_im_cl = dict(nd_im_cl.config or {})
            np_im_cl = dict(ncfg_im_cl.get("params") or {})
            if clamp_image_4k_params_in_place(np_im_cl):
                ncfg_im_cl["params"] = np_im_cl
                nd_im_cl.config = ncfg_im_cl
                flag_modified(nd_im_cl, "config")

    try:
        approved_ids = await approve_run_pending_generations(
            db=db,
            run=run,
            approved_task_ids=approved,
            skipped_task_ids=skipped,
            prepared_scope=prepared,
            reviewed_tasks=payload.reviewed_tasks if payload is not None else None,
            task_models=payload.task_models if payload is not None else None,
            task_params=payload.task_params if payload is not None else None,
            current_user=current_user,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": run.status, "run_id": run_id, "approved_task_ids": approved_ids}


@router.post("/{canvas_id}/runs/{run_id}/reject-approval")
@router.post("/{canvas_id}/reception/runs/{run_id}/reject-approval")
async def reject_reception_run_approval(
    canvas_id: str,
    run_id: str,
    expected_task_ids: list[str] | None = Body(default=None, embed=True, min_length=1, max_length=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")

    run = await db.get(AgentRun, run_id)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    _require_run_requester(run, current_user)

    rejected_ids = await reject_run_pending_generations(
        db=db, run=run, requester_user_id=current_user.id, expected_task_ids=expected_task_ids
    )
    return {"status": "running", "run_id": run_id, "rejected_task_ids": rejected_ids}


@router.post("/{canvas_id}/runs/{run_id}/revert", response_model=RunRevertResponse)
async def revert_reception_run(
    canvas_id: str,
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RunRevertResponse:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")

    run = await db.get(AgentRun, run_id)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    if not await can_manage_canvas(db, canvas, current_user.id):
        _require_run_requester(run, current_user)

    try:
        res = await revert_run_changeset(db=db, run=run, actor_user_id=current_user.id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RunRevertResponse.model_validate(res)


@router.post("/{canvas_id}/runs/{run_id}/confirm")
async def confirm_agent_request(
    canvas_id: str,
    run_id: str,
    payload: RunConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")

    run = await db.get(AgentRun, run_id)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    if not await can_manage_canvas(db, canvas, current_user.id):
        _require_run_requester(run, current_user)

    try:
        return await execute_confirmed_delete(
            db=db,
            run=run,
            request_id=payload.request_id,
            approve=payload.approve,
            actor_user_id=current_user.id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{canvas_id}/runs/{run_id}/steers/{message_id}")
@router.delete("/{canvas_id}/reception/runs/{run_id}/steers/{message_id}")
async def delete_queued_steer(
    canvas_id: str,
    run_id: str,
    message_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    r_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
    if is_pg:
        r_stmt = r_stmt.with_for_update()
    run = await db.scalar(r_stmt)
    if run is None or run.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Run not found")
    _require_run_requester(run, current_user)

    st = dict(run.state or {})
    steers = list(st.get("queued_steers") or [])
    matched_idx = next(
        (i for i, item in enumerate(steers) if str(item.get("message_id") or "") == message_id),
        None,
    )
    if matched_idx is None:
        raise HTTPException(status_code=409, detail="该插话消息已被处理或不存在，无法撤回")

    removed_item = steers.pop(matched_idx)
    removed_content = str(removed_item.get("content") or "")
    removed_style_card_ids = [
        str(sid).strip() for sid in (removed_item.get("style_card_ids") or []) if str(sid).strip()
    ]
    st["queued_steers"] = steers
    if not steers and st.get("pending_wake_reason") == "user_steer":
        st["pending_wake_reason"] = None
    run.state = st
    flag_modified(run, "state")

    msg_row = await db.get(Message, message_id)
    if msg_row is not None and msg_row.thread_id == run.thread_id:
        await db.delete(msg_row)
    rep_msg = await db.get(Message, f"msg_rep_{message_id}"[:64])
    if rep_msg is not None and rep_msg.thread_id == run.thread_id:
        await db.delete(rep_msg)
    await db.commit()

    removed_event_data: dict[str, Any] = {
        "run_id": run_id,
        "thread_id": run.thread_id,
        "message_id": message_id,
        "content": removed_content,
    }
    if removed_style_card_ids:
        removed_event_data["style_card_ids"] = removed_style_card_ids
    await _safe_publish(
        canvas_id,
        CanvasEvent(
            type="run.steer.removed",
            canvas_id=canvas_id,
            run_id=run_id,
            thread_id=run.thread_id,
            data=removed_event_data,
        ),
    )
    return {"ok": True, "message_id": message_id, "content": removed_content}


@router.post("/{canvas_id}/threads/{thread_id}/compact", response_model=ThreadCompactResponse)
async def compact_canvas_thread(
    canvas_id: str,
    thread_id: str,
    payload: ThreadCompactRequest | None = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ThreadCompactResponse:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    thread = await db.get(Thread, thread_id)
    if thread is None or thread.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Thread not found")

    busy_run = await db.scalar(
        select(AgentRun).where(
            AgentRun.canvas_id == canvas_id,
            AgentRun.thread_id == thread_id,
            AgentRun.status.in_(("planning", "running", "waiting_generation", "waiting_approval")),
        )
    )
    if busy_run is not None:
        raise HTTPException(status_code=409, detail="当前对话正在执行任务，请等待完成后再手动压缩上下文")

    models = registry_for_user(current_user)
    user_prefs = dict(current_user.preferences or {})
    user_creds = current_user.provider_credentials if isinstance(current_user.provider_credentials, dict) else None
    eff_compact_model = _resolve_effective_user_agent_model(
        current_user,
        (payload.model if payload is not None else None) or user_prefs.get("agent_model"),
    )
    with audit_scope(
        user_id=current_user.id,
        canvas_id=canvas_id,
        thread_id=thread_id,
        client_ip=get_current_client_ip(),
        user_provider_credentials=user_creds,
    ):
        res = await compact_thread_history(
            db=db,
            canvas=canvas,
            thread_id=thread_id,
            models=models,
            force=True,
            model_spec=eff_compact_model,
            user_cache_key=f"lumen_{current_user.id}_{thread_id}",
        )
    return ThreadCompactResponse.model_validate(res)
