"""Multi-team CRUD, member invitations, invite codes, and default team auto-provisioning."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import (
    cancel_user_runs_on_canvases,
    cleanup_resource_permissions,
    flush_pending_user_revocations,
    is_team_member_or_owner,
    mark_request_notifications_resolved,
    queue_user_revocation,
    user_display_name,
)
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.redis import (
    publish_canvas_event,
    publish_user_notification_event,
    set_canvas_revoked,
)
from app.core.security import get_current_user
from app.models.asset import Asset
from app.models.canvas import Canvas
from app.models.collaboration import (
    EditPermissionGrant,
    EditPermissionRequest,
    UserNotification,
)
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.style_card import UserStyleCard
from app.models.team import Team, TeamMember, generate_team_invite_code
from app.models.user import User
from app.schemas.canvas import TeamCreate, TeamRead, TeamUpdate
from app.services.library_ops import (
    _is_postgres,
    json_text_field,
    soft_delete_asset_in_place,
)
from app.storage import get_storage_provider
from app.storage.auth import extract_storage_object_key, normalize_storage_object_key

router = APIRouter(prefix="/teams", tags=["teams"])


class TeamMemberInviteRequest(BaseModel):
    identifier: str = Field(..., min_length=1, max_length=255)


async def get_user_accessible_team_ids(
    db: AsyncSession | None, user_id: str | None
) -> set[str]:
    """Return all `Team.id`s where `user_id` is owner or active member."""
    if db is None or not user_id:
        return set()
    owned = set((await db.scalars(select(Team.id).where(Team.owner_id == user_id))).all())
    joined = set(
        (await db.scalars(select(TeamMember.team_id).where(TeamMember.user_id == user_id))).all()
    )
    return owned | joined


class TeamJoinByCodeRequest(BaseModel):
    invite_code: str = Field(..., min_length=1, max_length=128)


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    try:
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


def default_team_name_for_user(user: User) -> str:
    display = (user.nickname or user.username or "用户").strip()
    return f"{display}的团队"


async def _ensure_team_invite_code(
    db: AsyncSession,
    team: Team,
    *,
    commit_if_clean: bool = False,
) -> None:
    if team.invite_code:
        return
    was_clean = not db.new and not db.dirty and not db.deleted
    team.invite_code = generate_team_invite_code()
    if commit_if_clean and was_clean:
        await db.commit()
        await db.refresh(team)
    else:
        await db.flush()


async def _serialize_teams(
    db: AsyncSession,
    teams: Sequence[Team],
    current_user_id: str,
) -> list[TeamRead]:
    if not teams:
        return []
    tids = [t.id for t in teams]
    count_rows = (
        await db.execute(
            select(TeamMember.team_id, func.count(TeamMember.id))
            .where(TeamMember.team_id.in_(tids), TeamMember.user_id != Team.owner_id)
            .join(Team, Team.id == TeamMember.team_id)
            .group_by(TeamMember.team_id)
        )
    ).all()
    counts_by_tid = {str(tid): int(cnt) for tid, cnt in count_rows}

    return [
        TeamRead(
            id=t.id,
            name=t.name,
            owner_id=t.owner_id,
            is_default=t.is_default,
            role="owner" if t.owner_id == current_user_id else "member",
            member_count=1 + counts_by_tid.get(t.id, 0),
            invite_code=t.invite_code if t.owner_id == current_user_id else None,
            created_at=t.created_at,
            updated_at=t.updated_at,
        )
        for t in teams
    ]


async def ensure_user_default_team(db: AsyncSession, user: User) -> Team:
    """Ensure the user has at least their initial '<昵称>的团队' and backfill legacy team items."""
    teams = list(
        (
            await db.scalars(
                select(Team)
                .where(Team.owner_id == user.id)
                .order_by(Team.is_default.desc(), Team.created_at.asc())
            )
        ).all()
    )
    if not teams and db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        await db.scalar(select(User).where(User.id == user.id).with_for_update())
        teams = list(
            (
                await db.scalars(
                    select(Team)
                    .where(Team.owner_id == user.id)
                    .order_by(Team.is_default.desc(), Team.created_at.asc())
                )
            ).all()
        )

    if teams:
        default_team = teams[0]
        await _ensure_team_invite_code(db, default_team, commit_if_clean=True)
    else:
        default_team = Team(
            owner_id=user.id,
            name=default_team_name_for_user(user),
            is_default=True,
            invite_code=generate_team_invite_code(),
        )
        db.add(default_team)
        await db.flush()

        # Backfill any pre-existing team folders/canvases created before multi-team support
        await db.execute(
            update(CanvasFolder)
            .where(
                CanvasFolder.user_id == user.id,
                CanvasFolder.space_type == "team",
                CanvasFolder.team_id.is_(None),
            )
            .values(team_id=default_team.id)
        )
        await db.execute(
            update(Canvas)
            .where(
                Canvas.user_id == user.id,
                Canvas.space_type == "team",
                Canvas.team_id.is_(None),
            )
            .values(team_id=default_team.id)
        )
        await db.commit()
        await db.refresh(default_team)

    return default_team


async def resolve_accessible_team(
    db: AsyncSession, user: User, team_id: str | None
) -> Team:
    """Return requested team if user is owner or member, or fallback to user's default team."""
    if team_id:
        team = await db.get(Team, team_id)
        if team is None or not await is_team_member_or_owner(db, team.id, user.id):
            raise HTTPException(status_code=404, detail="团队不存在或无权访问")
        await _ensure_team_invite_code(db, team, commit_if_clean=True)
        return team
    return await ensure_user_default_team(db, user)


