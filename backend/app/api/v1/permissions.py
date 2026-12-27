"""Edit permission requests, approvals, direct grants, collaborators list, and revocations."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import (
    can_manage_canvas,
    can_manage_folder,
    cancel_user_runs_on_canvases,
    cleanup_resource_permissions,
    flush_pending_user_revocations,
    get_accessible_canvas,
    has_canvas_access,
    has_folder_access,
    is_team_member_or_owner,
    mark_request_notifications_resolved,
    queue_user_revocation,
    resolve_canvas_access,
    resolve_canvas_permission_metadata,
    resolve_folder_access,
    user_display_name,
)
from app.api.v1.folders import _get_accessible_folder
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.redis import publish_canvas_event, publish_user_notification_event
from app.core.security import get_current_user
from app.models.canvas import Canvas
from app.models.collaboration import (
    EditPermissionGrant,
    EditPermissionRequest,
    UserNotification,
)
from app.models.folder import CanvasFolder
from app.models.team import Team
from app.models.user import User

__all__ = [
    "cleanup_resource_permissions",
    "router",
]

router = APIRouter(prefix="/permissions", tags=["permissions"])

ResourceType = Literal["canvas", "folder"]


class PermissionRequestCreate(BaseModel):
    resource_type: ResourceType
    resource_id: str = Field(..., min_length=1, max_length=64)
    message: str = Field(default="", max_length=500)


class PermissionRequestResolve(BaseModel):
    action: Literal["approve", "reject"]
    grant_scope: ResourceType | None = None
    expected_folder_id: str | None = Field(default=None, min_length=1, max_length=64)


class PermissionGrantCreate(BaseModel):
    resource_type: ResourceType
    resource_id: str = Field(..., min_length=1, max_length=64)
    user_id: str = Field(..., min_length=1, max_length=64)


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    try:
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


async def _mark_owner_request_notifications(
    db: AsyncSession,
    owner_user_id: str | None,
    request_ids: set[str],
    *,
    request_status: str,
    resolved_scope: str | None = None,
) -> None:
    _ = owner_user_id
    await mark_request_notifications_resolved(
        db,
        request_ids,
        request_status=request_status,
        resolved_scope=resolved_scope,
    )


@router.post("/requests")
async def create_edit_permission_request(
    payload: PermissionRequestCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.resource_type == "canvas":
        canvas = await get_accessible_canvas(db, payload.resource_id, current_user.id, for_update=True)
        folder = await db.get(CanvasFolder, canvas.folder_id) if canvas.folder_id else None
        owner_id = canvas.user_id
        space_type = canvas.space_type
        team_id = canvas.team_id
        can_edit, _ = await resolve_canvas_access(db, canvas, current_user.id)
        target_label = f"画布「{canvas.title}」"
        canvas_id_val: str | None = canvas.id
        canvas_title_val: str | None = canvas.title
        folder_id_val: str | None = folder.id if folder else canvas.folder_id
        folder_name_val: str | None = folder.name if folder else None
        notify_canvas_ids = [canvas.id]
        raw_manager_candidates = [
            canvas.user_id,
            folder.user_id if folder else None,
        ]
    else:
        folder = await _get_accessible_folder(db, payload.resource_id, current_user, for_update=True)
        owner_id = folder.user_id
        space_type = folder.space_type
        team_id = folder.team_id
        can_edit, _ = await resolve_folder_access(db, folder, current_user.id)
        target_label = f"项目「{folder.name}」"
        canvas_id_val = None
        canvas_title_val = None
        folder_id_val = folder.id
        folder_name_val = folder.name
        notify_canvas_ids = list((await db.scalars(select(Canvas.id).where(Canvas.folder_id == folder.id))).all())
        raw_manager_candidates = [folder.user_id]

    if space_type != "team":
        raise HTTPException(status_code=400, detail="仅团队空间内的项目或画布支持申请协作编辑权限")

    team = await db.get(Team, team_id) if team_id else None
    if team is not None:
        raw_manager_candidates.append(team.owner_id)

    manager_ids: list[str] = []
    for mid in raw_manager_candidates:
        if not mid or mid == current_user.id or mid in manager_ids:
            continue
        if team_id and not await is_team_member_or_owner(db, team_id, mid):
            continue
        manager_ids.append(mid)

    if can_edit or not manager_ids:
        raise HTTPException(status_code=400, detail="你已拥有编辑权限，无需重复申请")

    primary_owner_id = owner_id if (owner_id and owner_id in manager_ids) else manager_ids[0]
    clean_msg = payload.message.strip()
    actor_name = user_display_name(current_user) or "协作者"
    notif_title = f"{actor_name} 申请编辑{target_label}"

    existing_req = await db.scalar(
        select(EditPermissionRequest)
        .where(
            EditPermissionRequest.resource_type == payload.resource_type,
            EditPermissionRequest.resource_id == payload.resource_id,
            EditPermissionRequest.requester_user_id == current_user.id,
            EditPermissionRequest.status == "pending",
        )
        .order_by(EditPermissionRequest.created_at.desc())
    )

    if existing_req is not None:
        req = existing_req
        req.owner_user_id = primary_owner_id
        req.message = clean_msg
        req.updated_at = datetime.now(UTC)
    else:
        req = EditPermissionRequest(
            resource_type=payload.resource_type,
            resource_id=payload.resource_id,
            requester_user_id=current_user.id,
            owner_user_id=primary_owner_id,
            message=clean_msg,
            status="pending",
        )
        db.add(req)
        await db.flush()

    notif_payload: dict[str, Any] = {
        "request_id": req.id,
        "resource_type": payload.resource_type,
        "resource_id": payload.resource_id,
        "canvas_id": canvas_id_val,
        "canvas_title": canvas_title_val,
        "folder_id": folder_id_val,
        "folder_name": folder_name_val,
        "team_id": team_id,
        "actor_id": current_user.id,
        "actor_name": actor_name,
        "request_status": "pending",
    }

    existing_notifs_by_mgr: dict[str, UserNotification] = {}
    if existing_req is not None:
        mgr_notifs = (
            await db.scalars(
                select(UserNotification)
                .where(
                    UserNotification.recipient_user_id.in_(manager_ids),
                    UserNotification.kind == "edit_request",
                    UserNotification.payload["request_id"].as_string() == req.id,
                )
                .order_by(UserNotification.created_at.desc())
            )
        ).all()
        for n in mgr_notifs:
            existing_notifs_by_mgr.setdefault(n.recipient_user_id, n)

    now_utc = datetime.now(UTC)
    for mgr_id in manager_ids:
        matched_notif = existing_notifs_by_mgr.get(mgr_id)
        if matched_notif is not None:
            matched_notif.title = notif_title
            matched_notif.body = clean_msg
            matched_notif.payload = dict(notif_payload)
            matched_notif.created_at = now_utc
            matched_notif.is_read = False
            matched_notif.updated_at = now_utc
            flag_modified(matched_notif, "payload")
        else:
            db.add(
                UserNotification(
                    recipient_user_id=mgr_id,
                    actor_user_id=current_user.id,
                    kind="edit_request",
                    title=notif_title,
                    body=clean_msg,
                    is_read=False,
                    payload=dict(notif_payload),
                )
            )

    await db.commit()
    await db.refresh(req)

    for mgr_id in manager_ids:
        await publish_user_notification_event(
            mgr_id,
            {
                "type": "notification.updated",
                "reason": "edit_request",
                "request_id": req.id,
            },
        )

    for cid in notify_canvas_ids:
        for mgr_id in manager_ids:
            await _safe_publish(
                cid,
                CanvasEvent(
                    type="notification.created",
                    canvas_id=cid,
                    data={
                        "recipient_user_id": mgr_id,
                        "kind": "edit_request",
                        "request_id": req.id,
                    },
                ),
            )

    return {
        "id": req.id,
        "request_id": req.id,
        "resource_type": req.resource_type,
        "resource_id": req.resource_id,
        "status": req.status,
        "message": req.message,
        "created_at": req.created_at,
    }


@router.post("/requests/{request_id}/resolve")
async def resolve_edit_permission_request(
    request_id: str,
    payload: PermissionRequestResolve,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    # Serialize against moves and concurrent approvals. Match the resource -> request
    # lock order used when refreshing a pending application.
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        # SQLite ignores FOR UPDATE. Take the write lock before reading either row.
        await db.execute(
            update(EditPermissionRequest)
            .where(EditPermissionRequest.id == request_id, EditPermissionRequest.status == "pending")
            .values(updated_at=EditPermissionRequest.updated_at)
        )
    elif dialect == "postgresql":
        target = (
            await db.execute(
                select(EditPermissionRequest.resource_type, EditPermissionRequest.resource_id).where(
                    EditPermissionRequest.id == request_id
                )
            )
        ).first()
        if target:
            model = Canvas if target.resource_type == "canvas" else CanvasFolder
            await db.scalar(select(model.id).where(model.id == target.resource_id).with_for_update())
    req = await db.scalar(select(EditPermissionRequest).where(EditPermissionRequest.id == request_id).with_for_update())
    if req is None:
        raise HTTPException(status_code=404, detail="权限申请不存在")

    eff_type: ResourceType = req.resource_type  # type: ignore[assignment]
    eff_id: str = req.resource_id
    canvas: Canvas | None = None
    fld: CanvasFolder | None = None

    if req.resource_type == "canvas":
        canvas = await db.get(Canvas, req.resource_id)
        if canvas is None:
            if req.owner_user_id != current_user.id:
                raise HTTPException(status_code=404, detail="权限申请不存在")
            raise HTTPException(status_code=404, detail="关联画布已不存在")
        if not await has_canvas_access(db, canvas, current_user.id):
            raise HTTPException(status_code=404, detail="权限申请不存在")
        if not await can_manage_canvas(db, canvas, current_user.id):
            raise HTTPException(status_code=403, detail="仅资源所有者可审批该权限申请")
        if canvas.folder_id:
            fld = await db.get(CanvasFolder, canvas.folder_id)
    else:
        fld = await db.get(CanvasFolder, req.resource_id)
        if fld is None:
            if req.owner_user_id != current_user.id:
                raise HTTPException(status_code=404, detail="权限申请不存在")
            raise HTTPException(status_code=404, detail="关联项目文件夹已不存在")
        if not await has_folder_access(db, fld, current_user.id):
            raise HTTPException(status_code=404, detail="权限申请不存在")
        if not await can_manage_folder(db, fld, current_user.id):
            raise HTTPException(status_code=403, detail="仅资源所有者可审批该权限申请")

    if req.status != "pending":
        return {
            "id": req.id,
            "request_id": req.id,
            "status": req.status,
            "resolved_scope": req.resolved_scope,
            "grant_scope": req.resolved_scope,
        }

    if canvas is not None and payload.action == "approve" and payload.grant_scope == "folder":
        if fld is None or payload.expected_folder_id != fld.id:
            raise HTTPException(status_code=409, detail="画布所属项目已变化或未确认，请从画布协作者面板重新确认")
        if not await can_manage_folder(db, fld, current_user.id):
            raise HTTPException(status_code=403, detail="无权审批整个项目，请仅审批此画布")
        eff_type = "folder"
        eff_id = fld.id

    if eff_type == "folder":
        assert fld is not None
        target_label = f"项目「{fld.name}」"
        folder_id_val: str | None = fld.id
        folder_name_val: str | None = fld.name
        canvas_id_val: str | None = canvas.id if canvas else None
        canvas_title_val: str | None = canvas.title if canvas else None
        res_space_type = fld.space_type
        team_id = fld.team_id
        affected_canvases = list((await db.scalars(select(Canvas).where(Canvas.folder_id == fld.id))).all())
        if canvas is not None and all(c.id != canvas.id for c in affected_canvases):
            affected_canvases.append(canvas)
    else:
        assert canvas is not None
        target_label = f"画布「{canvas.title}」"
        canvas_id_val = canvas.id
        canvas_title_val = canvas.title
        folder_id_val = fld.id if fld else canvas.folder_id
        folder_name_val = fld.name if fld else None
        res_space_type = canvas.space_type
        team_id = canvas.team_id
        affected_canvases = [canvas]

    affected_cids = [c.id for c in affected_canvases]
    owner_name = user_display_name(current_user) or "作者"

    if payload.action == "approve":
        if (
            res_space_type != "team"
            or not team_id
            or not await is_team_member_or_owner(db, team_id, req.requester_user_id)
        ):
            req.status = "rejected"
            req.updated_at = datetime.now(UTC)
            await _mark_owner_request_notifications(
                db,
                current_user.id,
                {req.id},
                request_status="rejected",
            )
            await db.commit()
            await flush_pending_user_revocations(db)
            raise HTTPException(
                status_code=400,
                detail="申请人已不在当前团队或资源已移出团队空间",
            )

        existing_grant = await db.scalar(
            select(EditPermissionGrant).where(
                EditPermissionGrant.resource_type == eff_type,
                EditPermissionGrant.resource_id == eff_id,
                EditPermissionGrant.grantee_user_id == req.requester_user_id,
            )
        )
        if existing_grant is None:
            grant = EditPermissionGrant(
                resource_type=eff_type,
                resource_id=eff_id,
                grantee_user_id=req.requester_user_id,
                granted_by_user_id=current_user.id,
            )
            try:
                async with db.begin_nested():
                    db.add(grant)
                    await db.flush()
            except IntegrityError:
                existing_grant = await db.scalar(
                    select(EditPermissionGrant).where(
                        EditPermissionGrant.resource_type == eff_type,
                        EditPermissionGrant.resource_id == eff_id,
                        EditPermissionGrant.grantee_user_id == req.requester_user_id,
                    )
                )
                if existing_grant is None:
                    raise
                existing_grant.granted_by_user_id = current_user.id
                existing_grant.updated_at = datetime.now(UTC)
                grant = existing_grant
        else:
            existing_grant.granted_by_user_id = current_user.id
            existing_grant.updated_at = datetime.now(UTC)
            grant = existing_grant

        cov_clauses = [
            and_(
                EditPermissionRequest.resource_type == eff_type,
                EditPermissionRequest.resource_id == eff_id,
            )
        ]
        if eff_type == "folder" and affected_cids:
            cov_clauses.append(
                and_(
                    EditPermissionRequest.resource_type == "canvas",
                    EditPermissionRequest.resource_id.in_(affected_cids),
                )
            )
        covered_pending = list(
            (
                await db.scalars(
                    select(EditPermissionRequest).where(
                        EditPermissionRequest.requester_user_id == req.requester_user_id,
                        EditPermissionRequest.status == "pending",
                        or_(*cov_clauses),
                    )
                )
            ).all()
        )
        covered_req_ids = {req.id}
        now_utc = datetime.now(UTC)
        req.status = "approved"
        req.resolved_scope = eff_type
        req.updated_at = now_utc
        for cr in covered_pending:
            cr.status = "approved"
            cr.resolved_scope = eff_type
            cr.updated_at = now_utc
            covered_req_ids.add(cr.id)

        await _mark_owner_request_notifications(
            db,
            current_user.id,
            covered_req_ids,
            request_status="approved",
            resolved_scope=eff_type,
        )

        db.add(
            UserNotification(
                recipient_user_id=req.requester_user_id,
                actor_user_id=current_user.id,
                kind="edit_request_approved",
                title=f"{owner_name} 已同意你编辑{target_label}",
                body="",
                is_read=False,
                payload={
                    "request_id": req.id,
                    "grant_id": grant.id,
                    "resource_type": eff_type,
                    "resource_id": eff_id,
                    "resolved_scope": eff_type,
                    "canvas_id": canvas_id_val,
                    "canvas_title": canvas_title_val,
                    "folder_id": folder_id_val,
                    "folder_name": folder_name_val,
                    "team_id": team_id,
                    "actor_id": current_user.id,
                    "actor_name": owner_name,
                },
            )
        )
        await db.commit()
        await flush_pending_user_revocations(db)
        await publish_user_notification_event(
            req.requester_user_id,
            {
                "type": "notification.updated",
                "reason": "edit_request_approved",
                "request_id": req.id,
            },
        )

        for cid in affected_cids:
            await _safe_publish(
                cid,
                CanvasEvent(
                    type="canvas.permission.updated",
                    canvas_id=cid,
                    data={
                        "user_id": req.requester_user_id,
                        "can_edit": True,
                        "access_role": "editor",
                        "scope": eff_type,
                        "folder_id": folder_id_val,
                        "pending_request_id": None,
                    },
                ),
            )
            await _safe_publish(
                cid,
                CanvasEvent(
                    type="notification.created",
                    canvas_id=cid,
                    data={
                        "recipient_user_id": req.requester_user_id,
                        "kind": "edit_request_approved",
                        "request_id": req.id,
                    },
                ),
            )

        return {
            "id": req.id,
            "request_id": req.id,
            "status": "approved",
            "resolved_scope": eff_type,
            "grant_scope": eff_type,
            "grant_id": grant.id,
        }

    # action == "reject"
    req.status = "rejected"
    req.updated_at = datetime.now(UTC)
    await _mark_owner_request_notifications(
        db,
        current_user.id,
        {req.id},
        request_status="rejected",
    )
    db.add(
        UserNotification(
            recipient_user_id=req.requester_user_id,
            actor_user_id=current_user.id,
            kind="edit_request_rejected",
            title=f"{owner_name} 暂未通过你对{target_label}的编辑申请",
            body="",
            is_read=False,
            payload={
                "request_id": req.id,
                "resource_type": req.resource_type,
                "resource_id": req.resource_id,
                "canvas_id": canvas_id_val,
                "canvas_title": canvas_title_val,
                "folder_id": folder_id_val,
                "folder_name": folder_name_val,
                "team_id": team_id,
                "actor_id": current_user.id,
                "actor_name": owner_name,
            },
        )
    )
    await db.commit()
    await flush_pending_user_revocations(db)
    await publish_user_notification_event(
        req.requester_user_id,
        {
            "type": "notification.updated",
            "reason": "edit_request_rejected",
            "request_id": req.id,
        },
    )

    for c_obj in affected_canvases:
        perm_now = await resolve_canvas_permission_metadata(db, c_obj, req.requester_user_id)
        await _safe_publish(
            c_obj.id,
            CanvasEvent(
                type="canvas.permission.updated",
                canvas_id=c_obj.id,
                data={
                    "user_id": req.requester_user_id,
                    "can_edit": perm_now["can_edit"],
                    "access_role": perm_now["access_role"],
                    "pending_request_id": perm_now["pending_request_id"],
                },
            ),
        )
        await _safe_publish(
            c_obj.id,
            CanvasEvent(
                type="notification.created",
                canvas_id=c_obj.id,
                data={
                    "recipient_user_id": req.requester_user_id,
                    "kind": "edit_request_rejected",
                    "request_id": req.id,
                },
            ),
        )

    return {
        "id": req.id,
        "request_id": req.id,
        "status": "rejected",
        "resolved_scope": None,
        "grant_scope": None,
    }


@router.get("/collaborators")
async def list_resource_collaborators(
    resource_type: ResourceType = Query(...),
    resource_id: str = Query(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    folder_id_for_inheritance: str | None = None
    if resource_type == "canvas":
        canvas = await get_accessible_canvas(db, resource_id, current_user.id)
        owner_id = canvas.user_id
        folder_id_for_inheritance = canvas.folder_id
        is_manager = await can_manage_canvas(db, canvas, current_user.id)
    else:
        folder = await _get_accessible_folder(db, resource_id, current_user)
        owner_id = folder.user_id
        is_manager = await can_manage_folder(db, folder, current_user.id)

    owner_user = await db.get(User, owner_id) if owner_id else None
    owner_info = {
        "user_id": owner_user.id if owner_user else (owner_id or ""),
        "username": owner_user.username if owner_user else "",
        "nickname": owner_user.nickname if owner_user else "",
        "avatar_url": owner_user.avatar_url if owner_user else None,
    }

    grant_clauses = [
        and_(
            EditPermissionGrant.resource_type == resource_type,
            EditPermissionGrant.resource_id == resource_id,
        )
    ]
    if resource_type == "canvas" and folder_id_for_inheritance:
        grant_clauses.append(
            and_(
                EditPermissionGrant.resource_type == "folder",
                EditPermissionGrant.resource_id == folder_id_for_inheritance,
            )
        )

    grants = list(
        (
            await db.scalars(
                select(EditPermissionGrant).where(or_(*grant_clauses)).order_by(EditPermissionGrant.created_at.asc())
            )
        ).all()
    )

    can_grant_folder = False
    pending_rows: list[EditPermissionRequest] = []
    if is_manager:
        req_clauses = [
            and_(
                EditPermissionRequest.resource_type == resource_type,
                EditPermissionRequest.resource_id == resource_id,
            )
        ]
        if resource_type == "canvas" and folder_id_for_inheritance:
            parent_fld = await db.get(CanvasFolder, folder_id_for_inheritance)
            if parent_fld is not None and await can_manage_folder(db, parent_fld, current_user.id):
                can_grant_folder = True
                req_clauses.append(
                    and_(
                        EditPermissionRequest.resource_type == "folder",
                        EditPermissionRequest.resource_id == folder_id_for_inheritance,
                    )
                )
        pending_rows = list(
            (
                await db.scalars(
                    select(EditPermissionRequest)
                    .where(
                        EditPermissionRequest.status == "pending",
                        or_(*req_clauses),
                    )
                    .order_by(EditPermissionRequest.created_at.desc())
                )
            ).all()
        )

    lookup_uids = list({g.grantee_user_id for g in grants} | {r.requester_user_id for r in pending_rows})
    users_by_id: dict[str, User] = {}
    if lookup_uids:
        u_rows = (await db.scalars(select(User).where(User.id.in_(lookup_uids)))).all()
        users_by_id = {u.id: u for u in u_rows}

    editors: list[dict[str, Any]] = []
    for g in grants:
        if g.grantee_user_id == owner_id:
            continue
        u = users_by_id.get(g.grantee_user_id)
        if u is None:
            continue
        editors.append(
            {
                "grant_id": g.id,
                "user_id": u.id,
                "username": u.username,
                "nickname": u.nickname,
                "avatar_url": u.avatar_url,
                "scope": g.resource_type,
                "inherited_from_folder": bool(resource_type == "canvas" and g.resource_type == "folder"),
                "granted_at": g.created_at,
            }
        )

    pending_requests: list[dict[str, Any]] = []
    for r in pending_rows:
        u = users_by_id.get(r.requester_user_id)
        if u is None:
            continue
        pending_requests.append(
            {
                "request_id": r.id,
                "user_id": u.id,
                "username": u.username,
                "nickname": u.nickname,
                "avatar_url": u.avatar_url,
                "message": r.message,
                "resource_type": r.resource_type,
                "can_grant_folder": can_grant_folder,
                "folder_id": folder_id_for_inheritance,
                "created_at": r.created_at,
            }
        )

    return {
        "owner": owner_info,
        "editors": editors,
        "grants": editors,
        "pending_requests": pending_requests,
    }


@router.post("/grants")
async def grant_edit_permission_direct(
    payload: PermissionGrantCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.resource_type == "canvas":
        canvas = await get_accessible_canvas(db, payload.resource_id, current_user.id)
        if not await can_manage_canvas(db, canvas, current_user.id):
            raise HTTPException(status_code=403, detail="仅画布创建者可授予编辑权限")
        if canvas.space_type != "team":
            raise HTTPException(status_code=400, detail="仅团队空间内的项目或画布支持协作授权")
        fld = await db.get(CanvasFolder, canvas.folder_id) if canvas.folder_id else None
        team_id = canvas.team_id
        target_label = f"画布「{canvas.title}」"
        canvas_id_val: str | None = canvas.id
        canvas_title_val: str | None = canvas.title
        folder_id_val: str | None = fld.id if fld else canvas.folder_id
        folder_name_val: str | None = fld.name if fld else None
        affected_cids = [canvas.id]
    else:
        folder = await _get_accessible_folder(db, payload.resource_id, current_user)
        if not await can_manage_folder(db, folder, current_user.id):
            raise HTTPException(status_code=403, detail="仅项目创建者可授予编辑权限")
        if folder.space_type != "team":
            raise HTTPException(status_code=400, detail="仅团队空间内的项目或画布支持协作授权")
        team_id = folder.team_id
        target_label = f"项目「{folder.name}」"
        canvas_id_val = None
        canvas_title_val = None
        folder_id_val = folder.id
        folder_name_val = folder.name
        affected_cids = list((await db.scalars(select(Canvas.id).where(Canvas.folder_id == folder.id))).all())

    if payload.user_id == current_user.id:
        raise HTTPException(status_code=400, detail="不能向自己授予权限")

    target_user = await db.get(User, payload.user_id)
    if target_user is None:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    if not team_id or not await is_team_member_or_owner(db, team_id, target_user.id):
        raise HTTPException(status_code=400, detail="目标用户不在当前团队中，请先邀请其加入团队")

    existing_grant = await db.scalar(
        select(EditPermissionGrant).where(
            EditPermissionGrant.resource_type == payload.resource_type,
            EditPermissionGrant.resource_id == payload.resource_id,
            EditPermissionGrant.grantee_user_id == target_user.id,
        )
    )
    created_new = False
    if existing_grant is None:
        grant = EditPermissionGrant(
            resource_type=payload.resource_type,
            resource_id=payload.resource_id,
            grantee_user_id=target_user.id,
            granted_by_user_id=current_user.id,
        )
        try:
            async with db.begin_nested():
                db.add(grant)
                await db.flush()
            created_new = True
        except IntegrityError:
            existing_grant = await db.scalar(
                select(EditPermissionGrant).where(
                    EditPermissionGrant.resource_type == payload.resource_type,
                    EditPermissionGrant.resource_id == payload.resource_id,
                    EditPermissionGrant.grantee_user_id == target_user.id,
                )
            )
            if existing_grant is None:
                raise
            existing_grant.granted_by_user_id = current_user.id
            existing_grant.updated_at = datetime.now(UTC)
            grant = existing_grant
    else:
        existing_grant.granted_by_user_id = current_user.id
        existing_grant.updated_at = datetime.now(UTC)
        grant = existing_grant

    cov_clauses = [
        and_(
            EditPermissionRequest.resource_type == payload.resource_type,
            EditPermissionRequest.resource_id == payload.resource_id,
        )
    ]
    if payload.resource_type == "folder" and affected_cids:
        cov_clauses.append(
            and_(
                EditPermissionRequest.resource_type == "canvas",
                EditPermissionRequest.resource_id.in_(affected_cids),
            )
        )
    pending_reqs = list(
        (
            await db.scalars(
                select(EditPermissionRequest).where(
                    EditPermissionRequest.requester_user_id == target_user.id,
                    EditPermissionRequest.status == "pending",
                    or_(*cov_clauses),
                )
            )
        ).all()
    )
    resolved_ids: set[str] = set()
    now_utc = datetime.now(UTC)
    for pr in pending_reqs:
        pr.status = "approved"
        pr.resolved_scope = payload.resource_type
        pr.updated_at = now_utc
        resolved_ids.add(pr.id)

    if resolved_ids:
        await _mark_owner_request_notifications(
            db,
            current_user.id,
            resolved_ids,
            request_status="approved",
            resolved_scope=payload.resource_type,
        )

    owner_name = user_display_name(current_user) or "作者"
    if created_new or resolved_ids:
        db.add(
            UserNotification(
                recipient_user_id=target_user.id,
                actor_user_id=current_user.id,
                kind="edit_request_approved",
                title=f"{owner_name} 已同意你编辑{target_label}",
                body="",
                is_read=False,
                payload={
                    "grant_id": grant.id,
                    "resource_type": payload.resource_type,
                    "resource_id": payload.resource_id,
                    "resolved_scope": payload.resource_type,
                    "canvas_id": canvas_id_val,
                    "canvas_title": canvas_title_val,
                    "folder_id": folder_id_val,
                    "folder_name": folder_name_val,
                    "team_id": team_id,
                    "actor_id": current_user.id,
                    "actor_name": owner_name,
                },
            )
        )

    await db.commit()
    await flush_pending_user_revocations(db)
    await db.refresh(grant)

    if created_new or resolved_ids:
        await publish_user_notification_event(
            target_user.id,
            {
                "type": "notification.updated",
                "reason": "edit_request_approved",
                "grant_id": grant.id,
            },
        )

    for cid in affected_cids:
        await _safe_publish(
            cid,
            CanvasEvent(
                type="canvas.permission.updated",
                canvas_id=cid,
                data={
                    "user_id": target_user.id,
                    "can_edit": True,
                    "access_role": "editor",
                    "scope": payload.resource_type,
                    "folder_id": folder_id_val,
                    "pending_request_id": None,
                },
            ),
        )
        if created_new or resolved_ids:
            await _safe_publish(
                cid,
                CanvasEvent(
                    type="notification.created",
                    canvas_id=cid,
                    data={
                        "recipient_user_id": target_user.id,
                        "kind": "edit_request_approved",
                    },
                ),
            )

    return {
        "grant_id": grant.id,
        "user_id": target_user.id,
        "username": target_user.username,
        "nickname": target_user.nickname,
        "avatar_url": target_user.avatar_url,
        "scope": payload.resource_type,
        "inherited_from_folder": False,
        "granted_at": grant.created_at,
    }


@router.delete("/grants/{grant_id}")
async def revoke_edit_permission_grant(
    grant_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    grant = await db.get(EditPermissionGrant, grant_id)
    if grant is None:
        raise HTTPException(status_code=404, detail="权限记录不存在")

    grantee_id = grant.grantee_user_id
    res_type = grant.resource_type
    res_id = grant.resource_id

    if res_type == "canvas":
        canvas = await db.get(Canvas, res_id)
        if canvas is None:
            if grant.granted_by_user_id != current_user.id:
                raise HTTPException(status_code=404, detail="权限记录不存在")
            await db.delete(grant)
            await db.commit()
            return {"ok": True}
        if not await has_canvas_access(db, canvas, current_user.id):
            raise HTTPException(status_code=404, detail="权限记录不存在")
        if not await can_manage_canvas(db, canvas, current_user.id):
            raise HTTPException(status_code=403, detail="仅画布创建者可移除编辑权限")
        fld = await db.get(CanvasFolder, canvas.folder_id) if canvas.folder_id else None
        target_label = f"画布「{canvas.title}」"
        canvas_id_val: str | None = canvas.id
        canvas_title_val: str | None = canvas.title
        folder_id_val: str | None = fld.id if fld else canvas.folder_id
        folder_name_val: str | None = fld.name if fld else None
        team_id = canvas.team_id
        affected_canvases = [canvas]
    else:
        folder = await db.get(CanvasFolder, res_id)
        if folder is None:
            if grant.granted_by_user_id != current_user.id:
                raise HTTPException(status_code=404, detail="权限记录不存在")
            await db.delete(grant)
            await db.commit()
            return {"ok": True}
        if not await has_folder_access(db, folder, current_user.id):
            raise HTTPException(status_code=404, detail="权限记录不存在")
        if not await can_manage_folder(db, folder, current_user.id):
            raise HTTPException(status_code=403, detail="仅项目创建者可移除编辑权限")
        target_label = f"项目「{folder.name}」"
        canvas_id_val = None
        canvas_title_val = None
        folder_id_val = folder.id
        folder_name_val = folder.name
        team_id = folder.team_id
        affected_canvases = list((await db.scalars(select(Canvas).where(Canvas.folder_id == folder.id))).all())

    owner_name = user_display_name(current_user) or "作者"
    await db.delete(grant)
    await db.flush()

    resolved_per_canvas: list[tuple[Canvas, bool, str]] = []
    revoked_cids: list[str] = []
    for c_obj in affected_canvases:
        still_can_edit, new_role = await resolve_canvas_access(db, c_obj, grantee_id)
        resolved_per_canvas.append((c_obj, still_can_edit, new_role))
        if not still_can_edit:
            revoked_cids.append(c_obj.id)

    cancel_events = await cancel_user_runs_on_canvases(
        db,
        user_id=grantee_id,
        canvas_ids=revoked_cids,
    )
    queue_user_revocation(db, grantee_id, "permission_revoked")

    db.add(
        UserNotification(
            recipient_user_id=grantee_id,
            actor_user_id=current_user.id,
            kind="edit_permission_revoked",
            title=f"{owner_name} 已将你在{target_label}的权限调整为只读",
            body="",
            is_read=False,
            payload={
                "resource_type": res_type,
                "resource_id": res_id,
                "canvas_id": canvas_id_val,
                "canvas_title": canvas_title_val,
                "folder_id": folder_id_val,
                "folder_name": folder_name_val,
                "team_id": team_id,
                "actor_id": current_user.id,
                "actor_name": owner_name,
            },
        )
    )
    await db.commit()
    await flush_pending_user_revocations(db)
    await publish_user_notification_event(
        grantee_id,
        {
            "type": "notification.updated",
            "reason": "edit_permission_revoked",
            "resource_id": res_id,
        },
    )

    for ev in cancel_events:
        await _safe_publish(ev.canvas_id, ev)

    for c_obj, still_can_edit, new_role in resolved_per_canvas:
        await _safe_publish(
            c_obj.id,
            CanvasEvent(
                type="canvas.permission.updated",
                canvas_id=c_obj.id,
                data={
                    "user_id": grantee_id,
                    "can_edit": still_can_edit,
                    "access_role": new_role,
                    "scope": res_type,
                    "folder_id": folder_id_val,
                    "pending_request_id": None,
                },
            ),
        )
        await _safe_publish(
            c_obj.id,
            CanvasEvent(
                type="notification.created",
                canvas_id=c_obj.id,
                data={
                    "recipient_user_id": grantee_id,
                    "kind": "edit_permission_revoked",
                },
            ),
        )

    return {"ok": True}
