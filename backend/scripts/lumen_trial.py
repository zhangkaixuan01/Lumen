"""Container-only entry points for a named local trial. No host .env or Docker access."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import time
import warnings
from pathlib import Path

from app.core.config import Settings
from app.core.installation import InstallationError, bootstrap_password, require_current_schema

STATE = Path("/state")


def initialize(state: Path, instance: str, port: int, password: str) -> None:
    if any(state.iterdir()):
        raise InstallationError("Configuration already exists. Use up or restore this instance.")
    if not re.fullmatch("[a-f0-9]{32}", instance) or not 1024 <= port <= 65535:
        raise InstallationError("Invalid trial identity or loopback port.")
    secret = secrets.token_urlsafe(48)
    config = Settings(_env_file=None, app_env="production", jwt_secret_key=secret, bootstrap_admin_password=password)
    if not bootstrap_password(config):
        raise InstallationError("An initial password is required.")
    with (state / "database").open("x") as stream:
        stream.write(secrets.token_hex(32))
    with (state / "instance.json").open("x") as stream:
        json.dump({"id": instance, "port": port, "secret": secret, "initial": password}, stream)


def environment(state: Path, instance: str, port: int) -> dict[str, str]:
    data = json.loads((state / "instance.json").read_text())
    if data["id"] != instance or data["port"] != port:
        raise InstallationError("Configuration does not belong to this trial or port.")
    database = (state / "database").read_text()
    if not re.fullmatch("[a-f0-9]{64}", database) or len(data["secret"]) < 32:
        raise InstallationError("Incomplete configuration. Restore the original trial volume.")
    origin = f"http://127.0.0.1:{port}"
    return {
        "APP_ENV": "production",
        "JWT_SECRET_KEY": data["secret"],
        "BOOTSTRAP_ADMIN_PASSWORD": data["initial"],
        "LUMEN_INSTANCE_ID": instance,
        "DATABASE_URL": f"postgresql+asyncpg://lumen:{database}@postgres:5432/lumen",
        "REDIS_URL": "redis://redis:6379/0",
        "CORS_ORIGINS": json.dumps([origin]),
        "STORAGE_PROVIDER": "local",
        "STORAGE_LOCAL_ROOT": "/media/lumen",
        "STORAGE_PUBLIC_BASE_URL": f"{origin}/static/storage",
        "LUMEN_DRAIN_FILE": "/tmp/lumen-drain",
    }


def needs_migration(connection, installed: bool) -> bool:
    from sqlalchemy import inspect

    if not installed and not inspect(connection).get_table_names():
        return True
    require_current_schema(connection)
    return False


async def migrate(state: Path) -> None:
    import fcntl

    from sqlalchemy.ext.asyncio import create_async_engine

    marker = state / "installed"
    with (state / "migration.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        engine = create_async_engine(Settings().database_url)
        try:
            async with engine.connect() as conn:
                fresh = await conn.run_sync(needs_migration, marker.exists())
            if fresh:
                subprocess.run(["alembic", "upgrade", "head"], check=True)
                async with engine.connect() as conn:
                    await conn.run_sync(require_current_schema)
            marker.touch()
        finally:
            await engine.dispose()


def has_work(client) -> bool:
    from arq.constants import default_queue_name

    # ARQ keeps waiting, deferred and running jobs in the same sorted set.
    # Scheduled housekeeping is the only work which can be restarted safely.
    return any(not job.startswith(b"cron:") for job, _ in client.zscan_iter(default_queue_name))


def drain() -> int:
    from redis import Redis

    with Redis.from_url(Settings().redis_url, socket_timeout=5) as client:
        deadline = time.monotonic() + 30
        while has_work(client):
            if time.monotonic() >= deadline:
                print("Pending work. Worker and data services remain running. Retry stop later.", file=sys.stderr)
                return 1
            time.sleep(1)
    return 0


def check() -> int:
    from scripts import lumen_check

    args = [
        "--ready-url",
        "http://web/api/v1/ready",
        "--frontend-manifest",
        "http://web/lumen-release.json",
        "--wait",
        "45",
    ]
    if os.environ.get("GIT_COMMIT_SHA"):
        return lumen_check.main(["--release", *args])
    return lumen_check.main(args, trial_archive=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "validate", "migrate", "api", "worker", "check", "drain"])
    parser.add_argument("--password-stdin", action="store_true")
    args = parser.parse_args()
    try:
        instance = os.environ["TRIAL_ID"]
        port = int(os.environ["TRIAL_PORT"])
        if args.action == "init":
            os.umask(0o077)
            if args.password_stdin:
                password = sys.stdin.readline().removesuffix("\n")
            elif sys.stdin.isatty():
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    password = getpass.getpass("Initial admin password (6–128 characters): ")
                    if password != getpass.getpass("Repeat password: "):
                        raise InstallationError("Passwords do not match.")
            else:
                raise InstallationError("Use a private terminal or explicitly supply --password-stdin.")
            initialize(STATE, instance, port, password)
            return 0
        os.environ.update(environment(STATE, instance, port))
        if args.action == "validate":
            Settings()
            return 0
        if args.action == "migrate":
            asyncio.run(migrate(STATE))
            return 0
        if args.action == "check":
            return check()
        if args.action == "drain":
            return drain()
        if not (STATE / "installed").is_file():
            raise InstallationError("Run the migration check first.")
        if args.action == "api":
            Path(os.environ["LUMEN_DRAIN_FILE"]).unlink(missing_ok=True)
            os.execlp("uvicorn", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log")
        os.execlp("arq", "arq", "app.workers.arq_worker.WorkerSettings")
    except InstallationError as exc:
        print(str(exc), file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print(f"Trial {args.action} failed. Check configuration, service logs and volumes.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
