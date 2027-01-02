"""Shared, read-only startup checks. Never log database identifiers or configuration values."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from sqlalchemy import inspect, select
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.team import Team
from app.models.user import User

BACKEND = Path(__file__).resolve().parents[2]
DEPLOYED = ("staging", "production")
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_LENGTH = 128


class InstallationError(RuntimeError):
    """An operator-facing error containing only a field or a remediation."""


def bootstrap_password(settings: Settings) -> str | None:
    """Call only after verifying an empty user table. Empty explicitly opts out."""
    password = settings.bootstrap_admin_password
    if password == "":
        return None
    # Preserve the historical development login, never accept it on a deployed installation.
    if password == "admin" and settings.app_env not in DEPLOYED:
        return password
    if (
        password != password.strip()
        or "\x00" in password
        or len(password.splitlines()) != 1
        or not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH
    ):
        raise InstallationError(
            "Set BOOTSTRAP_ADMIN_PASSWORD to a unique 6–128 character single-line password "
            "without surrounding whitespace, or explicitly leave it empty to skip administrator creation."
        )
    return password


@lru_cache(maxsize=1)
def migration_heads() -> frozenset[str]:
    from alembic.script import ScriptDirectory

    return frozenset(ScriptDirectory(str(BACKEND / "alembic")).get_heads())


def current_heads(conn: Connection) -> frozenset[str]:
    from alembic.migration import MigrationContext

    return frozenset(MigrationContext.configure(conn).get_current_heads())


def require_current_schema(conn: Connection, *, allow_unversioned: bool = False) -> bool:
    """Return True for a current managed schema, False only for an allowed legacy dev database."""
    actual = current_heads(conn)
    if not actual and allow_unversioned and not inspect(conn).has_table("alembic_version"):
        return False
    if not actual or actual != migration_heads():
        raise InstallationError(
            "Database revision not current. Check the target database, back up and run alembic upgrade head."
        )
    return True


async def has_users(db: AsyncSession) -> bool:
    return await db.scalar(select(User.id).limit(1)) is not None


async def check_account_schema(db: AsyncSession) -> None:
    # A current version stamp alone does not prove that a restored schema is intact.
    # Match the order of legacy development table upgrades.
    for model in (Team, User):
        await db.execute(select(model).limit(0))


async def check_installation(db: AsyncSession, settings: Settings) -> tuple[bool, str | None]:
    """Return (has existing users, optional initial password) without changing the database."""
    if settings.app_env != "test":
        await (await db.connection()).run_sync(
            require_current_schema, allow_unversioned=settings.app_env not in DEPLOYED
        )
        await check_account_schema(db)
    if await has_users(db):
        return True, None
    return False, bootstrap_password(settings)
