"""Shared FastAPI access-control and collaboration permission helpers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.events import CanvasEvent
from app.models.canvas import Canvas, CanvasNode
from app.models.collaboration import (
    EditPermissionGrant,
    EditPermissionRequest,
    UserNotification,
)
from app.models.folder import CanvasFolder
from app.models.task import AgentRun, TaskItem
from app.models.team import Team, TeamMember
from app.models.user import User
from app.schemas.canvas import AccessRole, CanvasRead, FolderRead

READONLY_CANVAS_DETAIL = "当前画布为只读模式，请先向作者申请编辑权限"
READONLY_FOLDER_DETAIL = "当前项目为只读模式，请先向作者申请编辑权限"


def user_display_name(user: User | None) -> str:
    if user is None:
        return ""
    return (user.nickname or user.username or "").strip()


def can_access_canvas(canvas: Canvas | None, user_id: str) -> bool:
    """Synchronous strict owner check (fail-closed); prefer `await has_canvas_access(db, ...)`."""
    return bool(canvas is not None and user_id and canvas.user_id == user_id)


async def is_team_member_or_owner(
    db: AsyncSession,
    team_id: str | None,
    user_id: str,
) -> bool:
    """Return True if `user_id` owns `team_id` or is listed in `team_members`."""
    if not team_id or not user_id:
        return False
    team = await db.get(Team, team_id)
    if team is None:
        return False
    if team.owner_id == user_id:
        return True
    member_id = await db.scalar(
        select(TeamMember.id)
        .where(TeamMember.team_id == team_id, TeamMember.user_id == user_id)
        .limit(1)
    )
    return member_id is not None


async def has_canvas_access(
    db: AsyncSession,
    canvas: Canvas | None,
    user_id: str,
) -> bool:
    """Return True when `user_id` has current access to `canvas` (team membership enforced first)."""
    if canvas is None or not user_id:
        return False
    if canvas.space_type == "team":
        if canvas.team_id:
            return await is_team_member_or_owner(db, canvas.team_id, user_id)
        return canvas.user_id == user_id
    return canvas.user_id == user_id


async def has_folder_access(
    db: AsyncSession,
    folder: CanvasFolder | None,
    user_id: str,
) -> bool:
    """Return True when `user_id` has current access to `folder` (team membership enforced first)."""
    if folder is None or not user_id:
        return False
    if folder.space_type == "team":
        if folder.team_id:
            return await is_team_member_or_owner(db, folder.team_id, user_id)
        return folder.user_id == user_id
    return folder.user_id == user_id


async def can_manage_canvas(
    db: AsyncSession,
    canvas: Canvas | None,
    user_id: str,
) -> bool:
    """Return True if `user_id` can access `canvas` AND is its creator, folder owner, or team owner."""
    if canvas is None or not await has_canvas_access(db, canvas, user_id):
        return False
    if canvas.user_id == user_id:
        return True
    if canvas.folder_id:
        folder = await db.get(CanvasFolder, canvas.folder_id)
        if folder is not None and folder.user_id == user_id:
            return True
    if canvas.team_id:
        team = await db.get(Team, canvas.team_id)
        if team is not None and team.owner_id == user_id:
            return True
    return False


async def can_manage_folder(
    db: AsyncSession,
    folder: CanvasFolder | None,
    user_id: str,
) -> bool:
    """Return True if `user_id` can access `folder` AND is its creator or team owner."""
    if folder is None or not await has_folder_access(db, folder, user_id):
        return False
    if folder.user_id == user_id:
        return True
    if folder.team_id:
        team = await db.get(Team, folder.team_id)
        if team is not None and team.owner_id == user_id:
            return True
    return False


async def resolve_canvas_access(
    db: AsyncSession,
    canvas: Canvas,
    user_id: str,
) -> tuple[bool, AccessRole]:
    """Resolve `(can_edit, access_role)` for `user_id` on `canvas` (folder grants inherit!)."""
    if not await has_canvas_access(db, canvas, user_id):
        return False, "viewer"
    if await can_manage_canvas(db, canvas, user_id):
        return True, "owner"
    if canvas.space_type != "team":
        return False, "viewer"

    direct_grant = await db.scalar(
        select(EditPermissionGrant.id)
        .where(
            EditPermissionGrant.resource_type == "canvas",
            EditPermissionGrant.resource_id == canvas.id,
            EditPermissionGrant.grantee_user_id == user_id,
        )
        .limit(1)
    )
    if direct_grant is not None:
        return True, "editor"

    if canvas.folder_id:
        folder_grant = await db.scalar(
            select(EditPermissionGrant.id)
            .where(
                EditPermissionGrant.resource_type == "folder",
                EditPermissionGrant.resource_id == canvas.folder_id,
                EditPermissionGrant.grantee_user_id == user_id,
            )
            .limit(1)
        )
        if folder_grant is not None:
            return True, "editor"

    return False, "viewer"


async def resolve_folder_access(
    db: AsyncSession,
    folder: CanvasFolder,
    user_id: str,
) -> tuple[bool, AccessRole]:
    """Resolve `(can_edit, access_role)` for `user_id` on `folder`."""
    if not await has_folder_access(db, folder, user_id):
        return False, "viewer"
    if await can_manage_folder(db, folder, user_id):
        return True, "owner"
    if folder.space_type == "team":
        folder_grant = await db.scalar(
            select(EditPermissionGrant.id)
            .where(
                EditPermissionGrant.resource_type == "folder",
                EditPermissionGrant.resource_id == folder.id,
                EditPermissionGrant.grantee_user_id == user_id,
            )
            .limit(1)
        )
        if folder_grant is not None:
            return True, "editor"
    return False, "viewer"


async def require_canvas_edit(
    db: AsyncSession,
    canvas: Canvas,
    user_id: str,
) -> Literal["owner", "editor"]:
    """Raise 403 if `user_id` only has read-only viewer access to `canvas`."""
    can_edit, role = await resolve_canvas_access(db, canvas, user_id)
    if not can_edit or role == "viewer":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=READONLY_CANVAS_DETAIL)
    return role


async def require_folder_edit(
    db: AsyncSession,
    folder: CanvasFolder,
    user_id: str,
) -> Literal["owner", "editor"]:
    """Raise 403 if `user_id` only has read-only viewer access to `folder`."""
    can_edit, role = await resolve_folder_access(db, folder, user_id)
    if not can_edit or role == "viewer":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=READONLY_FOLDER_DETAIL)
    return role


async def get_accessible_canvas(
    db: AsyncSession,
    canvas_id: str,
    user_id: str,
    *,
    load_graph: bool = False,
    for_update: bool = False,
    not_found_detail: str = "画布不存在",
) -> Canvas:
    """Fetch a Canvas accessible to `user_id` (owner or team member) or raise 404."""
    if load_graph or for_update:
        stmt = select(Canvas).where(Canvas.id == canvas_id)
        if load_graph:
            stmt = stmt.options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
        if for_update and db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
            stmt = stmt.with_for_update()
        canvas = await db.scalar(stmt)
    else:
        canvas = await db.get(Canvas, canvas_id)

    if not await has_canvas_access(db, canvas, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    assert canvas is not None
    return canvas


async def get_editable_canvas(
    db: AsyncSession,
    canvas_id: str,
    user_id: str,
    *,
    load_graph: bool = False,
    for_update: bool = False,
    not_found_detail: str = "画布不存在",
) -> Canvas:
    """Fetch an accessible Canvas and verify `user_id` has edit permission (else 403)."""
    canvas = await get_accessible_canvas(
        db,
        canvas_id,
        user_id,
        load_graph=load_graph,
        for_update=for_update,
        not_found_detail=not_found_detail,
    )
    await require_canvas_edit(db, canvas, user_id)
    return canvas


async def get_owned_canvas(
    db: AsyncSession,
    canvas_id: str,
    user_id: str,
    *,
    not_found_detail: str = "画布不存在",
) -> Canvas:
    """Fetch a Canvas strictly owned by `user_id` and currently accessible, or raise 404."""
    canvas = await db.get(Canvas, canvas_id)
    if canvas is None or canvas.user_id != user_id or not await has_canvas_access(db, canvas, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    return canvas


def require_canvas_owner(
    canvas: Canvas,
    user_id: str,
    *,
    forbidden_detail: str = "仅画布创建者可更改画布归属空间或文件夹",
) -> None:
    """Raise 403 if `user_id` is not the creator/owner of `canvas`."""
    if canvas.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=forbidden_detail)


async def get_accessible_node(
    db: AsyncSession,
    node_id: str,
    user_id: str,
    *,
    canvas_id: str | None = None,
    not_found_detail: str = "Node not found",
) -> CanvasNode:
    """Fetch a CanvasNode whose parent Canvas is accessible to `user_id`, or raise 404."""
    node = await db.get(CanvasNode, node_id)
    if node is None or (canvas_id is not None and node.canvas_id != canvas_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    canvas = await db.get(Canvas, node.canvas_id)
    if not await has_canvas_access(db, canvas, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    return node


async def get_editable_node(
    db: AsyncSession,
    node_id: str,
    user_id: str,
    *,
    canvas_id: str | None = None,
    not_found_detail: str = "Node not found",
) -> CanvasNode:
    """Fetch an accessible CanvasNode and verify `user_id` can edit its parent Canvas (else 403)."""
    node = await get_accessible_node(
        db,
        node_id,
        user_id,
        canvas_id=canvas_id,
        not_found_detail=not_found_detail,
    )
    canvas = await db.get(Canvas, node.canvas_id)
    assert canvas is not None
    await require_canvas_edit(db, canvas, user_id)
    return node


async def resolve_canvas_permission_metadata(
    db: AsyncSession,
    canvas: Canvas,
    current_user_id: str | None,
) -> dict[str, Any]:
    """Compute `{owner_id, owner_name, can_edit, access_role, pending_request_id}` for one canvas."""
    owner_name = ""
    if canvas.user_id:
        owner = await db.get(User, canvas.user_id)
        owner_name = user_display_name(owner)

    if current_user_id is None and canvas.user_id is None:
        return {
            "owner_id": None,
            "owner_name": owner_name,
            "can_edit": True,
            "access_role": "owner",
            "pending_request_id": None,
        }

    eff_uid = current_user_id if current_user_id is not None else canvas.user_id
    if not eff_uid or not await has_canvas_access(db, canvas, eff_uid):
        return {
            "owner_id": canvas.user_id,
            "owner_name": owner_name,
            "can_edit": False,
            "access_role": "viewer",
            "pending_request_id": None,
        }

    can_edit, access_role = await resolve_canvas_access(db, canvas, eff_uid)
    pending_request_id: str | None = None
    if not can_edit and canvas.space_type == "team":
        clauses = [
            and_(
                EditPermissionRequest.resource_type == "canvas",
                EditPermissionRequest.resource_id == canvas.id,
            )
        ]
        if canvas.folder_id:
            clauses.append(
                and_(
                    EditPermissionRequest.resource_type == "folder",
                    EditPermissionRequest.resource_id == canvas.folder_id,
                )
            )
        pending_rows = list(
            (
                await db.scalars(
                    select(EditPermissionRequest)
                    .where(
                        EditPermissionRequest.requester_user_id == eff_uid,
                        EditPermissionRequest.status == "pending",
                        or_(*clauses),
                    )
                    .order_by(EditPermissionRequest.created_at.desc())
                )
            ).all()
        )
        canvas_pending = next((r.id for r in pending_rows if r.resource_type == "canvas"), None)
        folder_pending = next((r.id for r in pending_rows if r.resource_type == "folder"), None)
        pending_request_id = canvas_pending or folder_pending

    return {
        "owner_id": canvas.user_id,
        "owner_name": owner_name,
        "can_edit": can_edit,
        "access_role": access_role,
        "pending_request_id": pending_request_id,
    }


async def populate_canvases_access_metadata(
    db: AsyncSession,
    canvases: Sequence[Canvas],
    reads: Sequence[CanvasRead],
    current_user_id: str,
) -> None:
    """Batch-populate `owner_id`, `owner_name`, `can_edit`, `access_role`, `pending_request_id` (no N+1)."""
    if not canvases:
        return

    owner_ids = list({c.user_id for c in canvases if c.user_id})
    owner_map: dict[str, User] = {}
    if owner_ids:
        owners = (await db.scalars(select(User).where(User.id.in_(owner_ids)))).all()
        owner_map = {u.id: u for u in owners}

    team_ids = list({c.team_id for c in canvases if c.space_type == "team" and c.team_id})
    team_map: dict[str, Team] = {}
    member_tids: set[str] = set()
    if team_ids:
        t_rows = (await db.scalars(select(Team).where(Team.id.in_(team_ids)))).all()
        team_map = {t.id: t for t in t_rows}
        m_rows = (
            await db.scalars(
                select(TeamMember.team_id).where(
                    TeamMember.team_id.in_(team_ids),
                    TeamMember.user_id == current_user_id,
                )
            )
        ).all()
        member_tids = set(m_rows)

    all_folder_ids = list({c.folder_id for c in canvases if c.folder_id})
    folder_map: dict[str, CanvasFolder] = {}
    if all_folder_ids:
        f_rows = (
            await db.scalars(select(CanvasFolder).where(CanvasFolder.id.in_(all_folder_ids)))
        ).all()
        folder_map = {f.id: f for f in f_rows}

    def _batch_has_canvas_access(c: Canvas) -> bool:
        if not current_user_id:
            return False
        if c.space_type == "team":
            if c.team_id:
                tm = team_map.get(c.team_id)
                return bool(
                    tm is not None and (tm.owner_id == current_user_id or c.team_id in member_tids)
                )
            return c.user_id == current_user_id
        return c.user_id == current_user_id

    def _batch_can_manage_canvas(c: Canvas) -> bool:
        if c.user_id == current_user_id:
            return True
        if c.folder_id:
            fld = folder_map.get(c.folder_id)
            if fld is not None and fld.user_id == current_user_id:
                return True
        if c.team_id:
            tm = team_map.get(c.team_id)
            if tm is not None and tm.owner_id == current_user_id:
                return True
        return False

    non_managed_team = [
        c
        for c in canvases
        if c.space_type == "team"
        and _batch_has_canvas_access(c)
        and not _batch_can_manage_canvas(c)
    ]
    granted_cids: set[str] = set()
    granted_fids: set[str] = set()
    pending_by_canvas: dict[str, str] = {}
    pending_by_folder: dict[str, str] = {}

    if non_managed_team:
        target_cids = [c.id for c in non_managed_team]
        target_fids = list({c.folder_id for c in non_managed_team if c.folder_id})

        grant_clauses = [
            and_(
                EditPermissionGrant.resource_type == "canvas",
                EditPermissionGrant.resource_id.in_(target_cids),
            )
        ]
        req_clauses = [
            and_(
                EditPermissionRequest.resource_type == "canvas",
                EditPermissionRequest.resource_id.in_(target_cids),
            )
        ]
        if target_fids:
            grant_clauses.append(
                and_(
                    EditPermissionGrant.resource_type == "folder",
                    EditPermissionGrant.resource_id.in_(target_fids),
                )
            )
            req_clauses.append(
                and_(
                    EditPermissionRequest.resource_type == "folder",
                    EditPermissionRequest.resource_id.in_(target_fids),
                )
            )

        grants = (
            await db.scalars(
                select(EditPermissionGrant).where(
                    EditPermissionGrant.grantee_user_id == current_user_id,
                    or_(*grant_clauses),
                )
            )
        ).all()
        for g in grants:
            if g.resource_type == "canvas":
                granted_cids.add(g.resource_id)
            elif g.resource_type == "folder":
                granted_fids.add(g.resource_id)

        pending_reqs = (
            await db.scalars(
                select(EditPermissionRequest)
                .where(
                    EditPermissionRequest.requester_user_id == current_user_id,
                    EditPermissionRequest.status == "pending",
                    or_(*req_clauses),
                )
                .order_by(EditPermissionRequest.created_at.desc())
            )
        ).all()
        for r in pending_reqs:
            if r.resource_type == "canvas" and r.resource_id not in pending_by_canvas:
                pending_by_canvas[r.resource_id] = r.id
            elif r.resource_type == "folder" and r.resource_id not in pending_by_folder:
                pending_by_folder[r.resource_id] = r.id

    for c, item in zip(canvases, reads, strict=False):
        item.owner_id = c.user_id
        item.owner_name = user_display_name(owner_map.get(c.user_id)) if c.user_id else ""
        if not _batch_has_canvas_access(c):
            item.can_edit = False
            item.access_role = "viewer"
            item.pending_request_id = None
        elif _batch_can_manage_canvas(c):
            item.can_edit = True
            item.access_role = "owner"
            item.pending_request_id = None
        elif c.space_type != "team":
            item.can_edit = False
            item.access_role = "viewer"
            item.pending_request_id = None
        else:
            has_grant = c.id in granted_cids or bool(c.folder_id and c.folder_id in granted_fids)
            if has_grant:
                item.can_edit = True
                item.access_role = "editor"
                item.pending_request_id = None
            else:
                item.can_edit = False
                item.access_role = "viewer"
                item.pending_request_id = pending_by_canvas.get(c.id) or (
                    pending_by_folder.get(c.folder_id) if c.folder_id else None
                )


async def populate_folders_access_metadata(
    db: AsyncSession,
    folders: Sequence[CanvasFolder],
    reads: Sequence[FolderRead],
    current_user_id: str,
) -> None:
    """Batch-populate `owner_id`, `owner_name`, `can_edit`, `access_role`, `pending_request_id` on folders."""
    if not folders:
        return

    owner_ids = list({f.user_id for f in folders if f.user_id})
    owner_map: dict[str, User] = {}
    if owner_ids:
        owners = (await db.scalars(select(User).where(User.id.in_(owner_ids)))).all()
        owner_map = {u.id: u for u in owners}

    team_ids = list({f.team_id for f in folders if f.space_type == "team" and f.team_id})
    team_map: dict[str, Team] = {}
    member_tids: set[str] = set()
    if team_ids:
        t_rows = (await db.scalars(select(Team).where(Team.id.in_(team_ids)))).all()
        team_map = {t.id: t for t in t_rows}
        m_rows = (
            await db.scalars(
                select(TeamMember.team_id).where(
                    TeamMember.team_id.in_(team_ids),
                    TeamMember.user_id == current_user_id,
                )
            )
        ).all()
        member_tids = set(m_rows)

    def _batch_has_folder_access(f: CanvasFolder) -> bool:
        if not current_user_id:
            return False
        if f.space_type == "team":
            if f.team_id:
                tm = team_map.get(f.team_id)
                return bool(
                    tm is not None and (tm.owner_id == current_user_id or f.team_id in member_tids)
                )
            return f.user_id == current_user_id
        return f.user_id == current_user_id

    def _batch_can_manage_folder(f: CanvasFolder) -> bool:
        if f.user_id == current_user_id:
            return True
        if f.team_id:
            tm = team_map.get(f.team_id)
            if tm is not None and tm.owner_id == current_user_id:
                return True
        return False

    non_managed_team_fids = [
        f.id
        for f in folders
        if f.space_type == "team"
        and _batch_has_folder_access(f)
        and not _batch_can_manage_folder(f)
    ]
    granted_fids: set[str] = set()
    pending_by_folder: dict[str, str] = {}

    if non_managed_team_fids:
        grants = (
            await db.scalars(
                select(EditPermissionGrant).where(
                    EditPermissionGrant.grantee_user_id == current_user_id,
                    EditPermissionGrant.resource_type == "folder",
                    EditPermissionGrant.resource_id.in_(non_managed_team_fids),
                )
            )
        ).all()
        granted_fids = {g.resource_id for g in grants}

        pending_reqs = (
            await db.scalars(
                select(EditPermissionRequest)
                .where(
                    EditPermissionRequest.requester_user_id == current_user_id,
                    EditPermissionRequest.status == "pending",
                    EditPermissionRequest.resource_type == "folder",
                    EditPermissionRequest.resource_id.in_(non_managed_team_fids),
                )
                .order_by(EditPermissionRequest.created_at.desc())
            )
        ).all()
        for r in pending_reqs:
            if r.resource_id not in pending_by_folder:
                pending_by_folder[r.resource_id] = r.id

    for f, item in zip(folders, reads, strict=False):
        item.owner_id = f.user_id
        item.owner_name = user_display_name(owner_map.get(f.user_id)) if f.user_id else ""
        if not _batch_has_folder_access(f):
            item.can_edit = False
            item.access_role = "viewer"
            item.pending_request_id = None
        elif _batch_can_manage_folder(f):
            item.can_edit = True
            item.access_role = "owner"
            item.pending_request_id = None
        elif f.space_type == "team" and f.id in granted_fids:
            item.can_edit = True
            item.access_role = "editor"
            item.pending_request_id = None
        else:
            item.can_edit = False
            item.access_role = "viewer"
            item.pending_request_id = (
                pending_by_folder.get(f.id) if f.space_type == "team" else None
            )


async def mark_request_notifications_resolved(
    db: AsyncSession,
    request_ids: set[str],
    *,
    request_status: str,
    resolved_scope: str | None = None,
) -> None:
    """Mark matching `edit_request` notifications read & resolved across all manager recipients."""
    req_id_list = [str(rid) for rid in request_ids if rid]
    if not req_id_list:
        return
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    req_id_expr = (
        UserNotification.payload.op("->>")("request_id")
        if is_pg
        else func.json_extract(UserNotification.payload, "$.request_id")
    )
    notifs: list[UserNotification] = []
    for idx in range(0, len(req_id_list), 500):
        chunk = req_id_list[idx : idx + 500]
        batch = (
            await db.scalars(
                select(UserNotification).where(
                    UserNotification.kind == "edit_request",
                    req_id_expr.in_(chunk),
                )
            )
        ).all()
        notifs.extend(batch)
    now_utc = datetime.now(UTC)
    affected_recipients: set[str] = set()
    for n in notifs:
        pl = dict(n.payload or {})
        if str(pl.get("request_id") or "") in request_ids:
            pl["request_status"] = request_status
            if resolved_scope is not None:
                pl["resolved_scope"] = resolved_scope
            n.payload = pl
            n.is_read = True
            n.updated_at = now_utc
            flag_modified(n, "payload")
            if n.recipient_user_id:
                affected_recipients.add(n.recipient_user_id)

    if affected_recipients:
        from app.core.redis import publish_user_notification_event

        for uid in affected_recipients:
            await publish_user_notification_event(
                uid,
                {"type": "notification.updated", "reason": f"request_{request_status}"},
            )


async def cleanup_resource_permissions(
    db: AsyncSession,
    *,
    canvas_ids: Sequence[str] = (),
    folder_ids: Sequence[str] = (),
) -> None:
    """Delete grants/requests and resolve pending manager notifications for deleted or relocated resources."""
    cids = [c for c in set(canvas_ids) if c]
    fids = [f for f in set(folder_ids) if f]
    if not cids and not fids:
        return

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

    await db.execute(delete(EditPermissionGrant).where(or_(*grant_clauses)))

    pending_req_ids = set(
        (
            await db.scalars(
                select(EditPermissionRequest.id).where(
                    EditPermissionRequest.status == "pending",
                    or_(*req_clauses),
                )
            )
        ).all()
    )
    if pending_req_ids:
        await mark_request_notifications_resolved(
            db,
            pending_req_ids,
            request_status="rejected",
        )

    await db.execute(delete(EditPermissionRequest).where(or_(*req_clauses)))


def _reset_cancelled_node_status(nd: CanvasNode) -> str:
    out = dict(nd.output or {})
    versions = out.get("versions")
    has_output = bool(
        out.get("url")
        or str(out.get("text") or "").strip()
        or (
            isinstance(versions, list)
            and any(
                isinstance(v, dict)
                and (v.get("url") or str(v.get("text") or "").strip())
                for v in versions
            )
        )
    )
    return "done" if has_output else "idle"


async def cancel_agent_run_in_tx(
    db: AsyncSession,
    run: AgentRun,
    *,
    reason: str = "cancelled",
    actor_user_id: str | None = None,
    task_error_message: str | None = None,
) -> list[CanvasEvent]:
    """Completely cancel an active AgentRun inside the caller's DB transaction.

    Cancels pending/ready/running TaskItems, resets queued/planning/needs_review/generating
    CanvasNodes, clears queued steers & pending approvals, increments `lease_epoch`,
    recomputes SSOT task costs, and returns SSE events for post-commit publication.
    """
    if run.status in ("completed", "failed", "cancelled"):
        return []

    from app.agents.deps import RunCostTracker
    from app.core.redis import set_run_cancelled
    from app.orchestration.approvals import _refresh_changeset_node_timestamps
    from app.orchestration.lease import _recompute_task_costs_ssot

    try:
        await set_run_cancelled(run.id)
    except Exception:
        pass

    active_tasks = list(
        (
            await db.scalars(
                select(TaskItem).where(
                    TaskItem.run_id == run.id,
                    TaskItem.status.in_(("pending", "ready", "running")),
                )
            )
        ).all()
    )
    reset_nodes: list[CanvasNode] = []
    seen_node_ids: set[str] = set()
    for pt in active_tasks:
        pt.status = "cancelled"
        if task_error_message:
            pt.error_message = pt.error_message or task_error_message
        if pt.target_node_id and pt.target_node_id not in seen_node_ids:
            nd = await db.get(CanvasNode, pt.target_node_id)
            if nd is not None and nd.status in (
                "queued",
                "planning",
                "needs_review",
                "generating",
            ):
                nd.status = _reset_cancelled_node_status(nd)
                reset_nodes.append(nd)
                seen_node_ids.add(nd.id)
    await db.flush()

    st = dict(run.state or {})
    _refresh_changeset_node_timestamps(st, reset_nodes)
    st["lease_epoch"] = int(st.get("lease_epoch") or 0) + 1
    st["queued_steers"] = []
    st["waiting_approval_task_ids"] = []
    cost_obj = RunCostTracker.from_dict(st.get("cost"))
    gen_cny, res_cny = await _recompute_task_costs_ssot(db, run.id)
    cost_obj.generation_cny = gen_cny
    cost_obj.reserved_cny = res_cny
    st["cost"] = cost_obj.to_dict()
    run.state = st
    run.status = "cancelled"
    flag_modified(run, "state")

    events: list[CanvasEvent] = []
    for pt in active_tasks:
        events.append(
            CanvasEvent(
                type="task.item.updated",
                canvas_id=run.canvas_id,
                run_id=run.id,
                node_id=pt.target_node_id,
                data={"task_id": pt.id, "status": "cancelled", "progress": 0},
            )
        )
    for nd in reset_nodes:
        events.append(
            CanvasEvent(
                type="node.status",
                canvas_id=run.canvas_id,
                run_id=run.id,
                node_id=nd.id,
                data={"status": nd.status, "progress": 0, "message": "已停止"},
            )
        )
    events.append(
        CanvasEvent(
            type="run.cost",
            canvas_id=run.canvas_id,
            run_id=run.id,
            thread_id=run.thread_id,
            data={"run_id": run.id, **cost_obj.to_dict()},
        )
    )
    req_uid = actor_user_id or (st.get("run_config") or {}).get("requester_user_id")
    stopped_data: dict[str, Any] = {
        "status": "cancelled",
        "run_id": run.id,
    }
    if req_uid:
        stopped_data["requester_user_id"] = req_uid
    if reason and reason != "cancelled":
        stopped_data["reason"] = reason
    events.append(
        CanvasEvent(
            type="run.stopped",
            canvas_id=run.canvas_id,
            run_id=run.id,
            thread_id=run.thread_id,
            data=stopped_data,
        )
    )
    return events


async def cancel_user_runs_on_canvases(
    db: AsyncSession,
    *,
    user_id: str,
    canvas_ids: Sequence[str],
) -> list[CanvasEvent]:
    """Auto-cancel active/`waiting_approval` AgentRuns initiated by `user_id` on `canvas_ids`."""
    cids = [c for c in set(canvas_ids) if c]
    if not user_id or not cids:
        return []

    active_runs = list(
        (
            await db.scalars(
                select(AgentRun).where(
                    AgentRun.canvas_id.in_(cids),
                    AgentRun.status.in_(
                        ("planning", "running", "waiting_generation", "waiting_approval")
                    ),
                )
            )
        ).all()
    )
    events: list[CanvasEvent] = []
    for run in active_runs:
        req_uid = ((run.state or {}).get("run_config") or {}).get("requester_user_id")
        if req_uid != user_id:
            continue
        events.extend(
            await cancel_agent_run_in_tx(
                db,
                run,
                reason="access_revoked",
                actor_user_id=user_id,
            )
        )
    return events
