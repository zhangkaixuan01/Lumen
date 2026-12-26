"""Canvas and folder visibility, edit roles and session-scoped permission queries."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.folder import CanvasFolder
from app.models.team import Team, TeamMember
from app.models.user import User
from app.schemas.canvas import AccessRole
from app.services.canvas_lock import begin_sqlite_canvas_write

READONLY_CANVAS_DETAIL = "当前画布为只读模式，请先向作者申请编辑权限"
READONLY_FOLDER_DETAIL = "当前项目为只读模式，请先向作者申请编辑权限"

_PERM_CACHE_KEY = "_perm_cache"
_PERM_CACHE_HOOKED_KEY = "_perm_cache_hooked"
_PERM_MUTATION_MODELS = (Team, TeamMember, CanvasFolder, EditPermissionGrant)


def invalidate_perm_cache(db: AsyncSession) -> None:
    """Clear request-scoped permission cache attached to `db.info`."""
    try:
        cache = db.info.get(_PERM_CACHE_KEY)
        if isinstance(cache, dict):
            cache.clear()
    except Exception:
        pass


def _get_perm_cache(db: AsyncSession) -> dict[Any, Any]:
    """Return request-scoped permission cache on `db.info`, auto-invalidated on session writes."""
    info = db.info
    cache = info.get(_PERM_CACHE_KEY)
    if not isinstance(cache, dict):
        cache = {}
        info[_PERM_CACHE_KEY] = cache
    if not info.get(_PERM_CACHE_HOOKED_KEY):
        info[_PERM_CACHE_HOOKED_KEY] = True
        try:
            sync_sess = db.sync_session

            def _clear_on_tx_event(_session: Any, *_args: Any) -> None:
                c = info.get(_PERM_CACHE_KEY)
                if isinstance(c, dict):
                    c.clear()

            def _clear_on_dml(execute_state: Any) -> None:
                if execute_state.is_delete or execute_state.is_update or getattr(execute_state, "is_insert", False):
                    c = info.get(_PERM_CACHE_KEY)
                    if isinstance(c, dict):
                        c.clear()

            event.listen(sync_sess, "after_flush", _clear_on_tx_event)
            # Includes close/reset without explicit commit or rollback. Session.info
            # survives close, so a reused session must not inherit an old membership.
            event.listen(sync_sess, "after_transaction_end", _clear_on_tx_event)
            event.listen(sync_sess, "do_orm_execute", _clear_on_dml)
        except Exception:
            pass
    # Guard against unflushed in-session mutations to permission/team/folder ORM objects
    if cache and (db.new or db.dirty or db.deleted):
        for pending_set in (db.new, db.dirty, db.deleted):
            if any(isinstance(obj, _PERM_MUTATION_MODELS) for obj in pending_set):
                cache.clear()
                break
    return cache


@contextmanager
def _preserve_pending_edits(db: AsyncSession) -> Iterator[None]:
    """populate_existing resets dirty columns when the caller has suspended autoflush.

    Preserve only explicitly edited values, so unmodified ownership and other
    fields still refresh. Do not flush early or change the caller's lock order.
    """
    if db.autoflush or not db.dirty:
        yield
        return
    pending = []
    for obj in db.dirty:
        if not isinstance(obj, (Canvas, CanvasNode, CanvasEdge, Team, CanvasFolder)):
            continue
        state = inspect(obj)
        for col in state.mapper.column_attrs:
            change = state.attrs[col.key].history
            if change.added:
                pending.append((obj, col.key, change.added[0]))
    try:
        yield
    finally:
        for obj, key, value in pending:
            if not inspect(obj).attrs[key].history.has_changes():
                setattr(obj, key, value)


async def _get_cached_team(db: AsyncSession, team_id: str) -> Team | None:
    cache = _get_perm_cache(db)
    key = ("team", team_id)
    if key in cache:
        return cache[key]
    with _preserve_pending_edits(db):
        team = await db.get(Team, team_id, populate_existing=True)
    cache[key] = team
    return team


async def get_cached_folder(db: AsyncSession, folder_id: str) -> CanvasFolder | None:
    cache = _get_perm_cache(db)
    key = ("folder", folder_id)
    if key in cache:
        return cache[key]
    with _preserve_pending_edits(db):
        folder = await db.get(CanvasFolder, folder_id, populate_existing=True)
    cache[key] = folder
    return folder


async def _has_cached_edit_grant(
    db: AsyncSession,
    resource_type: str,
    resource_id: str,
    user_id: str,
) -> bool:
    cache = _get_perm_cache(db)
    key = ("grant", resource_type, resource_id, user_id)
    if key in cache:
        return bool(cache[key])
    grant_id = await db.scalar(
        select(EditPermissionGrant.id)
        .where(
            EditPermissionGrant.resource_type == resource_type,
            EditPermissionGrant.resource_id == resource_id,
            EditPermissionGrant.grantee_user_id == user_id,
        )
        .limit(1)
    )
    has_grant = grant_id is not None
    cache[key] = has_grant
    return has_grant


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
    cache = _get_perm_cache(db)
    mkey = ("team_member", team_id, user_id)
    if mkey in cache:
        return bool(cache[mkey])
    team = await _get_cached_team(db, team_id)
    if team is None:
        cache[mkey] = False
        return False
    if team.owner_id == user_id:
        cache[mkey] = True
        return True
    member_id = await db.scalar(
        select(TeamMember.id).where(TeamMember.team_id == team_id, TeamMember.user_id == user_id).limit(1)
    )
    is_member = member_id is not None
    cache[mkey] = is_member
    return is_member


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
        folder = await get_cached_folder(db, canvas.folder_id)
        if folder is not None and folder.user_id == user_id:
            return True
    if canvas.team_id:
        team = await _get_cached_team(db, canvas.team_id)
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
        team = await _get_cached_team(db, folder.team_id)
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

    if await _has_cached_edit_grant(db, "canvas", canvas.id, user_id):
        return True, "editor"

    if canvas.folder_id and await _has_cached_edit_grant(db, "folder", canvas.folder_id, user_id):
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
        if await _has_cached_edit_grant(db, "folder", folder.id, user_id):
            return True, "editor"
    return False, "viewer"


async def find_accessible_canvas(
    db: AsyncSession,
    canvas_id: str,
    user_id: str,
    *,
    load_graph: bool = False,
    for_update: bool = False,
    fresh: bool = False,
) -> Canvas | None:
    """Check visibility. At a write boundary refresh both permission and ORM state."""
    if for_update or fresh:
        invalidate_perm_cache(db)
    with _preserve_pending_edits(db):
        if load_graph or for_update:
            stmt = select(Canvas).where(Canvas.id == canvas_id)
            if load_graph:
                stmt = stmt.options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
            if for_update:
                await begin_sqlite_canvas_write(db, canvas_id)
                stmt = stmt.with_for_update()
            canvas = await db.scalar(stmt.execution_options(populate_existing=for_update or fresh))
        else:
            canvas = await db.get(Canvas, canvas_id, populate_existing=fresh)
    return canvas if await has_canvas_access(db, canvas, user_id) else None


async def find_accessible_node(
    db: AsyncSession,
    node_id: str,
    user_id: str,
    *,
    canvas_id: str | None = None,
    fresh: bool = False,
) -> tuple[CanvasNode, Canvas] | None:
    with _preserve_pending_edits(db):
        node = await db.get(CanvasNode, node_id, populate_existing=fresh)
    if node is None or (canvas_id is not None and node.canvas_id != canvas_id):
        return None
    canvas = await find_accessible_canvas(db, node.canvas_id, user_id, fresh=fresh)
    return (node, canvas) if canvas is not None else None


async def find_accessible_folder(
    db: AsyncSession, folder_id: str, user_id: str, *, for_update: bool = False
) -> CanvasFolder | None:
    stmt = select(CanvasFolder).where(CanvasFolder.id == folder_id).execution_options(populate_existing=True)
    if for_update:
        invalidate_perm_cache(db)
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
    with _preserve_pending_edits(db):
        folder = await db.scalar(stmt)
    return folder if await has_folder_access(db, folder, user_id) else None
