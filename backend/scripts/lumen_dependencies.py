"""Bounded reads of deployment evidence. Results contain only allowlisted fields."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
from alembic.script import ScriptDirectory
from redis.asyncio import Redis
from sqlalchemy import URL, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import Settings
from app.core.installation import (
    BACKEND,
    InstallationError,
    bootstrap_password,
    check_account_schema,
    current_heads,
    has_users,
    migration_heads,
)
from app.core.runtime_identity import PREFIX, TTL, identity
from app.models.user import User


@dataclass(frozen=True)
class Check:
    scope: str
    status: str
    code: str
    action: str = ""
    blocking: bool = False
    retryable: bool = False
    metrics: dict[str, int] | None = None

    def as_dict(self):
        return asdict(self)


def failure(scope: str, code: str, action: str, *, retryable: bool = False) -> Check:
    return Check(scope, "fail", code, action, True, retryable)


def success(scope: str, code: str) -> Check:
    return Check(scope, "pass", code)


def readonly_engine(settings: Settings):
    url = make_url(settings.database_url)
    if url.drivername == "sqlite+aiosqlite":
        path = Path(url.database or "").resolve()
        if not path.is_file():
            raise FileNotFoundError
        return create_async_engine(
            URL.create(url.drivername, database=path.as_uri(), query={"mode": "ro", "uri": "true"})
        )
    if url.drivername != "postgresql+asyncpg":
        raise ValueError("Unsupported DATABASE_URL driver")
    return create_async_engine(url, connect_args={"server_settings": {"default_transaction_read_only": "on"}})


async def database_checks(settings: Settings) -> list[Check]:
    engine = readonly_engine(settings)
    try:
        async with AsyncSession(engine) as db:
            actual = await (await db.connection()).run_sync(current_heads)
            expected = migration_heads()
            known = {rev.revision for rev in ScriptDirectory(str(BACKEND / "alembic")).walk_revisions()}
            # Database values are untrusted. Only display identifiers checked against the repository.
            current = ",".join(sorted(actual)) if actual and actual <= known else ("unknown" if actual else "none")
            if not actual or actual != expected:
                return [
                    failure(
                        "migration",
                        "revision_mismatch",
                        f"Current {current}, expected {','.join(sorted(expected))}. "
                        "Verify target, back up and run alembic upgrade head.",
                    )
                ]
            results = [success("migration", "current." + current)]
            # Validate the mapped user columns, not just the version stamp, before any bootstrap decision.
            await check_account_schema(db)
            if await has_users(db):
                admin = await db.scalar(
                    select(User.id).where(User.is_active.is_(True), User.is_admin.is_(True)).limit(1)
                )
                results.append(
                    success("admin", "existing")
                    if admin
                    else Check(
                        "admin",
                        "unknown",
                        "no_active_admin",
                        "Review python -m app.cli admin list before explicitly granting an existing user access.",
                    )
                )
            else:
                try:
                    password = bootstrap_password(settings)
                    if password == "admin":
                        results.append(
                            Check("admin", "unknown", "dev_default", "Set BOOTSTRAP_ADMIN_PASSWORD before first use.")
                        )
                    elif password:
                        results.append(success("admin", "pending_creation"))
                    else:
                        results.append(
                            Check(
                                "admin",
                                "skipped",
                                "explicit_skip",
                                "After registration, review python -m app.cli admin list and admin grant USERNAME.",
                            )
                        )
                except InstallationError as exc:
                    results.append(failure("admin", "invalid_bootstrap", str(exc)))
            return results
    finally:
        await engine.dispose()


async def inspect_runtime(
    redis: Redis, settings: Settings, strict: bool, api_id: str | None, *, trial_archive: bool = False
) -> list[Check]:
    expected = identity(settings)
    # The isolated trial can be built from a source archive without Git. Still require
    # exact equality on every field, including the absence of a commit on both processes.
    required = [v for k, v in expected.items() if not (trial_archive and k == "commit")]
    entries: dict[str, dict[str, dict]] = {"api": {}, "worker": {}}
    count = 0
    async for key in redis.scan_iter(match=PREFIX + "*", count=64):
        count += 1
        if count > 512:
            return [failure("runtime", "scan_limit", "Check Redis isolation and live process count.")]
        suffix = key.removeprefix(PREFIX)
        role, _, token = suffix.partition(":")
        if role not in entries or not re.fullmatch("[0-9a-f]{32}", token):
            return [failure("runtime", "invalid_stamp", "Verify runtime keys and Redis isolation.")]
        async with redis.pipeline(transaction=False) as pipe:
            raw, ttl = await pipe.get(key).ttl(key).execute()
        if ttl in (-2, 0):
            continue
        if not raw:
            return [failure(role, "invalid_stamp", "Check Redis and restart the matching release.")]
        if not 0 < ttl <= TTL or len(raw) > 2048:
            return [failure(role, "invalid_expiry", "Check process heartbeat TTL and Redis database.")]
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError
        except ValueError:
            return [failure(role, "invalid_stamp", "Check Redis and restart the matching release.")]
        entries[role][token] = value
    results = []
    for role, stamps in entries.items():
        differences = sorted(
            {k for v in stamps.values() for k, val in expected.items() if val and v.get(k) and v[k] != val}
        )
        if differences:
            results.append(
                failure(
                    role,
                    "mixed_runtime",
                    "Verify " + ", ".join(differences) + ". Isolate Redis and retire the old process before release.",
                    retryable=True,
                )
            )
        elif not stamps or not all(required) or any(v != expected for v in stamps.values()):
            results.append(
                Check(
                    role,
                    "unknown",
                    "unverified_identity",
                    "Set LUMEN_INSTANCE_ID and GIT_COMMIT_SHA on all processes. Check Redis DB and heartbeat.",
                    strict,
                    True,
                )
            )
        elif role == "api" and strict and api_id not in stamps:
            results.append(
                failure(role, "unverified_target", "Check ready URL, proxy headers and API instance.", retryable=True)
            )
        else:
            results.append(success(role, "matching_processes." + str(len(stamps))))
    return results


async def redis_checks(
    settings: Settings, strict: bool, api_id: str | None, *, trial_archive: bool = False
) -> list[Check]:
    from scripts.lumen_monitor import queue_snapshot

    async with Redis.from_url(settings.redis_url, decode_responses=True) as redis:
        await redis.ping()
        results = [success("redis", "connected")]
        ttl = await redis.ttl("lumen:arq:health")
        results.append(
            success("arq", "heartbeat")
            if 0 < ttl <= 60
            else Check("arq", "unknown", "no_recent_heartbeat", "Check Worker logs and Redis DB.", strict, True)
        )
        results.extend(await inspect_runtime(redis, settings, strict, api_id, trial_archive=trial_archive))
        queue = await queue_snapshot(redis)
        limited = queue["queued_total"] > 256
        results.append(
            Check(
                "queue",
                "unknown" if limited else "pass",
                "sample_limited" if limited else "observed",
                "Queue wait alone cannot confirm drain." if queue["queued_total"] else "",
                metrics=queue,
            )
        )
        return results


async def bounded(scope: str, timeout: float, operation, *, strict: bool = True) -> list[Check]:
    try:
        async with asyncio.timeout(timeout):
            return await operation
    except Exception as exc:
        action = {
            "database": "Check DATABASE_URL, access, users table and migrations.",
            "redis": "Check REDIS_URL, DB number, access and worker heartbeat.",
            "frontend": "Verify the served lumen-release.json and redeploy the matching frontend.",
            "ready": "Check API address, Worker, Redis and database.",
        }[scope]
        return [
            Check(
                scope,
                "fail" if strict else "unknown",
                "timeout" if isinstance(exc, TimeoutError) else "unavailable",
                action,
                strict,
                True,
            )
        ]


async def frontend_check(
    settings: Settings, target: str, timeout: float, *, trial_archive: bool = False
) -> list[Check]:
    if target.startswith(("https://", "http://")):
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream("GET", target, headers={"Cache-Control": "no-cache"}) as res:
                res.raise_for_status()
                raw = b""
                async for chunk in res.aiter_bytes():
                    raw += chunk
                    if len(raw) > 2048:
                        raise ValueError
    else:
        with Path(target).open("rb") as stream:
            raw = stream.read(2049)
    value = json.loads(raw) if len(raw) <= 2048 else {}
    commit = identity(settings)["commit"]
    if trial_archive:
        if settings.git_commit_sha or value != {"commit": None}:
            return [failure("frontend", "build_mismatch", "Check the trial images and source revision.")]
        return [Check("frontend", "unknown", "source_archive", "No clean Git revision to verify.")]
    if not commit or not value.get("commit"):
        return [Check("frontend", "unknown", "unversioned", "Build with GIT_COMMIT_SHA and verify release file.", True)]
    if commit != value["commit"]:
        return [failure("frontend", "build_mismatch", "Deploy the matching frontend and refresh caches.")]
    return [success("frontend", "matching_build")]
