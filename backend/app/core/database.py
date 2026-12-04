"""Async SQLAlchemy 2.0 database engine & session management."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.models import Base

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.database_url
        kwargs: dict[str, Any] = {"echo": False, "pool_pre_ping": True}
        if url.startswith("sqlite"):
            # Ensure parent directory exists for local SQLite file
            if ":///" in url:
                raw_path = url.split(":///", 1)[1].split("?", 1)[0]
                if raw_path and raw_path != ":memory:":
                    Path(raw_path).resolve().parent.mkdir(parents=True, exist_ok=True)
        else:
            kwargs["pool_size"] = 20
            kwargs["max_overflow"] = 20
        _engine = create_async_engine(url, **kwargs)
        if url.startswith("sqlite"):

            @event.listens_for(_engine.sync_engine, "connect")
            def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


async def init_db_tables() -> None:
    """Ensure all ORM tables exist (used in local dev & SQLite test suites; production uses Alembic)."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        dialect_name = conn.dialect.name
        if dialect_name == "postgresql":
            await conn.execute(
                text(
                    "ALTER TABLE canvas_folders ADD COLUMN IF NOT EXISTS "
                    "settings JSONB NOT NULL DEFAULT '{}'::jsonb"
                )
            )
            await conn.execute(
                text("ALTER TABLE teams ADD COLUMN IF NOT EXISTS invite_code VARCHAR(64)")
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_teams_invite_code "
                    "ON teams (invite_code)"
                )
            )
        elif dialect_name == "sqlite":
            pragma_rows = (await conn.execute(text("PRAGMA table_info(canvas_folders)"))).fetchall()
            col_names = {str(row[1]) for row in pragma_rows}
            if pragma_rows and "settings" not in col_names:
                await conn.execute(
                    text("ALTER TABLE canvas_folders ADD COLUMN settings JSON NOT NULL DEFAULT '{}'")
                )
            team_pragma = (await conn.execute(text("PRAGMA table_info(teams)"))).fetchall()
            team_cols = {str(row[1]) for row in team_pragma}
            if team_pragma and "invite_code" not in team_cols:
                await conn.execute(text("ALTER TABLE teams ADD COLUMN invite_code VARCHAR(64)"))
                await conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS ix_teams_invite_code "
                        "ON teams (invite_code)"
                    )
                )


async def get_db() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def close_db() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
