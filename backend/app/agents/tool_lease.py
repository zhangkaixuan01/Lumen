"""Fence tool work independently of the session's final state write."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.models.task import AgentRun

STALE_TURN = "本轮对话已结束或已由其他执行器接管，已停止操作。"


async def can_edit_canvas_now(db: AsyncSession, canvas_id: str, user_id: str) -> bool:
    """Refresh an Agent's edit grant after asynchronous preparation or queueing."""
    from app.models.user import User
    from app.services.canvas_access import find_accessible_canvas, resolve_canvas_access

    canvas = await find_accessible_canvas(db, canvas_id, user_id, fresh=True)
    if canvas is None or not await db.scalar(select(User.is_active).where(User.id == user_id)):
        return False
    return (await resolve_canvas_access(db, canvas, user_id))[0]


async def current_turn(deps: AgentDeps, *, lock: bool = False) -> bool:
    """Read the database, never the session identity map. A standalone tool has no lease."""
    epoch = getattr(deps, "lease_epoch", None)
    if epoch is None:
        return True
    db = deps.db
    stmt = select(AgentRun.status, AgentRun.state["lease_epoch"].as_string()).where(
        AgentRun.id == deps.run_id, AgentRun.canvas_id == deps.canvas_id
    )
    with db.no_autoflush:
        if lock:
            stmt = stmt.add_columns(AgentRun.state["queued_steers"])
            if db.get_bind().dialect.name == "sqlite":
                # Start a write transaction before testing ownership, as FOR UPDATE is ignored.
                await db.execute(
                    update(AgentRun)
                    .where(AgentRun.id == deps.run_id)
                    .values(updated_at=AgentRun.updated_at)
                    .execution_options(synchronize_session=False)
                )
            else:
                stmt = stmt.with_for_update()
        row = (await db.execute(stmt)).one_or_none()
    if row is None or row.status != "running" or str(row[1]) != str(epoch):
        return False
    if lock:
        # An interruption received during media preparation belongs to the
        # next decision. Never commit the superseded plan before draining it.
        if row[2]:
            return False
        if deps.requester_user_id:
            return await can_edit_canvas_now(db, deps.canvas_id, deps.requester_user_id)
    return True


async def lock_turn(deps: AgentDeps) -> None:
    """Call inside the tool's short write transaction, with its usual rollback/cleanup handler."""
    if not await current_turn(deps, lock=True):
        raise RuntimeError(STALE_TURN)


@asynccontextmanager
async def owned_edit(deps: AgentDeps) -> AsyncIterator[bool]:
    """Memory and revert helpers commit internally, but early exits must release our lock."""
    if getattr(deps, "lease_epoch", None) is None:
        yield True
        return
    db = deps.db
    allowed = await current_turn(deps, lock=True)
    transaction = db.get_transaction()
    try:
        yield allowed
    finally:
        if db.get_transaction() is transaction:
            await db.rollback()
