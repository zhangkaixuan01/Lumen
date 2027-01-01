"""Canvas CRUD, Collaborator Presence, Runtime Snapshot, and Batch Workspace operations."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.agents.character_cards import (
    MAX_CHARACTER_CARDS,
    merge_production_bible,
    sanitize_character_cards,
    sanitize_production_bible,
)
from app.agents.memory import MAX_PROJECT_MEMORIES, sanitize_memory_items
from app.api.deps import (
    can_access_canvas,
    can_manage_canvas,
    can_manage_folder,
    cancel_agent_run_in_tx,
    cancel_user_runs_on_canvases,
    cleanup_resource_permissions,
    flush_pending_user_revocations,
    get_accessible_canvas,
    get_editable_canvas,
    has_canvas_access,
    has_folder_access,
    invalidate_perm_cache,
    is_team_member_or_owner,
    populate_canvases_access_metadata,
    queue_user_revocation,
    require_canvas_edit,
    require_canvas_owner,
    require_folder_edit,
    resolve_canvas_access,
    user_display_name,
)
from app.api.v1.teams import resolve_accessible_team
from app.core.database import get_db, release_readonly_tx
from app.core.events import CanvasEvent
from app.core.redis import (
    delete_canvas_stream,
    get_latest_stream_id,
    get_redis,
    publish_canvas_event,
)
from app.core.security import (
    bearer_scheme,
    decode_access_token_payload,
    get_current_user,
    verify_token_password_fingerprint,
)
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEditRevision, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.folder import CanvasFolder
from app.models.team import Team, TeamMember
from app.models.thread import Thread
from app.models.user import User
from app.schemas.canvas import (
    CanvasBatchActionRequest,
    CanvasCreate,
    CanvasRead,
    CanvasUpdate,
    NodeRead,
    PresencePayload,
    SpaceType,
    ThreadRead,
)
from app.services.canvas_edits import trim_output_versions
from app.services.canvas_lock import begin_sqlite_canvas_write
from app.services.rough_cut import RoughCutExportRequest, export_storyboard_rough_cut
from app.services.run_cancellation import lock_active_runs
from app.services.runtime_snapshot import build_canvas_runtime_snapshot
from app.services.timeline_spec import strip_timeline_snapshots
from app.storage import get_storage_provider

__all__ = [
    "PresencePayload",
    "can_access_canvas",
    "get_latest_stream_id",
    "publish_canvas_event",
    "router",
]

router = APIRouter(prefix="/canvases", tags=["canvases"])

_LOCAL_PRESENCE_FALLBACK: dict[str, dict[str, dict[str, Any]]] = {}
PRESENCE_TTL_SEC = 45.0
MAX_PRESENCE_ENTRIES_PER_CANVAS = 64
_PRESENCE_AUTH_CACHE_TTL_SEC = 30
_ORIG_PUBLISH_CANVAS_EVENT = publish_canvas_event
_ROUGH_CUT_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()
_BULKY_LIST_SETTINGS_KEYS = frozenset(
    {
        "comments",
        "memories",
        "character_cards",
        "thread_summaries",
        "production_bible",
    }
)


def _get_rough_cut_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _ROUGH_CUT_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(2)
        _ROUGH_CUT_SEMAPHORES[loop] = sem
    return sem


def _strip_bulky_list_settings(raw_settings: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_settings, dict) or not raw_settings:
        return {}
    return {k: v for k, v in raw_settings.items() if k not in _BULKY_LIST_SETTINGS_KEYS}


def _strip_canvas_timeline_snapshots(out: CanvasRead) -> CanvasRead:
    """Strip server-only `versions[*].timeline_spec` snapshots from all `NodeRead` items on `out`."""
    for nd in out.nodes:
        if isinstance(nd.output, dict):
            nd.output = strip_timeline_snapshots(nd.output)
    return out


def _trim_node_output_versions_for_bootstrap(out: CanvasRead) -> None:
    """Trim historical version entries on Pydantic `NodeRead` copies when `include_versions=False`."""
    for nd in out.nodes:
        if isinstance(nd.output, dict):
            nd.output = trim_output_versions(nd.output)


async def _get_cached_presence_auth(user_id: str, canvas_id: str) -> dict[str, Any] | None:
    try:
        from app.core.redis import get_cached_presence_auth

        res = await get_cached_presence_auth(user_id, canvas_id)
        return res if isinstance(res, dict) else None
    except Exception:
        return None


async def _set_cached_presence_auth(
    user_id: str,
    canvas_id: str,
    data: dict[str, Any],
    ttl_seconds: int = _PRESENCE_AUTH_CACHE_TTL_SEC,
) -> None:
    try:
        from app.core.redis import set_cached_presence_auth

        await set_cached_presence_auth(user_id, canvas_id, data, ttl_seconds=ttl_seconds)
    except Exception:
        pass


async def _is_user_revocation_flagged(user_id: str, since_ts: float) -> bool:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "is_user_revocation_flagged", None)
        if fn is not None:
            return bool(await fn(user_id, since_ts))
    except Exception:
        pass
    return False


async def _get_user_revocation_ts(user_id: str) -> float | None:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "get_user_revocation_ts", None)
        if fn is not None:
            val = await fn(user_id)
            return float(val) if val is not None else None
    except Exception:
        pass
    return None


async def _is_canvas_revoked(canvas_id: str, since_ts: float) -> bool:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "is_canvas_revoked", None)
        if fn is not None:
            return bool(await fn(canvas_id, since_ts))
    except Exception:
        pass
    return False


async def _get_canvas_revocation_ts(canvas_id: str) -> float | None:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "get_canvas_revocation_ts", None)
        if fn is not None:
            val = await fn(canvas_id)
            return float(val) if val is not None else None
    except Exception:
        pass
    return None


async def _safe_set_canvas_revoked(canvas_id: str) -> None:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "set_canvas_revoked", None)
        if fn is not None:
            await fn(canvas_id)
    except Exception:
        pass


async def _publish_presence_event(canvas_id: str, event: CanvasEvent) -> None:
    try:
        if publish_canvas_event is not _ORIG_PUBLISH_CANVAS_EVENT:
            await publish_canvas_event(canvas_id, event)
            return
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "publish_canvas_presence", None)
        if fn is not None:
            await fn(canvas_id, event)
            return
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


_EDITOR_WRITABLE_CANVAS_SETTINGS_KEYS = frozenset(
    {
        "memories",
        "character_cards",
        "production_bible",
        "agent_appearance",
        "agent_sound",
        "generation_mode",
        "media_tier",
        "snap_to_grid",
        "allow_node_lock",
    }
)
_MANAGER_ONLY_CANVAS_SETTINGS_KEYS = frozenset({"shared_public"})


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    try:
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


async def _safe_delete_canvas_stream(canvas_id: str) -> None:
    _LOCAL_PRESENCE_FALLBACK.pop(canvas_id, None)
    try:
        await delete_canvas_stream(canvas_id)
    except Exception:
        pass


async def _get_team_member_and_owner_ids(db: AsyncSession, team_id: str | None) -> set[str]:
    if not team_id:
        return set()
    uids: set[str] = set()
    team = await db.get(Team, team_id)
    if team is not None and team.owner_id:
        uids.add(team.owner_id)
    member_ids = (await db.scalars(select(TeamMember.user_id).where(TeamMember.team_id == team_id))).all()
    uids.update(uid for uid in member_ids if uid)
    return uids


async def cancel_runs_for_revoked_access(
    db: AsyncSession,
    canvas_ids: Sequence[str],
    *,
    keep_user_ids: set[str] | None = None,
) -> list[CanvasEvent]:
    """Cancel active AgentRuns on `canvas_ids` for users NOT in `keep_user_ids` (or all if None)."""
    cids = [c for c in set(canvas_ids) if c]
    if not cids:
        return []

    active_runs = await lock_active_runs(db, cids)
    if not active_runs:
        return []

    events: list[CanvasEvent] = []
    revoked: set[str] = set()
    for run in active_runs:
        req_uid = ((run.state or {}).get("run_config") or {}).get("requester_user_id")
        uid = req_uid if isinstance(req_uid, str) and req_uid else None
        if keep_user_ids is not None and (not uid or uid in keep_user_ids):
            continue
        events.extend(await cancel_agent_run_in_tx(db, run, reason="access_revoked", actor_user_id=uid))
        if uid:
            revoked.add(uid)
    for uid in sorted(revoked):
        queue_user_revocation(db, uid, "access_revoked")

    invalidate_perm_cache(db)
    return events


async def _prepare_same_team_folder_move_revocations(
    db: AsyncSession,
    moved_items: Sequence[tuple[Canvas, str]],
) -> tuple[list[CanvasEvent], list[CanvasEvent]]:
    """Cancel active runs & emit `canvas.permission.updated` for users losing inherited folder edit access."""
    cancel_events: list[CanvasEvent] = []
    perm_events: list[CanvasEvent] = []
    if not moved_items:
        return cancel_events, perm_events

    old_fids = list({old_fid for _, old_fid in moved_items if old_fid})
    grantees_by_fid: dict[str, set[str]] = {fid: set() for fid in old_fids}
    if old_fids:
        grant_rows = (
            await db.execute(
                select(
                    EditPermissionGrant.resource_id,
                    EditPermissionGrant.grantee_user_id,
                ).where(
                    EditPermissionGrant.resource_type == "folder",
                    EditPermissionGrant.resource_id.in_(old_fids),
                )
            )
        ).all()
        for rid, grantee_uid in grant_rows:
            if rid and grantee_uid:
                grantees_by_fid.setdefault(str(rid), set()).add(str(grantee_uid))

        folder_owner_rows = (
            await db.execute(select(CanvasFolder.id, CanvasFolder.user_id).where(CanvasFolder.id.in_(old_fids)))
        ).all()
        for fid, owner_uid in folder_owner_rows:
            if fid and owner_uid:
                grantees_by_fid.setdefault(str(fid), set()).add(str(owner_uid))

    for canvas_obj, old_fid in moved_items:
        candidate_uids = grantees_by_fid.get(old_fid, set())
        for uid in sorted(candidate_uids):
            still_can_edit, new_role = await resolve_canvas_access(db, canvas_obj, uid)
            if still_can_edit:
                continue
            cancel_events.extend(await cancel_user_runs_on_canvases(db, user_id=uid, canvas_ids=[canvas_obj.id]))
            perm_events.append(
                CanvasEvent(
                    type="canvas.permission.updated",
                    canvas_id=canvas_obj.id,
                    data={
                        "user_id": uid,
                        "can_edit": False,
                        "access_role": new_role,
                        "scope": "canvas",
                        "folder_id": canvas_obj.folder_id,
                        "pending_request_id": None,
                    },
                )
            )
    return cancel_events, perm_events


async def _prepare_relocated_canvas_revocations(
    db: AsyncSession,
    relocated_canvases: Sequence[Canvas],
) -> tuple[list[CanvasEvent], list[CanvasEvent]]:
    """Cancel active runs for users losing edit access and build SSE `canvas.access.revoked` events."""
    cancel_events: list[CanvasEvent] = []
    revoke_events: list[CanvasEvent] = []
    team_members_cache: dict[str, set[str]] = {}
    team_owner_cache: dict[str, str | None] = {}
    folder_owner_cache: dict[str, str | None] = {}

    for c in relocated_canvases:
        keep_edit_uids: set[str] = set()
        if c.user_id:
            keep_edit_uids.add(c.user_id)
        if c.folder_id:
            if c.folder_id not in folder_owner_cache:
                fld = await db.get(CanvasFolder, c.folder_id)
                folder_owner_cache[c.folder_id] = fld.user_id if fld is not None else None
            if folder_owner_cache[c.folder_id]:
                keep_edit_uids.add(str(folder_owner_cache[c.folder_id]))

        if c.space_type == "team" and c.team_id:
            if c.team_id not in team_members_cache:
                team_members_cache[c.team_id] = await _get_team_member_and_owner_ids(db, c.team_id)
                tm = await db.get(Team, c.team_id)
                team_owner_cache[c.team_id] = tm.owner_id if tm is not None else None
            if team_owner_cache[c.team_id]:
                keep_edit_uids.add(str(team_owner_cache[c.team_id]))
            keep_view_uids = set(team_members_cache[c.team_id])
            if c.user_id:
                keep_view_uids.add(c.user_id)
            revoke_data: dict[str, Any] = {
                "revoke_all": True,
                "except_user_id": c.user_id,
                "except_user_ids": sorted(keep_view_uids),
                "reason": "canvas_team_changed",
            }
        else:
            revoke_data = {
                "revoke_all": True,
                "except_user_id": c.user_id,
                "reason": "canvas_moved_to_personal",
            }

        cancel_events.extend(await cancel_runs_for_revoked_access(db, [c.id], keep_user_ids=keep_edit_uids))
        revoke_events.append(
            CanvasEvent(
                type="canvas.access.revoked",
                canvas_id=c.id,
                data=revoke_data,
            )
        )
    return cancel_events, revoke_events


class CanvasCharacterCardsUpdate(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)


@router.get("", response_model=list[CanvasRead])
async def list_canvases(
    response: Response,
    sort: Literal["updated_desc", "created_desc", "created_asc"] = "updated_desc",
    include_threads: bool = True,
    include_total: bool = False,
    before_created_at: datetime | None = Query(default=None),
    space_type: SpaceType | None = Query(default=None),
    team_id: str | None = Query(default=None),
    folder_id: str | None = Query(default=None),
    root_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    before_updated_at: datetime | None = Query(default=None),
    before_id: str | None = Query(default=None, min_length=1, max_length=64),
    search: str | None = Query(default=None, max_length=200),
    include_graph: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[CanvasRead]:
    stmt = select(Canvas)
    if include_graph:
        stmt = stmt.options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
    if space_type == "team":
        team = await resolve_accessible_team(db, current_user, team_id)
        stmt = stmt.where(Canvas.space_type == "team", Canvas.team_id == team.id)
    elif space_type == "personal":
        stmt = stmt.where(Canvas.user_id == current_user.id, Canvas.space_type == "personal")
    else:
        accessible_tids = select(Team.id).where(
            or_(
                Team.owner_id == current_user.id,
                Team.id.in_(select(TeamMember.team_id).where(TeamMember.user_id == current_user.id)),
            )
        )
        stmt = stmt.where(
            Canvas.user_id == current_user.id,
            or_(
                Canvas.space_type != "team",
                Canvas.team_id.is_(None),
                Canvas.team_id.in_(accessible_tids),
            ),
        )

    if folder_id is not None:
        stmt = stmt.where(Canvas.folder_id == folder_id)
    elif root_only:
        stmt = stmt.where(Canvas.folder_id.is_(None))

    if search and search.strip():
        stmt = stmt.where(Canvas.title.icontains(search.strip(), autoescape=True))
    if include_total:
        count = await db.scalar(stmt.with_only_columns(func.count(Canvas.id)))
        response.headers["X-Total-Count"] = str(count or 0)
    by_update = sort == "updated_desc"
    if (by_update and before_created_at is not None) or (not by_update and before_updated_at is not None):
        raise HTTPException(400, "分页游标与排序方式不匹配")
    cursor = before_updated_at if by_update else before_created_at
    if (cursor is None) != (before_id is None):
        raise HTTPException(400, "分页游标不完整")
    column = Canvas.updated_at if by_update else Canvas.created_at
    ascending = sort == "created_asc"
    if cursor is not None and before_id is not None:
        cursor = cursor.replace(tzinfo=UTC) if cursor.tzinfo is None else cursor.astimezone(UTC)
        if ascending:
            stmt = stmt.where(or_(column > cursor, and_(column == cursor, Canvas.id > before_id)))
        else:
            stmt = stmt.where(or_(column < cursor, and_(column == cursor, Canvas.id < before_id)))
    stmt = stmt.order_by(column.asc(), Canvas.id.asc()) if ascending else stmt.order_by(column.desc(), Canvas.id.desc())
    stmt = stmt.limit(limit)

    canvases = (await db.scalars(stmt)).all()
    if not canvases:
        return []
    cids = [c.id for c in canvases]
    threads_by_canvas: dict[str, list[ThreadRead]] = {}
    if include_threads:
        all_threads = await db.scalars(
            select(Thread).where(Thread.canvas_id.in_(cids)).order_by(Thread.created_at.asc())
        )
        for t in all_threads:
            threads_by_canvas.setdefault(t.canvas_id, []).append(ThreadRead.model_validate(t))

    results: list[CanvasRead] = []
    for c in canvases:
        slim_settings = _strip_bulky_list_settings(c.settings)
        if include_graph:
            item = _strip_canvas_timeline_snapshots(CanvasRead.model_validate(c))
            item.settings = slim_settings
            item.threads = threads_by_canvas.get(c.id, [])
        else:
            item = CanvasRead(
                id=c.id,
                title=c.title,
                description=c.description,
                space_type=c.space_type,  # type: ignore[arg-type]
                team_id=c.team_id,
                folder_id=c.folder_id,
                cover_url=c.cover_url,
                viewport=c.viewport or {"x": 0, "y": 0, "zoom": 1},
                settings=slim_settings,
                nodes=[],
                edges=[],
                threads=threads_by_canvas.get(c.id, []),
                created_at=c.created_at,
                updated_at=c.updated_at,
            )
        results.append(item)
    await populate_canvases_access_metadata(db, canvases, results, current_user.id)
    return results


@router.post("", response_model=CanvasRead, status_code=status.HTTP_201_CREATED)
async def create_canvas(
    payload: CanvasCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CanvasRead:
    space_type = payload.space_type
    resolved_team_id: str | None = None
    if payload.folder_id is not None:
        folder = await db.get(CanvasFolder, payload.folder_id)
        if not await has_folder_access(db, folder, current_user.id):
            raise HTTPException(status_code=404, detail="目标文件夹不存在")
        assert folder is not None
        if not await can_manage_folder(db, folder, current_user.id):
            await require_folder_edit(db, folder, current_user.id)
        space_type = folder.space_type  # type: ignore[assignment]
        resolved_team_id = folder.team_id
        if space_type == "team" and not resolved_team_id:
            team = await resolve_accessible_team(db, current_user, payload.team_id)
            resolved_team_id = team.id
        folder.updated_at = datetime.now(UTC)
    elif space_type == "team":
        team = await resolve_accessible_team(db, current_user, payload.team_id)
        resolved_team_id = team.id

    canvas = Canvas(
        user_id=current_user.id,
        title=payload.title,
        description=payload.description,
        space_type=space_type,
        team_id=resolved_team_id,
        folder_id=payload.folder_id,
        settings={"memories": [], "comments": []},
    )
    db.add(canvas)
    await db.flush()

    reception = Thread(canvas_id=canvas.id, role="reception_desk", title="主对话")
    db.add(reception)

    initial_nodes: list[NodeRead] = []
    if payload.seed_starter_node:
        starter_node = CanvasNode(
            canvas_id=canvas.id,
            node_type="image",
            title="图片",
            status="idle",
            execution_mode="agent",
            position_x=380.0,
            position_y=190.0,
            config={},
        )
        db.add(starter_node)
        await db.commit()
        await db.refresh(canvas)
        await db.refresh(starter_node)
        initial_nodes.append(NodeRead.model_validate(starter_node))
    else:
        await db.commit()
        await db.refresh(canvas)

    return CanvasRead(
        id=canvas.id,
        title=canvas.title,
        description=canvas.description,
        space_type=canvas.space_type,  # type: ignore[arg-type]
        team_id=canvas.team_id,
        folder_id=canvas.folder_id,
        cover_url=canvas.cover_url,
        viewport=canvas.viewport,
        settings=canvas.settings or {},
        owner_id=current_user.id,
        owner_name=user_display_name(current_user),
        can_edit=True,
        access_role="owner",
        pending_request_id=None,
        nodes=initial_nodes,
        edges=[],
        threads=[ThreadRead.model_validate(reception)],
        created_at=canvas.created_at,
        updated_at=canvas.updated_at,
    )


@router.post("/batch")
async def batch_canvas_action(
    payload: CanvasBatchActionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | list[str]]:
    stmt = select(Canvas).where(Canvas.id.in_(payload.canvas_ids))
    guarded_move = payload.action == "move_to_space" and payload.expected_titles is not None
    if guarded_move:
        await begin_sqlite_canvas_write(db, payload.canvas_ids[0])
        stmt = stmt.order_by(Canvas.id).with_for_update().execution_options(populate_existing=True)
    raw_canvases = list((await db.scalars(stmt)).all())
    canvases = [c for c in raw_canvases if await has_canvas_access(db, c, current_user.id)]
    if guarded_move:
        titles = payload.expected_titles or {}
        if (
            set(titles) != set(payload.canvas_ids)
            or len(canvases) != len(titles)
            or any(
                not titles[c.id].strip()
                or titles[c.id] != c.title
                or c.space_type == payload.target_space_type
                or c.team_id != payload.source_team_id
                for c in canvases
            )
        ):
            raise HTTPException(status_code=409, detail="画布名称、空间或权限已变化，请刷新后重新确认")
    if not canvases:
        return {"affected": 0, "deleted_ids": []} if payload.action == "delete" else {"affected": 0}

    if payload.action == "delete":
        for c in canvases:
            if not await can_manage_canvas(db, c, current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅画布创建者可删除画布",
                )
        del_cids = [c.id for c in canvases]
        cancel_events = await cancel_runs_for_revoked_access(db, del_cids, keep_user_ids=None)
        await cleanup_resource_permissions(db, canvas_ids=del_cids)
        deleted = await db.scalars(delete(Canvas).where(Canvas.id.in_(del_cids)).returning(Canvas.id))
        deleted_ids = list(deleted)
        await db.commit()
        await flush_pending_user_revocations(db)
        for ev in cancel_events:
            await _safe_publish(ev.canvas_id, ev)
        for cid in del_cids:
            await _safe_set_canvas_revoked(cid)
            await _safe_publish(
                cid,
                CanvasEvent(
                    type="canvas.access.revoked",
                    canvas_id=cid,
                    data={"revoke_all": True, "reason": "canvas_deleted"},
                ),
            )
            await _safe_delete_canvas_stream(cid)
        return {"affected": len(deleted_ids), "deleted_ids": deleted_ids}

    if payload.action == "move_to_folder":
        for c in canvases:
            if not await can_manage_canvas(db, c, current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅画布创建者可更改画布归属空间或文件夹",
                )
        target_space: str | None = None
        target_team_id: str | None = None
        has_target_folder = payload.target_folder_id is not None
        if has_target_folder:
            folder = await db.get(CanvasFolder, payload.target_folder_id)
            if not await has_folder_access(db, folder, current_user.id):
                raise HTTPException(status_code=404, detail="目标文件夹不存在")
            assert folder is not None
            if not await can_manage_folder(db, folder, current_user.id):
                await require_folder_edit(db, folder, current_user.id)
            target_space = folder.space_type
            target_team_id = folder.team_id
            if target_space == "team" and not target_team_id:
                team = await resolve_accessible_team(db, current_user, None)
                target_team_id = team.id
            if target_space == "personal":
                for c in canvases:
                    require_canvas_owner(c, current_user.id)
            else:
                for c in canvases:
                    if target_team_id != c.team_id and c.user_id != current_user.id:
                        require_canvas_owner(c, current_user.id)
            folder.updated_at = datetime.now(UTC)

        cleanup_canvases: list[Canvas] = []
        same_team_folder_moved: list[tuple[Canvas, str]] = []
        for c in canvases:
            old_space = c.space_type
            old_tid = c.team_id
            old_fid = c.folder_id
            c.folder_id = payload.target_folder_id
            if has_target_folder and target_space is not None:
                c.space_type = target_space
                c.team_id = target_team_id
            elif c.space_type == "team" and not c.team_id:
                team = await resolve_accessible_team(db, current_user, None)
                c.team_id = team.id
            if (old_space == "team" and c.space_type == "personal") or (old_tid is not None and old_tid != c.team_id):
                cleanup_canvases.append(c)
            elif (
                old_space == "team"
                and c.space_type == "team"
                and old_tid == c.team_id
                and old_fid is not None
                and old_fid != c.folder_id
            ):
                same_team_folder_moved.append((c, old_fid))
            c.updated_at = datetime.now(UTC)

        cancel_events: list[CanvasEvent] = []
        revoke_events: list[CanvasEvent] = []
        if cleanup_canvases:
            await cleanup_resource_permissions(db, canvas_ids=[c.id for c in cleanup_canvases])
            cancel_events, revoke_events = await _prepare_relocated_canvas_revocations(db, cleanup_canvases)
        if same_team_folder_moved:
            f_cancels, f_perms = await _prepare_same_team_folder_move_revocations(db, same_team_folder_moved)
            cancel_events.extend(f_cancels)
            revoke_events.extend(f_perms)
        await db.commit()
        await flush_pending_user_revocations(db)
        for cid_rev in dict.fromkeys([*(c.id for c in cleanup_canvases), *(c.id for c, _ in same_team_folder_moved)]):
            await _safe_set_canvas_revoked(cid_rev)
        for ev in (*cancel_events, *revoke_events):
            await _safe_publish(ev.canvas_id, ev)
        return {"affected": len(canvases)}

    if payload.action == "move_to_space":
        if payload.target_space_type is None:
            raise HTTPException(status_code=400, detail="缺少 target_space_type")
        for c in canvases:
            if not await can_manage_canvas(db, c, current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅画布创建者可更改画布归属空间或文件夹",
                )
            if payload.target_space_type == "personal":
                require_canvas_owner(c, current_user.id)

        resolved_move_team_id: str | None = None
        if payload.target_space_type == "team":
            team = await resolve_accessible_team(db, current_user, payload.target_team_id)
            resolved_move_team_id = team.id
            for c in canvases:
                if resolved_move_team_id != c.team_id and c.user_id != current_user.id:
                    require_canvas_owner(c, current_user.id)

        cleanup_canvases = []
        same_team_folder_moved = []
        for c in canvases:
            old_space = c.space_type
            old_tid = c.team_id
            old_fid = c.folder_id
            c.space_type = payload.target_space_type
            c.team_id = resolved_move_team_id
            c.folder_id = None
            c.updated_at = datetime.now(UTC)
            if (old_space == "team" and c.space_type == "personal") or (old_tid is not None and old_tid != c.team_id):
                cleanup_canvases.append(c)
            elif (
                old_space == "team"
                and c.space_type == "team"
                and old_tid == c.team_id
                and old_fid is not None
                and old_fid != c.folder_id
            ):
                same_team_folder_moved.append((c, old_fid))

        cancel_events = []
        revoke_events = []
        if cleanup_canvases:
            await cleanup_resource_permissions(db, canvas_ids=[c.id for c in cleanup_canvases])
            cancel_events, revoke_events = await _prepare_relocated_canvas_revocations(db, cleanup_canvases)
        if same_team_folder_moved:
            f_cancels, f_perms = await _prepare_same_team_folder_move_revocations(db, same_team_folder_moved)
            cancel_events.extend(f_cancels)
            revoke_events.extend(f_perms)
        await db.commit()
        await flush_pending_user_revocations(db)
        for cid_rev in dict.fromkeys([*(c.id for c in cleanup_canvases), *(c.id for c, _ in same_team_folder_moved)]):
            await _safe_set_canvas_revoked(cid_rev)
        for ev in (*cancel_events, *revoke_events):
            await _safe_publish(ev.canvas_id, ev)
        return {"affected": len(canvases)}

    raise HTTPException(status_code=400, detail="不支持的批量操作")


@router.get("/{canvas_id}", response_model=CanvasRead)
async def get_canvas(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CanvasRead:
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, load_graph=True)

    threads = (
        await db.scalars(select(Thread).where(Thread.canvas_id == canvas.id).order_by(Thread.created_at.asc()))
    ).all()
    out = _strip_canvas_timeline_snapshots(CanvasRead.model_validate(canvas))
    out.threads = [ThreadRead.model_validate(t) for t in threads]
    await populate_canvases_access_metadata(db, [canvas], [out], current_user.id)
    return out


@router.post("/{canvas_id}/presence")
async def report_canvas_presence(
    canvas_id: str,
    payload: PresencePayload,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict[str, Any]:
    """Update online collaborator viewport & broadcast Follow/Spotlight events (0 PG queries in steady state)."""
    raw_token = credentials.credentials if credentials else None
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录")
    token_payload = decode_access_token_payload(raw_token)
    user_id = str(token_payload["sub"])
    token_pfp = token_payload.get("pfp")

    auth_info = await _get_cached_presence_auth(user_id, canvas_id)
    cache_usable = False
    if isinstance(auth_info, dict) and auth_info.get("user_id") == user_id:
        cached_pfp = auth_info.get("pfp")
        cached_at = float(auth_info.get("cached_at") or 0.0)
        cached_user_since = float(auth_info.get("cached_user_since") or cached_at)
        cached_canvas_since = float(auth_info.get("cached_canvas_since") or cached_at)
        cached_can_edit = bool(auth_info.get("can_edit"))
        needs_edit_upgrade_check = (not cached_can_edit) and bool(payload.editing_node_id or payload.spotlight)
        if (
            cached_pfp == token_pfp
            and not needs_edit_upgrade_check
            and not await _is_user_revocation_flagged(user_id, cached_user_since)
            and not await _is_canvas_revoked(canvas_id, cached_canvas_since)
        ):
            cache_usable = True

    if not cache_usable:
        check_started_at = time.time()
        seen_user_rev_ts = await _get_user_revocation_ts(user_id)
        seen_canvas_rev_ts = await _get_canvas_revocation_ts(canvas_id)
        db_dep = request.app.dependency_overrides.get(get_db, get_db)
        gen = db_dep()
        try:
            db = await anext(gen)
            user = await db.get(User, user_id)
            if user is None or not user.is_active:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或已被禁用")
            if not verify_token_password_fingerprint(token_payload, user):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="密码已变更或登录已失效，请重新登录",
                )
            if bool(getattr(user, "must_change_password", False)):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="首次登录请先修改默认密码后再继续使用",
                    headers={"X-Lumen-Error-Code": "PASSWORD_CHANGE_REQUIRED"},
                )
            canvas = await get_accessible_canvas(db, canvas_id, user.id, not_found_detail="Canvas not found")
            can_edit, access_role = await resolve_canvas_access(db, canvas, user.id)
            auth_info = {
                "user_id": user.id,
                "username": user.username,
                "nickname": user.nickname,
                "avatar_url": user.avatar_url,
                "display_name": user_display_name(user),
                "can_edit": can_edit,
                "role": access_role,
                "space_type": canvas.space_type,
                "pfp": token_pfp,
                "cached_at": check_started_at,
                "cached_user_since": (
                    max(check_started_at, seen_user_rev_ts + 5.0 + 1e-4)
                    if seen_user_rev_ts is not None
                    else check_started_at
                ),
                "cached_canvas_since": (
                    max(check_started_at, seen_canvas_rev_ts + 5.0 + 1e-4)
                    if seen_canvas_rev_ts is not None
                    else check_started_at
                ),
            }
        finally:
            await gen.aclose()
        await _set_cached_presence_auth(user_id, canvas_id, auth_info)

    assert auth_info is not None
    can_edit = bool(auth_info.get("can_edit"))
    allow_spotlight = bool(payload.spotlight and can_edit)

    now_ts = time.time()
    entry = {
        "user_id": user_id,
        "username": auth_info.get("username") or "",
        "nickname": auth_info.get("nickname"),
        "avatar_url": auth_info.get("avatar_url"),
        "x": payload.x,
        "y": payload.y,
        "zoom": payload.zoom,
        "viewport_w": payload.viewport_w,
        "viewport_h": payload.viewport_h,
        "client_id": payload.client_id,
        "active_node_ids": payload.active_node_ids[:16],
        "editing_node_id": payload.editing_node_id if can_edit else None,
        "editing_node_title": (
            (payload.editing_node_title or "")[:80] if (can_edit and payload.editing_node_id) else None
        ),
        "ts": now_ts,
    }

    member_key = f"{user_id}:{(payload.client_id or 'default')[:64]}"
    bucket = _LOCAL_PRESENCE_FALLBACK.setdefault(canvas_id, {})
    prev_entry: dict[str, Any] | None = bucket.get(member_key)
    for k, old_info in list(bucket.items()):
        if now_ts - float(old_info.get("ts", 0)) > PRESENCE_TTL_SEC:
            bucket.pop(k, None)
            if k == member_key:
                prev_entry = None
    bucket[member_key] = entry
    if len(bucket) > MAX_PRESENCE_ENTRIES_PER_CANVAS:
        ordered_keys = sorted(bucket.keys(), key=lambda k: float(bucket[k].get("ts", 0)))
        for stale_k in ordered_keys[: len(bucket) - MAX_PRESENCE_ENTRIES_PER_CANVAS]:
            if stale_k != member_key:
                bucket.pop(stale_k, None)
    if len(_LOCAL_PRESENCE_FALLBACK) > 512:
        oldest_cid = next(iter(_LOCAL_PRESENCE_FALLBACK))
        if oldest_cid != canvas_id:
            _LOCAL_PRESENCE_FALLBACK.pop(oldest_cid, None)

    members_by_user: dict[str, dict[str, Any]] = {}
    for k, info in bucket.items():
        ts_val = float(info.get("ts", 0))
        if now_ts - ts_val <= PRESENCE_TTL_SEC:
            uid = str(info.get("user_id") or k.split(":", 1)[0])
            prev_u = members_by_user.get(uid)
            if prev_u is None or ts_val >= float(prev_u.get("ts", 0)):
                members_by_user[uid] = info

    try:
        redis = get_redis()
        pkey = f"lumen:presence:{canvas_id}"
        if prev_entry is None:
            try:
                raw_prev = await redis.hget(pkey, member_key)
                if raw_prev:
                    parsed_prev = json.loads(raw_prev)
                    if isinstance(parsed_prev, dict) and (now_ts - float(parsed_prev.get("ts", 0))) <= PRESENCE_TTL_SEC:
                        prev_entry = parsed_prev
            except Exception:
                pass
        await redis.hset(pkey, member_key, json.dumps(entry, ensure_ascii=False))
        await redis.expire(pkey, 60)
        try:
            raw_map = await redis.hgetall(pkey)
            stale_keys: list[str] = []
            live_ts: list[tuple[float, str]] = []
            for mkey, raw_json in raw_map.items():
                try:
                    parsed = json.loads(raw_json)
                    ts_val = float(parsed.get("ts", 0))
                except Exception:
                    stale_keys.append(mkey)
                    continue
                if now_ts - ts_val > PRESENCE_TTL_SEC:
                    stale_keys.append(mkey)
                else:
                    live_ts.append((ts_val, mkey))
                    uid = str(parsed.get("user_id") or mkey.split(":", 1)[0])
                    prev_u = members_by_user.get(uid)
                    if prev_u is None or ts_val >= float(prev_u.get("ts", 0)):
                        members_by_user[uid] = parsed
            if len(live_ts) > MAX_PRESENCE_ENTRIES_PER_CANVAS:
                live_ts.sort(key=lambda item: item[0])
                for _, evict_k in live_ts[: len(live_ts) - MAX_PRESENCE_ENTRIES_PER_CANVAS]:
                    if evict_k != member_key:
                        stale_keys.append(evict_k)
            if stale_keys:
                await redis.hdel(pkey, *stale_keys)
        except Exception:
            pass
    except Exception:
        pass

    should_broadcast = (
        allow_spotlight
        or prev_entry is None
        or prev_entry.get("active_node_ids") != entry["active_node_ids"]
        or prev_entry.get("editing_node_id") != entry["editing_node_id"]
        or prev_entry.get("editing_node_title") != entry["editing_node_title"]
        or abs(float(prev_entry.get("x") or 0.0) - float(entry["x"])) > 1.0
        or abs(float(prev_entry.get("y") or 0.0) - float(entry["y"])) > 1.0
        or abs(float(prev_entry.get("zoom") or 1.0) - float(entry["zoom"])) > 0.01
    )
    if should_broadcast:
        await _publish_presence_event(
            canvas_id,
            CanvasEvent(
                type="collab.spotlight" if allow_spotlight else "collab.presence",
                canvas_id=canvas_id,
                data=entry,
            ),
        )

    live_collaborators = list(members_by_user.values())
    if len(live_collaborators) > MAX_PRESENCE_ENTRIES_PER_CANVAS:
        live_collaborators.sort(key=lambda item: float(item.get("ts", 0)), reverse=True)
        live_collaborators = live_collaborators[:MAX_PRESENCE_ENTRIES_PER_CANVAS]

    return {"ok": True, "collaborators": live_collaborators}


@router.get("/{canvas_id}/presence")
async def list_canvas_presence(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    await get_accessible_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")

    now_ts = time.time()
    members_by_user: dict[str, dict[str, Any]] = {}

    bucket = _LOCAL_PRESENCE_FALLBACK.get(canvas_id, {})
    for k, info in list(bucket.items()):
        ts_val = float(info.get("ts", 0))
        if now_ts - ts_val <= PRESENCE_TTL_SEC:
            uid = str(info.get("user_id") or k.split(":", 1)[0])
            prev = members_by_user.get(uid)
            if prev is None or ts_val >= float(prev.get("ts", 0)):
                members_by_user[uid] = info
        else:
            bucket.pop(k, None)

    try:
        redis = get_redis()
        pkey = f"lumen:presence:{canvas_id}"
        raw_map = await redis.hgetall(pkey)
        stale_keys: list[str] = []
        for mkey, raw_json in raw_map.items():
            try:
                parsed = json.loads(raw_json)
            except Exception:
                stale_keys.append(mkey)
                continue
            ts_val = float(parsed.get("ts", 0))
            if now_ts - ts_val <= PRESENCE_TTL_SEC:
                uid = str(parsed.get("user_id") or mkey.split(":", 1)[0])
                prev = members_by_user.get(uid)
                if prev is None or ts_val >= float(prev.get("ts", 0)):
                    members_by_user[uid] = parsed
            else:
                stale_keys.append(mkey)
        if stale_keys:
            await redis.hdel(pkey, *stale_keys)
    except Exception:
        pass

    if current_user.id not in members_by_user:
        members_by_user[current_user.id] = {
            "user_id": current_user.id,
            "username": current_user.username,
            "nickname": current_user.nickname,
            "avatar_url": current_user.avatar_url,
            "x": 0.0,
            "y": 0.0,
            "zoom": 1.0,
            "ts": now_ts,
        }
    entries = list(members_by_user.values())
    if len(entries) > MAX_PRESENCE_ENTRIES_PER_CANVAS:
        entries.sort(key=lambda item: float(item.get("ts", 0)), reverse=True)
        entries = entries[:MAX_PRESENCE_ENTRIES_PER_CANVAS]
    return entries


@router.get("/{canvas_id}/character-cards")
async def get_canvas_character_cards(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    can_edit, _ = await resolve_canvas_access(db, canvas, current_user.id)
    return {
        "canvas_id": canvas.id,
        "can_edit": can_edit,
        "items": list((canvas.settings or {}).get("character_cards") or []),
    }


@router.put("/{canvas_id}/character-cards")
async def put_canvas_character_cards(
    canvas_id: str,
    payload: CanvasCharacterCardsUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, for_update=True)
    from app.agents.character_cards import refresh_character_cards_timestamps_on_change

    c_settings = dict(canvas.settings or {})
    prev_cards = c_settings.get("character_cards")
    sanitized = refresh_character_cards_timestamps_on_change(
        prev_cards,
        sanitize_character_cards(
            payload.items,
            max_items=MAX_CHARACTER_CARDS,
            existing_cards=prev_cards,
        ),
    )
    c_settings["character_cards"] = sanitized
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    canvas.updated_at = datetime.now(UTC)
    await db.commit()

    try:
        await publish_canvas_event(
            canvas.id,
            CanvasEvent(
                type="canvas.character_cards.updated",
                canvas_id=canvas.id,
                data={"items": sanitized},
            ),
        )
    except Exception:
        pass

    return {
        "canvas_id": canvas.id,
        "can_edit": True,
        "items": sanitized,
    }


class CanvasCommentCreate(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    node_id: str | None = None
    x: float = 0.0
    y: float = 0.0


class CanvasCommentReplyCreate(BaseModel):
    text: str = Field(..., min_length=1, max_length=400)


class CanvasCommentResolveUpdate(BaseModel):
    resolved: bool | None = None
    text: str | None = Field(default=None, max_length=500)


async def _publish_comments_updated(canvas_id: str, items: list[dict[str, Any]]) -> None:
    try:
        await publish_canvas_event(
            canvas_id,
            CanvasEvent(
                type="canvas.comments.updated",
                canvas_id=canvas_id,
                data={"items": items},
            ),
        )
    except Exception:
        pass


async def _enrich_comments_avatars(db: AsyncSession, raw_comments: list[Any]) -> list[dict[str, Any]]:
    items = [dict(c) for c in raw_comments if isinstance(c, dict)]
    author_ids: set[str] = set()
    for c in items:
        aid = c.get("author_id")
        if isinstance(aid, str) and aid:
            author_ids.add(aid)
        for rep in c.get("replies") or []:
            if isinstance(rep, dict):
                raid = rep.get("author_id")
                if isinstance(raid, str) and raid:
                    author_ids.add(raid)
    if not author_ids:
        return items
    rows = (await db.execute(select(User.id, User.avatar_url).where(User.id.in_(list(author_ids))))).all()
    avatars_by_id = {str(uid): av for uid, av in rows}
    for c in items:
        aid = c.get("author_id")
        if isinstance(aid, str) and aid in avatars_by_id:
            c["author_avatar_url"] = avatars_by_id[aid]
        raw_reps = c.get("replies")
        if isinstance(raw_reps, list):
            enriched_reps = []
            for rep in raw_reps:
                if isinstance(rep, dict):
                    rc = dict(rep)
                    raid = rc.get("author_id")
                    if isinstance(raid, str) and raid in avatars_by_id:
                        rc["author_avatar_url"] = avatars_by_id[raid]
                    enriched_reps.append(rc)
            c["replies"] = enriched_reps
    return items


@router.get("/{canvas_id}/comments")
async def get_canvas_comments(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    can_edit, _ = await resolve_canvas_access(db, canvas, current_user.id)
    raw_items = list((canvas.settings or {}).get("comments") or [])
    return {
        "canvas_id": canvas.id,
        "can_edit": can_edit,
        "items": await _enrich_comments_avatars(db, raw_items),
    }


@router.post("/{canvas_id}/comments")
async def create_canvas_comment(
    canvas_id: str,
    payload: CanvasCommentCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    clean_text = payload.text.strip()[:500]
    if not clean_text:
        raise HTTPException(status_code=400, detail="批注内容不能为空")
    if not (math.isfinite(payload.x) and math.isfinite(payload.y)):
        raise HTTPException(status_code=400, detail="无效的批注坐标")

    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, for_update=True)
    node_id = payload.node_id.strip() if payload.node_id and payload.node_id.strip() else None
    eff_x = float(payload.x)
    eff_y = float(payload.y)

    if node_id is not None:
        node = await db.get(CanvasNode, node_id)
        if node is None or node.canvas_id != canvas.id:
            raise HTTPException(status_code=404, detail="关联节点不存在或不在当前画布")
        if eff_x == 0.0 and eff_y == 0.0:
            eff_x = float(node.position_x)
            eff_y = float(node.position_y)

    comment_obj: dict[str, Any] = {
        "id": generate_id("cmt"),
        "x": round(eff_x, 1),
        "y": round(eff_y, 1),
        "text": clean_text,
        "node_id": node_id,
        "resolved": False,
        "author": user_display_name(current_user),
        "author_id": current_user.id,
        "author_avatar_url": current_user.avatar_url,
        "replies": [],
        "created_at": datetime.now(UTC).isoformat(),
    }

    c_settings = dict(canvas.settings or {})
    comments = [dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    comments.append(comment_obj)
    comments = comments[-100:]
    c_settings["comments"] = comments
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    canvas.updated_at = datetime.now(UTC)
    await db.commit()

    await _publish_comments_updated(canvas.id, comments)
    return {"comment": comment_obj, "items": comments}


@router.post("/{canvas_id}/comments/{comment_id}/reply")
async def reply_canvas_comment(
    canvas_id: str,
    comment_id: str,
    payload: CanvasCommentReplyCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    clean_text = payload.text.strip()[:400]
    if not clean_text:
        raise HTTPException(status_code=400, detail="回复内容不能为空")

    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, for_update=True)
    c_settings = dict(canvas.settings or {})
    comments = [dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    target_cmt = next((c for c in comments if c.get("id") == comment_id), None)
    if target_cmt is None:
        raise HTTPException(status_code=404, detail="未找到该批注")

    reply_obj: dict[str, Any] = {
        "id": generate_id("rpl"),
        "author": user_display_name(current_user),
        "author_id": current_user.id,
        "author_avatar_url": current_user.avatar_url,
        "text": clean_text,
        "created_at": datetime.now(UTC).isoformat(),
    }
    replies = [dict(r) for r in list(target_cmt.get("replies") or []) if isinstance(r, dict)]
    replies.append(reply_obj)
    target_cmt["replies"] = replies[-30:]

    c_settings["comments"] = comments
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    canvas.updated_at = datetime.now(UTC)
    await db.commit()

    await _publish_comments_updated(canvas.id, comments)
    return {"comment": target_cmt, "items": comments}


@router.patch("/{canvas_id}/comments/{comment_id}")
async def update_canvas_comment_resolved(
    canvas_id: str,
    comment_id: str,
    payload: CanvasCommentResolveUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.resolved is None and payload.text is None:
        raise HTTPException(status_code=400, detail="请至少提供 resolved 或 text 字段")

    clean_text: str | None = None
    if payload.text is not None:
        clean_text = payload.text.strip()
        if not clean_text or len(clean_text) > 500:
            raise HTTPException(status_code=400, detail="批注内容长度需在 1~500 字之间")

    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, for_update=True)
    can_edit, _ = await resolve_canvas_access(db, canvas, current_user.id)

    c_settings = dict(canvas.settings or {})
    comments = [dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    target_cmt = next((c for c in comments if c.get("id") == comment_id), None)
    if target_cmt is None:
        raise HTTPException(status_code=404, detail="未找到该批注")

    is_author = bool(target_cmt.get("author_id") and target_cmt.get("author_id") == current_user.id)
    is_legacy_unauthored = not str(target_cmt.get("author_id") or "").strip()
    if clean_text is not None and not (is_author or (is_legacy_unauthored and can_edit)):
        raise HTTPException(status_code=403, detail="仅批注发布人可编辑批注内容")
    if payload.resolved is not None and not (can_edit or is_author):
        raise HTTPException(status_code=403, detail="仅画布编辑者或批注发布人可修改该批注状态")

    now_utc = datetime.now(UTC)
    if payload.resolved is not None:
        target_cmt["resolved"] = bool(payload.resolved)
    if clean_text is not None:
        target_cmt["text"] = clean_text
        target_cmt["updated_at"] = now_utc.isoformat()
    c_settings["comments"] = comments
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    canvas.updated_at = now_utc
    await db.commit()

    await _publish_comments_updated(canvas.id, comments)
    return {"comment": target_cmt, "items": comments}


@router.delete("/{canvas_id}/comments/{comment_id}")
async def delete_canvas_comment(
    canvas_id: str,
    comment_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, for_update=True)
    can_edit, _ = await resolve_canvas_access(db, canvas, current_user.id)

    c_settings = dict(canvas.settings or {})
    comments = [dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    target_cmt = next((c for c in comments if c.get("id") == comment_id), None)
    if target_cmt is None:
        raise HTTPException(status_code=404, detail="未找到该批注")

    if not (can_edit or target_cmt.get("author_id") == current_user.id):
        raise HTTPException(status_code=403, detail="仅画布编辑者或批注发布人可删除该批注")

    comments = [c for c in comments if c.get("id") != comment_id]
    c_settings["comments"] = comments
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    canvas.updated_at = datetime.now(UTC)
    await db.commit()

    await _publish_comments_updated(canvas.id, comments)
    return {"ok": True, "items": comments}


@router.post("/{canvas_id}/rough-cut")
async def export_canvas_rough_cut(
    canvas_id: str,
    payload: RoughCutExportRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.effective_save_mode != "export_only":
        canvas = await get_editable_canvas(db, canvas_id, current_user.id)
    else:
        canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    await release_readonly_tx(db)
    async with _get_rough_cut_semaphore():
        return await export_storyboard_rough_cut(
            db=db,
            canvas=canvas,
            payload=payload,
            requester_user_id=current_user.id,
            storage=get_storage_provider(),
        )


@router.get("/{canvas_id}/bootstrap")
async def get_canvas_bootstrap(
    canvas_id: str,
    messages_limit: int | None = Query(default=None, ge=1, le=500),
    include_versions: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Single-roundtrip atomic bootstrap returning full canvas graph + runtime snapshot."""
    # Capture Redis Stream cursor BEFORE loading the DB graph so `latest_stream_id`
    # is never newer than the returned `nodes`/`edges` snapshot (P0-7).
    pre_stream_id = await get_latest_stream_id(canvas_id)
    # Read a lower bound before the graph. A later revision may still need
    # replay if that edit committed between the node and edge queries.
    edit_revision = await db.scalar(
        select(CanvasEditRevision.revision).where(CanvasEditRevision.canvas_id == canvas_id)
    )
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, load_graph=True)
    threads = list(
        (await db.scalars(select(Thread).where(Thread.canvas_id == canvas.id).order_by(Thread.created_at.asc()))).all()
    )
    out = CanvasRead.model_validate(canvas)
    out.threads = [ThreadRead.model_validate(t) for t in threads]
    await populate_canvases_access_metadata(db, [canvas], [out], current_user.id)

    if not include_versions:
        _trim_node_output_versions_for_bootstrap(out)
    _strip_canvas_timeline_snapshots(out)

    perm_meta = {
        "owner_id": out.owner_id,
        "owner_name": out.owner_name,
        "can_edit": out.can_edit,
        "access_role": out.access_role,
        "pending_request_id": out.pending_request_id,
    }
    runtime = await build_canvas_runtime_snapshot(
        db,
        canvas,
        current_user_id=current_user.id,
        preloaded_threads=threads,
        preloaded_perm_meta=perm_meta,
        graph_preloaded=True,
        as_models=True,
        messages_limit=messages_limit,
        pre_captured_stream_id=pre_stream_id,
    )
    runtime["edit_revision"] = edit_revision or 0
    return {
        "canvas": out,
        "runtime": runtime,
    }