@router.get("", response_model=list[TeamRead])
async def list_teams(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[TeamRead]:
    await ensure_user_default_team(db, current_user)
    member_tids_subq = select(TeamMember.team_id).where(TeamMember.user_id == current_user.id)
    teams = list(
        (
            await db.scalars(
                select(Team).where(
                    or_(
                        Team.owner_id == current_user.id,
                        Team.id.in_(member_tids_subq),
                    )
                )
            )
        ).all()
    )

    backfilled = False
    for tm in teams:
        if not tm.invite_code:
            tm.invite_code = generate_team_invite_code()
            backfilled = True
    if backfilled:
        await db.commit()
        for tm in teams:
            await db.refresh(tm)

    teams.sort(
        key=lambda t: (
            0
            if (t.owner_id == current_user.id and t.is_default)
            else (1 if t.is_default else 2),
            t.created_at,
        )
    )
    return await _serialize_teams(db, teams, current_user.id)


@router.post("/join", response_model=TeamRead)
async def join_team_by_invite_code(
    payload: TeamJoinByCodeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TeamRead:
    code = payload.invite_code.strip()
    if not code:
        raise HTTPException(status_code=400, detail="邀请码不能为空")

    team = await db.scalar(select(Team).where(Team.invite_code == code))
    if team is None:
        raise HTTPException(status_code=404, detail="邀请码无效或已过期")

    if team.owner_id != current_user.id:
        existing = await db.scalar(
            select(TeamMember).where(
                TeamMember.team_id == team.id,
                TeamMember.user_id == current_user.id,
            )
        )
        if existing is None:
            try:
                async with db.begin_nested():
                    db.add(TeamMember(team_id=team.id, user_id=current_user.id, role="member"))
                    await db.flush()
            except IntegrityError:
                await db.scalar(
                    select(TeamMember).where(
                        TeamMember.team_id == team.id,
                        TeamMember.user_id == current_user.id,
                    )
                )
            else:
                await db.commit()
                await db.refresh(team)

    return (await _serialize_teams(db, [team], current_user.id))[0]


@router.post("", response_model=TeamRead, status_code=status.HTTP_201_CREATED)
async def create_team(
    payload: TeamCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TeamRead:
    await ensure_user_default_team(db, current_user)
    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="团队名称不能为空")

    team = Team(
        owner_id=current_user.id,
        name=clean_name,
        is_default=False,
        invite_code=generate_team_invite_code(),
    )
    db.add(team)
    await db.commit()
    await db.refresh(team)
    return (await _serialize_teams(db, [team], current_user.id))[0]


@router.get("/{team_id}/members")
async def list_team_members(
    team_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    team = await resolve_accessible_team(db, current_user, team_id)

    items: list[dict[str, Any]] = []
    owner = await db.get(User, team.owner_id)
    if owner is not None:
        items.append(
            {
                "user_id": owner.id,
                "username": owner.username,
                "nickname": owner.nickname,
                "email": owner.email,
                "avatar_url": owner.avatar_url,
                "role": "owner",
                "joined_at": team.created_at,
            }
        )

    rows = (
        await db.execute(
            select(TeamMember, User)
            .join(User, User.id == TeamMember.user_id)
            .where(TeamMember.team_id == team.id, TeamMember.user_id != team.owner_id)
            .order_by(TeamMember.created_at.asc())
        )
    ).all()
    for tm, u in rows:
        items.append(
            {
                "user_id": u.id,
                "username": u.username,
                "nickname": u.nickname,
                "email": u.email,
                "avatar_url": u.avatar_url,
                "role": "member",
                "joined_at": tm.created_at,
            }
        )
    return items


@router.post("/{team_id}/members")
async def add_team_member(
    team_id: str,
    payload: TeamMemberInviteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="团队不存在")
    if team.owner_id != current_user.id:
        if await is_team_member_or_owner(db, team.id, current_user.id):
            raise HTTPException(status_code=403, detail="仅团队创建者可邀请成员")
        raise HTTPException(status_code=404, detail="团队不存在")

    ident = payload.identifier.strip()
    if not ident:
        raise HTTPException(status_code=400, detail="请输入用户名或邮箱")

    target = await db.scalar(
        select(User).where(
            or_(
                func.lower(User.username) == ident.lower(),
                func.lower(User.email) == ident.lower(),
            )
        )
    )
    if target is None:
        raise HTTPException(status_code=404, detail="未找到该用户名或邮箱对应的用户")

    if target.id == team.owner_id:
        return {
            "user_id": target.id,
            "username": target.username,
            "nickname": target.nickname,
            "email": target.email,
            "avatar_url": target.avatar_url,
            "role": "owner",
            "joined_at": team.created_at,
        }

    existing_tm = await db.scalar(
        select(TeamMember).where(
            TeamMember.team_id == team.id,
            TeamMember.user_id == target.id,
        )
    )
    if existing_tm is None:
        inserted_new = False
        tm = TeamMember(team_id=team.id, user_id=target.id, role="member")
        try:
            async with db.begin_nested():
                db.add(tm)
                await db.flush()
            inserted_new = True
        except IntegrityError:
            existing_tm = await db.scalar(
                select(TeamMember).where(
                    TeamMember.team_id == team.id,
                    TeamMember.user_id == target.id,
                )
            )
            if existing_tm is None:
                raise
            tm = existing_tm

        if inserted_new:
            actor_name = user_display_name(current_user) or "协作者"
            db.add(
                UserNotification(
                    recipient_user_id=target.id,
                    actor_user_id=current_user.id,
                    kind="team_invited",
                    title=f"{actor_name} 邀请你加入了团队「{team.name}」",
                    body="",
                    is_read=False,
                    payload={
                        "team_id": team.id,
                        "team_name": team.name,
                        "actor_name": actor_name,
                    },
                )
            )
            await db.commit()
            await db.refresh(tm)
            await publish_user_notification_event(
                target.id,
                {
                    "type": "notification.updated",
                    "reason": "team_invited",
                    "team_id": team.id,
                },
            )
    else:
        tm = existing_tm

    return {
        "user_id": target.id,
        "username": target.username,
        "nickname": target.nickname,
        "email": target.email,
        "avatar_url": target.avatar_url,
        "role": "member",
        "joined_at": tm.created_at,
    }


@router.post("/{team_id}/invite-code/reset", response_model=TeamRead)
async def reset_team_invite_code(
    team_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TeamRead:
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="团队不存在")
    if team.owner_id != current_user.id:
        if await is_team_member_or_owner(db, team.id, current_user.id):
            raise HTTPException(status_code=403, detail="仅团队创建者可重置邀请码")
        raise HTTPException(status_code=404, detail="团队不存在")

    team.invite_code = generate_team_invite_code()
    team.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(team)
    return (await _serialize_teams(db, [team], current_user.id))[0]


@router.delete("/{team_id}/members/{member_user_id}")
async def remove_team_member(
    team_id: str,
    member_user_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    team = await db.get(Team, team_id)
    if team is None or not await is_team_member_or_owner(db, team.id, current_user.id):
        raise HTTPException(status_code=404, detail="团队不存在")
    if member_user_id == team.owner_id:
        raise HTTPException(status_code=400, detail="不能移除团队创建者")
    if team.owner_id != current_user.id and member_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="仅团队创建者可移除其他成员")

    now_utc = datetime.now(UTC)
    await db.execute(
        delete(TeamMember).where(
            TeamMember.team_id == team.id,
            TeamMember.user_id == member_user_id,
        )
    )

    fids = list(
        (await db.scalars(select(CanvasFolder.id).where(CanvasFolder.team_id == team.id))).all()
    )
    cid_clauses = [Canvas.team_id == team.id]
    if fids:
        cid_clauses.append(Canvas.folder_id.in_(fids))
    cids = list(dict.fromkeys((await db.scalars(select(Canvas.id).where(or_(*cid_clauses)))).all()))

    # Reassign team-scoped folders & canvases created by departing member to `team.owner_id`
    await db.execute(
        update(CanvasFolder)
        .where(
            CanvasFolder.team_id == team.id,
            CanvasFolder.space_type == "team",
            CanvasFolder.user_id == member_user_id,
        )
        .values(user_id=team.owner_id, updated_at=now_utc)
    )
    await db.execute(
        update(Canvas)
        .where(
            Canvas.team_id == team.id,
            Canvas.space_type == "team",
            Canvas.user_id == member_user_id,
        )
        .values(user_id=team.owner_id, updated_at=now_utc)
    )
    await db.execute(
        update(UserStyleCard)
        .where(
            UserStyleCard.team_id == team.id,
            UserStyleCard.space_type == "team",
            UserStyleCard.user_id == member_user_id,
        )
        .values(user_id=team.owner_id, updated_at=now_utc)
    )

    # Reassign departing member's team WorkflowTemplates & team Assets to `team.owner_id`
    is_pg = _is_postgres(db)
    tpl_tid_expr = json_text_field(WorkflowTemplate.graph_data, "team_id", is_pg=is_pg)
    departed_templates = list(
        (
            await db.scalars(
                select(WorkflowTemplate).where(
                    WorkflowTemplate.space_type == "team",
                    WorkflowTemplate.user_id == member_user_id,
                    tpl_tid_expr == team.id,
                )
            )
        ).all()
    )
    for tpl in departed_templates:
        if str((tpl.graph_data or {}).get("team_id") or "").strip() == team.id:
            tpl.user_id = team.owner_id
            tpl.updated_at = now_utc

    meta_uid_expr = json_text_field(Asset.meta, "user_id", is_pg=is_pg)
    meta_tid_expr = json_text_field(Asset.meta, "team_id", is_pg=is_pg)
    asset_team_clauses: list[Any] = [meta_tid_expr == team.id]
    if cids:
        asset_team_clauses.append(Asset.canvas_id.in_(cids))
    cids_set = set(cids)
    departed_assets = list(
        (
            await db.scalars(
                select(Asset).where(
                    meta_uid_expr == member_user_id,
                    or_(*asset_team_clauses),
                )
            )
        ).all()
    )
    for ast in departed_assets:
        meta = dict(ast.meta or {})
        if str(meta.get("user_id") or "").strip() != member_user_id:
            continue
        ast_tid = str(meta.get("team_id") or "").strip()
        is_this_team = ast_tid == team.id or (
            ast.canvas_id in cids_set and (not ast_tid or ast_tid == team.id)
        )
        if not is_this_team:
            continue
        if not str(meta.get("original_user_id") or "").strip():
            meta["original_user_id"] = member_user_id
        meta["user_id"] = team.owner_id
        ast.meta = meta
        ast.updated_at = now_utc
        flag_modified(ast, "meta")

    grant_clauses = []
    req_clauses = []
    if cids:
        grant_clauses.append(
            and_(
                EditPermissionGrant.resource_type == "canvas",
                EditPermissionGrant.resource_id.in_(cids),
            )
        )
        req_clauses.append(
            and_(
                EditPermissionRequest.resource_type == "canvas",
                EditPermissionRequest.resource_id.in_(cids),
            )
        )
    if fids:
        grant_clauses.append(
            and_(
                EditPermissionGrant.resource_type == "folder",
                EditPermissionGrant.resource_id.in_(fids),
            )
        )
        req_clauses.append(
            and_(
                EditPermissionRequest.resource_type == "folder",
                EditPermissionRequest.resource_id.in_(fids),
            )
        )

    if grant_clauses:
        await db.execute(
            delete(EditPermissionGrant).where(
                EditPermissionGrant.grantee_user_id == member_user_id,
                or_(*grant_clauses),
            )
        )

    if req_clauses:
        member_pending_ids = set(
            (
                await db.scalars(
                    select(EditPermissionRequest.id).where(
                        EditPermissionRequest.requester_user_id == member_user_id,
                        EditPermissionRequest.status == "pending",
                        or_(*req_clauses),
                    )
                )
            ).all()
        )
        if member_pending_ids:
            await db.execute(
                update(EditPermissionRequest)
                .where(EditPermissionRequest.id.in_(member_pending_ids))
                .values(status="rejected", updated_at=now_utc)
            )
            await mark_request_notifications_resolved(
                db,
                member_pending_ids,
                request_status="rejected",
            )

        # Reassign pending requests on departed member's team resources to `team.owner_id`
        reassigned_req_ids = set(
            (
                await db.scalars(
                    select(EditPermissionRequest.id).where(
                        EditPermissionRequest.owner_user_id == member_user_id,
                        EditPermissionRequest.status == "pending",
                        or_(*req_clauses),
                    )
                )
            ).all()
        )
        if reassigned_req_ids:
            await db.execute(
                update(EditPermissionRequest)
                .where(EditPermissionRequest.id.in_(reassigned_req_ids))
                .values(owner_user_id=team.owner_id, updated_at=now_utc)
            )
            departed_mgr_notifs = (
                await db.scalars(
                    select(UserNotification)
                    .where(
                        UserNotification.recipient_user_id == member_user_id,
                        UserNotification.kind == "edit_request",
                    )
                    .order_by(UserNotification.created_at.desc())
                    .limit(500)
                )
            ).all()
            for dn in departed_mgr_notifs:
                if str((dn.payload or {}).get("request_id") or "") in reassigned_req_ids:
                    dn.is_read = True
                    dn.updated_at = now_utc

    cancel_events = await cancel_user_runs_on_canvases(
        db,
        user_id=member_user_id,
        canvas_ids=cids,
    )
    queue_user_revocation(db, member_user_id, "team_member_removed")
    await db.commit()
    await flush_pending_user_revocations(db)
    await publish_user_notification_event(
        member_user_id,
        {
            "type": "notification.updated",
            "reason": "team_member_removed",
            "team_id": team.id,
        },
    )

    for ev in cancel_events:
        await _safe_publish(ev.canvas_id, ev)
    for cid in cids:
        await _safe_publish(
            cid,
            CanvasEvent(
                type="canvas.access.revoked",
                canvas_id=cid,
                data={"user_id": member_user_id},
            ),
        )

    return {"ok": True}


@router.patch("/{team_id}", response_model=TeamRead)
async def update_team(
    team_id: str,
    payload: TeamUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TeamRead:
    team = await db.get(Team, team_id)
    if team is None or team.owner_id != current_user.id:
        raise HTTPException(status_code=404, detail="团队不存在")

    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="团队名称不能为空")

    team.name = clean_name
    team.updated_at = datetime.now(UTC)
    await _ensure_team_invite_code(db, team, commit_if_clean=False)
    await db.commit()
    await db.refresh(team)
    return (await _serialize_teams(db, [team], current_user.id))[0]


@router.delete("/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_team(
    team_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from app.api.v1.canvases import cancel_runs_for_revoked_access

    team = await db.get(Team, team_id)
    if team is None or team.owner_id != current_user.id:
        raise HTTPException(status_code=404, detail="团队不存在")
    if team.is_default:
        raise HTTPException(status_code=400, detail="默认团队不可删除")

    team_fids = list(
        (await db.scalars(select(CanvasFolder.id).where(CanvasFolder.team_id == team.id))).all()
    )
    cid_clauses = [Canvas.team_id == team.id]
    if team_fids:
        cid_clauses.append(Canvas.folder_id.in_(team_fids))
    team_cids = list(
        dict.fromkeys((await db.scalars(select(Canvas.id).where(or_(*cid_clauses)))).all())
    )
    member_uids = list(
        (
            await db.scalars(
                select(TeamMember.user_id).where(
                    TeamMember.team_id == team.id,
                    TeamMember.user_id != team.owner_id,
                )
            )
        ).all()
    )
    cancel_events = await cancel_runs_for_revoked_access(
        db, team_cids, keep_user_ids=None
    )
    await cleanup_resource_permissions(
        db,
        canvas_ids=team_cids,
        folder_ids=team_fids,
    )

    # Clean up orphan team WorkflowTemplates and soft-delete orphan team Assets for this team
    is_pg = _is_postgres(db)
    now_utc = datetime.now(UTC)
    tpl_tid_expr = json_text_field(WorkflowTemplate.graph_data, "team_id", is_pg=is_pg)
    team_templates = list(
        (
            await db.scalars(
                select(WorkflowTemplate).where(
                    WorkflowTemplate.space_type == "team",
                    tpl_tid_expr == team.id,
                )
            )
        ).all()
    )
    for tpl in team_templates:
        if str((tpl.graph_data or {}).get("team_id") or "").strip() == team.id:
            await db.delete(tpl)

    meta_tid_expr = json_text_field(Asset.meta, "team_id", is_pg=is_pg)
    orphan_asset_clauses: list[Any] = [meta_tid_expr == team.id]
    if team_cids:
        orphan_asset_clauses.append(Asset.canvas_id.in_(team_cids))
    orphan_assets = list(
        (
            await db.scalars(
                select(Asset).where(or_(*orphan_asset_clauses))
            )
        ).all()
    )
    team_cids_set = set(team_cids)
    for ast in orphan_assets:
        meta = dict(ast.meta or {})
        ast_tid = str(meta.get("team_id") or "").strip()
        is_team_match = ast_tid == team.id or (
            ast.canvas_id in team_cids_set and (not ast_tid or ast_tid == team.id)
        )
        if not is_team_match:
            continue
        soft_delete_asset_in_place(ast, scope="library")
        soft_delete_asset_in_place(ast, scope="history")
        ast_meta = dict(ast.meta or {})
        ast_meta["team_deleted"] = True
        ast.meta = ast_meta
        flag_modified(ast, "meta")
        ast.updated_at = now_utc

    team_style_cards = list(
        (
            await db.scalars(
                select(UserStyleCard).where(UserStyleCard.team_id == team.id)
            )
        ).all()
    )
    orphan_style_previews: list[tuple[str, str]] = []
    for sc_row in team_style_cards:
        for raw_u in list(sc_row.preview_image_urls or []):
            u_str = str(raw_u or "").strip()
            if u_str:
                orphan_style_previews.append((sc_row.id, u_str))
        await db.delete(sc_row)

    for uid in member_uids:
        if uid:
            queue_user_revocation(db, str(uid), "team_deleted")
    await db.flush()
    await db.delete(team)
    await db.commit()
    await flush_pending_user_revocations(db)

    if orphan_style_previews:
        with contextlib.suppress(Exception):
            storage = get_storage_provider()
            for sid, raw_u in orphan_style_previews:
                prefix = f"styles/{sid}/"
                obj_key = extract_storage_object_key(raw_u, storage=storage)
                if not obj_key:
                    stripped = unquote(raw_u.split("?", 1)[0].split("#", 1)[0]).lstrip("/")
                    idx_sp = stripped.lower().find(prefix.lower())
                    if idx_sp == 0 or (idx_sp > 0 and stripped[idx_sp - 1] == "/"):
                        obj_key = normalize_storage_object_key(stripped[idx_sp:])
                if obj_key and obj_key.startswith(prefix) and len(obj_key.split("/")) == 3:
                    with contextlib.suppress(Exception):
                        await storage.delete(obj_key)

    for ev in cancel_events:
        await _safe_publish(ev.canvas_id, ev)
    for cid in team_cids:
        try:
            await set_canvas_revoked(cid)
        except Exception:
            pass
        await _safe_publish(
            cid,
            CanvasEvent(
                type="canvas.access.revoked",
                canvas_id=cid,
                data={"revoke_all": True, "reason": "team_deleted"},
            ),
        )
    for uid in member_uids:
        await publish_user_notification_event(
            uid,
            {
                "type": "notification.updated",
                "reason": "team_deleted",
                "team_id": team_id,
            },
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
