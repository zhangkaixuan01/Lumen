"""HTTP translation and backwards-compatible exports for collaboration endpoints."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.services.access_metadata import (
    populate_canvases_access_metadata as populate_canvases_access_metadata,
)
from app.services.access_metadata import (
    populate_folders_access_metadata as populate_folders_access_metadata,
)
from app.services.access_metadata import (
    resolve_canvas_permission_metadata as resolve_canvas_permission_metadata,
)
from app.services.canvas_access import (
    READONLY_CANVAS_DETAIL as READONLY_CANVAS_DETAIL,
)
from app.services.canvas_access import (
    READONLY_FOLDER_DETAIL as READONLY_FOLDER_DETAIL,
)
from app.services.canvas_access import (
    can_access_canvas as can_access_canvas,
)
from app.services.canvas_access import (
    can_manage_canvas as can_manage_canvas,
)
from app.services.canvas_access import (
    can_manage_folder as can_manage_folder,
)
from app.services.canvas_access import find_accessible_canvas, find_accessible_node
from app.services.canvas_access import (
    get_cached_folder as get_cached_folder,
)
from app.services.canvas_access import (
    has_canvas_access as has_canvas_access,
)
from app.services.canvas_access import (
    has_folder_access as has_folder_access,
)
from app.services.canvas_access import (
    invalidate_perm_cache as invalidate_perm_cache,
)
from app.services.canvas_access import (
    is_team_member_or_owner as is_team_member_or_owner,
)
from app.services.canvas_access import (
    resolve_canvas_access as resolve_canvas_access,
)
from app.services.canvas_access import (
    resolve_folder_access as resolve_folder_access,
)
from app.services.canvas_access import (
    user_display_name as user_display_name,
)
from app.services.permission_cleanup import (
    cleanup_resource_permissions as cleanup_resource_permissions,
)
from app.services.permission_cleanup import (
    mark_request_notifications_resolved as mark_request_notifications_resolved,
)
from app.services.post_commit import (
    flush_pending_user_revocations as flush_pending_user_revocations,
)
from app.services.post_commit import (
    queue_run_checkpoint_cleanup as queue_run_checkpoint_cleanup,
)
from app.services.post_commit import (
    queue_user_notification_event as queue_user_notification_event,
)
from app.services.post_commit import (
    queue_user_revocation as queue_user_revocation,
)
from app.services.run_cancellation import (
    cancel_agent_run_in_tx as cancel_agent_run_in_tx,
)
from app.services.run_cancellation import (
    cancel_user_runs_on_canvases as cancel_user_runs_on_canvases,
)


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
    canvas = await find_accessible_canvas(db, canvas_id, user_id, load_graph=load_graph, for_update=for_update)
    if canvas is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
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
    pair = await find_accessible_node(db, node_id, user_id, canvas_id=canvas_id)
    if pair is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    return pair[0]


async def get_editable_node(
    db: AsyncSession,
    node_id: str,
    user_id: str,
    *,
    canvas_id: str | None = None,
    not_found_detail: str = "Node not found",
) -> CanvasNode:
    """Fetch an accessible CanvasNode and verify `user_id` can edit its parent Canvas (else 403)."""
    pair = await find_accessible_node(db, node_id, user_id, canvas_id=canvas_id)
    if pair is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    node, canvas = pair
    await require_canvas_edit(db, canvas, user_id)
    return node