@router.get("/{canvas_id}/runtime-snapshot")
async def get_canvas_runtime_snapshot(
    canvas_id: str,
    messages_limit: int | None = Query(default=None, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Hydrate threads, messages, active/recent AgentRuns, pending confirmations & stream cursor atomically."""
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    return await build_canvas_runtime_snapshot(
        db,
        canvas,
        current_user_id=current_user.id,
        as_models=True,
        messages_limit=messages_limit,
    )


@router.patch("/{canvas_id}", response_model=CanvasRead)
async def update_canvas(
    canvas_id: str,
    payload: CanvasUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CanvasRead:
    # Metadata edits do not touch the graph. Avoid loading and serializing every media version.
    metadata_only = payload.model_fields_set <= {"title", "description", "cover_url", "viewport"}
    specs_guard = payload.specs_guard
    previous_bible: dict[str, Any] | None = None
    if specs_guard is not None:
        await begin_sqlite_canvas_write(db, canvas_id)
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, load_graph=not metadata_only, for_update=True)

    old_space_type = canvas.space_type
    old_team_id = canvas.team_id
    old_folder_id = canvas.folder_id
    is_manager = await can_manage_canvas(db, canvas, current_user.id)

    updates = payload.model_dump(exclude_unset=True, exclude={"specs_guard"})
    # Strip explicit `None` on non-nullable Canvas columns BEFORE relocation/setattr logic
    # so payloads like `{"space_type": null}` never migrate a personal canvas to team space
    # and `{"title": null}` / `{"settings": null}` never cause NotNullViolationError 500s.
    for _non_nullable_key in ("title", "description", "space_type", "viewport", "settings"):
        if _non_nullable_key in updates and updates[_non_nullable_key] is None:
            updates.pop(_non_nullable_key, None)

    # Prevent ownership / space / folder / team hijacking by non-manager collaborators!
    if any(k in updates for k in ("space_type", "folder_id", "team_id")):
        if not is_manager:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅画布创建者可更改画布归属空间或文件夹",
            )
    await require_canvas_edit(db, canvas, current_user.id)

    if specs_guard is not None:
        if set(updates) != {"settings"} or set(updates["settings"]) != {"production_bible"}:
            raise HTTPException(422, "默认规格需单独保存")
        incoming = updates["settings"]["production_bible"]
        if not isinstance(incoming, dict):
            raise HTTPException(422, "无效的画布默认规格")
        folder = await db.get(CanvasFolder, canvas.folder_id, with_for_update=True) if canvas.folder_id else None
        inherited = (folder.settings or {}).get("production_bible") if folder else None
        previous_bible = dict((canvas.settings or {}).get("production_bible") or {})
        if merge_production_bible(inherited, previous_bible) != specs_guard.expected:
            raise HTTPException(409, "默认规格已有其他改动，请刷新后在画布记忆中核对")
        # Only override the answers the user opted into. Copying the effective
        # settings would permanently detach unrelated fields from the project.
        if specs_guard.keys:
            overrides = {**previous_bible, **{k: incoming.get(k) for k in specs_guard.keys}}
            managed = overrides.get("preset_managed_keys") or []
            if "default_ratio" in specs_guard.keys and "fallback_default_ratio" in managed:
                overrides["preset_managed_keys"] = [
                    k for k in managed if k not in ("default_ratio", "fallback_default_ratio")
                ]
            overrides["updated_at"] = incoming.get("updated_at")
            updates["settings"]["production_bible"] = overrides

    if any(k in updates for k in ("space_type", "folder_id", "team_id")):
        if "folder_id" in updates and updates["folder_id"] is not None:
            folder = await db.get(CanvasFolder, updates["folder_id"])
            if not await has_folder_access(db, folder, current_user.id):
                raise HTTPException(status_code=404, detail="目标文件夹不存在")
            assert folder is not None
            if not await can_manage_folder(db, folder, current_user.id):
                await require_folder_edit(db, folder, current_user.id)
            if folder.space_type == "personal":
                require_canvas_owner(canvas, current_user.id)
                updates["space_type"] = "personal"
                updates["team_id"] = None
            else:
                eff_fld_tid = folder.team_id
                if not eff_fld_tid:
                    team = await resolve_accessible_team(db, current_user, None)
                    eff_fld_tid = team.id
                if eff_fld_tid != canvas.team_id and canvas.user_id != current_user.id:
                    require_canvas_owner(canvas, current_user.id)
                updates["space_type"] = "team"
                updates["team_id"] = eff_fld_tid
            folder.updated_at = datetime.now(UTC)
        else:
            eff_space = updates.get("space_type") or canvas.space_type
            if eff_space == "personal":
                require_canvas_owner(canvas, current_user.id)
                updates["space_type"] = "personal"
                updates["team_id"] = None
                if old_space_type != "personal":
                    updates["folder_id"] = None
            else:
                updates["space_type"] = "team"
                if old_space_type != "team":
                    updates["folder_id"] = None
                req_tid = updates.get("team_id")
                if req_tid is not None:
                    team = await resolve_accessible_team(db, current_user, req_tid)
                    resolved_tid = team.id
                elif canvas.team_id and await is_team_member_or_owner(db, canvas.team_id, current_user.id):
                    resolved_tid = canvas.team_id
                else:
                    team = await resolve_accessible_team(db, current_user, None)
                    resolved_tid = team.id

                if resolved_tid != canvas.team_id:
                    if canvas.user_id != current_user.id:
                        require_canvas_owner(canvas, current_user.id)
                    if "folder_id" not in updates:
                        updates["folder_id"] = None
                updates["team_id"] = resolved_tid

    production_bible_changed = False
    if "settings" in updates:
        raw_settings_val = updates.pop("settings")
        if raw_settings_val is not None:
            raw_inc_settings = dict(raw_settings_val)
            allowed_keys = (
                _EDITOR_WRITABLE_CANVAS_SETTINGS_KEYS | _MANAGER_ONLY_CANVAS_SETTINGS_KEYS
                if is_manager
                else _EDITOR_WRITABLE_CANVAS_SETTINGS_KEYS
            )
            inc_settings = {k: v for k, v in raw_inc_settings.items() if k in allowed_keys}
            if "generation_mode" in inc_settings:
                raw_gm = inc_settings["generation_mode"]
                if raw_gm is not None:
                    if not isinstance(raw_gm, str):
                        raise HTTPException(
                            status_code=400,
                            detail="无效的生成确认模式，仅支持 smart / manual / auto",
                        )
                    norm_gm = raw_gm.strip().lower()
                    if norm_gm not in ("manual", "smart", "auto"):
                        raise HTTPException(
                            status_code=400,
                            detail="无效的生成确认模式，仅支持 smart / manual / auto",
                        )
                    inc_settings["generation_mode"] = norm_gm
            if "media_tier" in inc_settings:
                raw_mt = inc_settings["media_tier"]
                if raw_mt is not None:
                    if not isinstance(raw_mt, str):
                        raise HTTPException(
                            status_code=400,
                            detail="无效的媒体质量档位，仅支持 auto / economy / quality",
                        )
                    norm_mt = raw_mt.strip().lower()
                    if norm_mt not in ("auto", "economy", "quality"):
                        raise HTTPException(
                            status_code=400,
                            detail="无效的媒体质量档位，仅支持 auto / economy / quality",
                        )
                    inc_settings["media_tier"] = norm_mt
            cur_settings = dict(canvas.settings or {})
            if "memories" in inc_settings and inc_settings["memories"] is not None:
                inc_settings["memories"] = sanitize_memory_items(
                    inc_settings["memories"], max_items=MAX_PROJECT_MEMORIES
                )
            if "character_cards" in inc_settings and inc_settings["character_cards"] is not None:
                from app.agents.character_cards import refresh_character_cards_timestamps_on_change

                prev_cards = cur_settings.get("character_cards")
                inc_settings["character_cards"] = refresh_character_cards_timestamps_on_change(
                    prev_cards,
                    sanitize_character_cards(
                        inc_settings["character_cards"],
                        max_items=MAX_CHARACTER_CARDS,
                        existing_cards=prev_cards,
                    ),
                )
            if "production_bible" in inc_settings:
                from app.agents.character_cards import refresh_production_bible_timestamp_on_change

                inc_settings["production_bible"] = refresh_production_bible_timestamp_on_change(
                    cur_settings.get("production_bible"),
                    sanitize_production_bible(inc_settings["production_bible"]),
                )
                production_bible_changed = cur_settings.get("production_bible") != inc_settings.get("production_bible")
            if inc_settings:
                merged_settings = {**cur_settings, **inc_settings}
                canvas.settings = merged_settings
                flag_modified(canvas, "settings")

    if "viewport" in updates:
        raw_viewport_val = updates.pop("viewport")
        if raw_viewport_val is not None:
            canvas.viewport = dict(raw_viewport_val)
            flag_modified(canvas, "viewport")

    for k, v in updates.items():
        setattr(canvas, k, v)

    # Guarantee invariant: team root canvases can never end up with `team_id == None`
    if canvas.space_type == "team" and canvas.folder_id is None and canvas.team_id is None:
        fallback_team = await resolve_accessible_team(db, current_user, None)
        canvas.team_id = fallback_team.id

    cancel_events: list[CanvasEvent] = []
    revoke_events: list[CanvasEvent] = []
    canvas_relocated_or_moved = False
    if (old_space_type == "team" and canvas.space_type == "personal") or (
        old_team_id is not None and old_team_id != canvas.team_id
    ):
        canvas_relocated_or_moved = True
        await cleanup_resource_permissions(db, canvas_ids=[canvas.id])
        cancel_events, revoke_events = await _prepare_relocated_canvas_revocations(db, [canvas])
    elif (
        old_space_type == "team"
        and canvas.space_type == "team"
        and old_team_id == canvas.team_id
        and old_folder_id is not None
        and old_folder_id != canvas.folder_id
    ):
        canvas_relocated_or_moved = True
        cancel_events, revoke_events = await _prepare_same_team_folder_move_revocations(db, [(canvas, old_folder_id)])

    canvas.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(canvas, attribute_names=["updated_at"])
    await flush_pending_user_revocations(db)
    if canvas_relocated_or_moved:
        await _safe_set_canvas_revoked(canvas.id)

    for ev in (*cancel_events, *revoke_events):
        await _safe_publish(ev.canvas_id, ev)

    eff_bible: dict[str, Any] | None = None
    should_compute_eff_bible = (
        production_bible_changed or old_folder_id != canvas.folder_id or canvas.folder_id is not None
    )
    if should_compute_eff_bible:
        old_folder_bible = None
        if old_folder_id and old_folder_id != canvas.folder_id:
            old_fld = await db.get(CanvasFolder, old_folder_id)
            if old_fld is not None:
                old_folder_bible = (old_fld.settings or {}).get("production_bible")
        eff_folder_bible = None
        if canvas.folder_id:
            fld_pb = await db.get(CanvasFolder, canvas.folder_id)
            if fld_pb is not None:
                eff_folder_bible = (fld_pb.settings or {}).get("production_bible")
        eff_bible = merge_production_bible(
            eff_folder_bible,
            (canvas.settings or {}).get("production_bible"),
        )
        folder_bible_changed = old_folder_id != canvas.folder_id and old_folder_bible != eff_folder_bible
        if production_bible_changed or folder_bible_changed:
            try:
                await publish_canvas_event(
                    canvas.id,
                    CanvasEvent(
                        type="canvas.settings.updated",
                        canvas_id=canvas.id,
                        data={"production_bible": eff_bible},
                    ),
                )
            except Exception:
                pass
    else:
        eff_bible = merge_production_bible(
            None,
            (canvas.settings or {}).get("production_bible"),
        )

    if metadata_only:
        out = CanvasRead.model_validate(
            {
                k: getattr(canvas, k)
                for k in (
                    "id",
                    "title",
                    "description",
                    "space_type",
                    "team_id",
                    "folder_id",
                    "cover_url",
                    "viewport",
                    "created_at",
                    "updated_at",
                )
            }
        )
        out.settings = _strip_bulky_list_settings(canvas.settings)
        await populate_canvases_access_metadata(db, [canvas], [out], current_user.id)
        return out

    threads = (
        await db.scalars(select(Thread).where(Thread.canvas_id == canvas.id).order_by(Thread.created_at.asc()))
    ).all()
    out = _strip_canvas_timeline_snapshots(CanvasRead.model_validate(canvas))
    if previous_bible is not None:
        out.previous_production_bible = previous_bible
    if eff_bible is not None or "production_bible" in (out.settings or {}):
        out.settings = {**(out.settings or {}), "production_bible": eff_bible}
    out.threads = [ThreadRead.model_validate(t) for t in threads]
    await populate_canvases_access_metadata(db, [canvas], [out], current_user.id)
    return out


@router.delete("/{canvas_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_canvas(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    if not await can_manage_canvas(db, canvas, current_user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅画布创建者可删除画布",
        )
    cid = canvas.id
    cancel_events = await cancel_runs_for_revoked_access(db, [cid], keep_user_ids=None)
    await cleanup_resource_permissions(db, canvas_ids=[cid])
    await db.delete(canvas)
    await db.commit()
    await flush_pending_user_revocations(db)
    await _safe_set_canvas_revoked(cid)
    for ev in cancel_events:
        await _safe_publish(ev.canvas_id, ev)
    await _safe_publish(
        cid,
        CanvasEvent(
            type="canvas.access.revoked",
            canvas_id=cid,
            data={"revoke_all": True, "reason": "canvas_deleted"},
        ),
    )
    await _safe_delete_canvas_stream(cid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
