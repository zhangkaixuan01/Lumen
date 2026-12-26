"""Fence tool work independently of the session's final state write."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select, update

from app.agents.deps import AgentDeps
from app.models.task import AgentRun

STALE_TURN = "本轮对话已结束或已由其他执行器接管，已停止操作。"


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
    return row is not None and row.status == "running" and str(row[1]) == str(epoch)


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
