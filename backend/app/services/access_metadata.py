"""Batched permission metadata for canvas and folder reads."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import Canvas
from app.models.collaboration import (
    EditPermissionGrant,
    EditPermissionRequest,
)
from app.models.folder import CanvasFolder
from app.models.team import Team, TeamMember
from app.models.user import User
from app.schemas.canvas import CanvasRead, FolderRead
from app.services.canvas_access import (
    _get_perm_cache,
    _preserve_pending_edits,
    can_manage_canvas,
    can_manage_folder,
    has_canvas_access,
    has_folder_access,
    resolve_canvas_access,
    resolve_folder_access,
    user_display_name,
)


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


async def _preload_owners_and_teams(
    db: AsyncSession,
    resources: Sequence[Canvas | CanvasFolder],
    user_id: str,
) -> dict[str, User]:
    owners = {r.user_id for r in resources if r.user_id}
    names = {}
    if owners:
        names = {u.id: u for u in await db.scalars(select(User).where(User.id.in_(owners)))}
    cache = _get_perm_cache(db)
    missing = {
        r.team_id
        for r in resources
        if r.team_id and r.space_type == "team" and ("team_member", r.team_id, user_id) not in cache
    }
    if missing and user_id:
        # Include missing teams in the negative cache. Orphaned memberships
        # must not give access to a deleted team.
        with _preserve_pending_edits(db):
            rows = await db.execute(
                select(Team, TeamMember.id)
                .outerjoin(TeamMember, and_(TeamMember.team_id == Team.id, TeamMember.user_id == user_id))
                .where(Team.id.in_(missing))
                .execution_options(populate_existing=True)
            )
        found = {team.id: (team, member_id) for team, member_id in rows}
        for team_id in missing:
            team, member_id = found.get(team_id, (None, None))
            cache["team", team_id] = team
            cache["team_member", team_id, user_id] = team is not None and (
                team.owner_id == user_id or member_id is not None
            )
    return names


async def _preload_grants(
    db: AsyncSession,
    user_id: str,
    *,
    canvas_ids: set[str],
    folder_ids: set[str],
) -> dict[tuple[str, str], str]:
    """Prime both positive and negative grant lookups. Return newest pending requests by scope."""
    targets = {"canvas": canvas_ids, "folder": folder_ids}
    if not canvas_ids and not folder_ids:
        return {}

    def matches(model: type[EditPermissionGrant] | type[EditPermissionRequest]):
        return or_(
            *(and_(model.resource_type == kind, model.resource_id.in_(ids)) for kind, ids in targets.items() if ids)
        )

    grants = await db.execute(
        select(EditPermissionGrant.resource_type, EditPermissionGrant.resource_id).where(
            EditPermissionGrant.grantee_user_id == user_id, matches(EditPermissionGrant)
        )
    )
    granted = set(grants)
    cache = _get_perm_cache(db)
    for kind, ids in targets.items():
        for resource_id in ids:
            cache["grant", kind, resource_id, user_id] = (kind, resource_id) in granted

    requests = await db.execute(
        select(EditPermissionRequest.resource_type, EditPermissionRequest.resource_id, EditPermissionRequest.id)
        .where(
            EditPermissionRequest.requester_user_id == user_id,
            EditPermissionRequest.status == "pending",
            matches(EditPermissionRequest),
        )
        .order_by(EditPermissionRequest.created_at.desc())
    )
    pending = {}
    for kind, resource_id, request_id in requests:
        pending.setdefault((kind, resource_id), request_id)
    return pending


async def populate_canvases_access_metadata(
    db: AsyncSession,
    canvases: Sequence[Canvas],
    reads: Sequence[CanvasRead],
    current_user_id: str,
) -> None:
    """Use the same role decisions as detail reads, with at most five bulk queries."""
    if not canvases:
        return
    owners = await _preload_owners_and_teams(db, canvases, current_user_id)
    cache = _get_perm_cache(db)
    missing = {c.folder_id for c in canvases if c.folder_id and ("folder", c.folder_id) not in cache}
    if missing:
        with _preserve_pending_edits(db):
            rows = await db.scalars(
                select(CanvasFolder).where(CanvasFolder.id.in_(missing)).execution_options(populate_existing=True)
            )
        found = {f.id: f for f in rows}
        for fid in missing:
            cache["folder", fid] = found.get(fid)

    candidates = [
        c
        for c in canvases
        if c.space_type == "team"
        and await has_canvas_access(db, c, current_user_id)
        and not await can_manage_canvas(db, c, current_user_id)
    ]
    canvas_ids = {c.id for c in candidates}
    pending = await _preload_grants(
        db, current_user_id, canvas_ids=canvas_ids, folder_ids={c.folder_id for c in candidates if c.folder_id}
    )
    for c, item in zip(canvases, reads, strict=False):
        item.owner_id = c.user_id
        item.owner_name = user_display_name(owners.get(c.user_id)) if c.user_id else ""
        item.can_edit, item.access_role = await resolve_canvas_access(db, c, current_user_id)
        item.pending_request_id = None
        if not item.can_edit and c.id in canvas_ids:
            item.pending_request_id = pending.get(("canvas", c.id)) or (
                pending.get(("folder", c.folder_id)) if c.folder_id else None
            )


async def populate_folders_access_metadata(
    db: AsyncSession,
    folders: Sequence[CanvasFolder],
    reads: Sequence[FolderRead],
    current_user_id: str,
) -> None:
    if not folders:
        return
    owners = await _preload_owners_and_teams(db, folders, current_user_id)
    folder_ids = {
        f.id
        for f in folders
        if f.space_type == "team"
        and await has_folder_access(db, f, current_user_id)
        and not await can_manage_folder(db, f, current_user_id)
    }
    pending = await _preload_grants(db, current_user_id, canvas_ids=set(), folder_ids=folder_ids)
    for f, item in zip(folders, reads, strict=False):
        item.owner_id = f.user_id
        item.owner_name = user_display_name(owners.get(f.user_id)) if f.user_id else ""
        item.can_edit, item.access_role = await resolve_folder_access(db, f, current_user_id)
        item.pending_request_id = None if item.can_edit else pending.get(("folder", f.id))
