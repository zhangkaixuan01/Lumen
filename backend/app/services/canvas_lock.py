"""SQLite write serialization for transactions that lock a canvas on PostgreSQL."""

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import Canvas


async def begin_sqlite_canvas_write(db: AsyncSession, canvas_id: str) -> None:
    # SQLite ignores FOR UPDATE and may defer the write transaction until
    # flush. Acquire it before reading settings, editing the graph or checking live slots.
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        await db.execute(
            update(Canvas)
            .where(Canvas.id == canvas_id)
            .values(updated_at=Canvas.updated_at)
            .execution_options(synchronize_session=False)
        )
