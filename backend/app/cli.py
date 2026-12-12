"""Minimal Lumen administrative CLI (`python -m app.cli admin grant|revoke|list`)."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable

from sqlalchemy import func, select

from app.core.database import close_db, get_session_factory
from app.models.user import User


async def _set_admin(username: str, is_admin: bool, *, force: bool = False) -> int:
    clean = username.strip()
    if not clean:
        print("Error: username is required.", file=sys.stderr)
        return 1
    async with get_session_factory()() as db:
        user = await db.scalar(select(User).where(func.lower(User.username) == clean.lower()))
        if user is None:
            print(f"Error: user '{clean}' not found.", file=sys.stderr)
            return 1
        if not is_admin and user.is_admin and user.is_active and not force:
            active_admin_count = int(
                (
                    await db.scalar(
                        select(func.count())
                        .select_from(User)
                        .where(User.is_admin.is_(True), User.is_active.is_(True))
                    )
                )
                or 0
            )
            if active_admin_count <= 1:
                print(
                    f"Error: refusing to revoke the last active superadmin '{user.username}'. "
                    "Pass --force to override.",
                    file=sys.stderr,
                )
                return 1
        user.is_admin = is_admin
        await db.commit()
        action = "granted" if is_admin else "revoked"
        print(f"Admin privileges {action} for user '{user.username}' ({user.id}).")
        return 0


async def _list_admins() -> int:
    async with get_session_factory()() as db:
        admins = (
            await db.scalars(select(User).where(User.is_admin.is_(True)).order_by(User.created_at))
        ).all()
        if not admins:
            print("No admin users configured.")
            return 0
        for u in admins:
            print(f"{u.id}\t{u.username}\t{u.nickname}\tactive={u.is_active}")
        return 0


async def _run_with_db_cleanup(coro: Awaitable[int]) -> int:
    try:
        return await coro
    finally:
        await close_db()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "admin":
        sub = args[1]
        if sub == "list" and len(args) == 2:
            return asyncio.run(_run_with_db_cleanup(_list_admins()))
        if sub == "grant" and len(args) == 3:
            return asyncio.run(_run_with_db_cleanup(_set_admin(args[2], True)))
        if sub == "revoke":
            rest = args[2:]
            force = "--force" in rest
            usernames = [a for a in rest if a != "--force"]
            if len(usernames) == 1 and (len(rest) == 1 or (force and len(rest) == 2)):
                return asyncio.run(
                    _run_with_db_cleanup(_set_admin(usernames[0], False, force=force))
                )
    print(
        "Usage:\n"
        "  python -m app.cli admin list\n"
        "  python -m app.cli admin grant <username>\n"
        "  python -m app.cli admin revoke <username> [--force]",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
