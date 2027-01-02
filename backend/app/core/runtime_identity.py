"""Short-lived, per-process deployment evidence, separate from ARQ liveness."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from contextlib import suppress
from pathlib import Path

from arq.connections import ArqRedis
from arq.constants import default_queue_name
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.core.installation import DEPLOYED
from app.storage.local import resolve_local_storage_root

PREFIX = "lumen:runtime:v1:"
TTL = 45
HEADER = "X-Lumen-Runtime"


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def identity(settings: Settings, *, queue_name: str = default_queue_name) -> dict[str, str]:
    """Never publish raw URLs, auth material, directory names or user data."""
    url = make_url(settings.database_url)
    backend = url.get_backend_name()
    if backend == "sqlite":
        target = [backend, str(Path(url.database or "").resolve())]
    else:
        # The dialect applies DSN query parameters after the authority and path.
        # Fingerprint only the effective target, never usernames, passwords or full DSNs.
        _, options = url.get_dialect()().create_connect_args(url)
        target = [backend, options.get("host"), options.get("port") or 5432, options.get("database")]
    driver = settings.storage_provider
    media: list[object] = [driver]
    if driver == "local":
        media.extend([str(resolve_local_storage_root(settings.storage_local_root)), settings.storage_public_base_url])
    else:
        media.extend(
            [
                settings.storage_private_bucket,
                *(
                    getattr(settings, f"{driver}_{name}", None)
                    for name in ("bucket", "region", "endpoint", "endpoint_url", "cdn_domain")
                ),
            ]
        )
    build = settings.git_commit_sha.strip().lower()
    instance = settings.lumen_instance_id.strip()
    return {
        "instance": _digest(instance) if instance else "",
        "commit": build if re.fullmatch("[0-9a-f]{7,64}", build) else "",
        "environment": settings.app_env if settings.app_env in DEPLOYED else "local",
        "queue": _digest(queue_name),
        "database": _digest(target),
        "storage": _digest(media),
    }


class RuntimeHeartbeat:
    def __init__(self, role: str, settings: Settings, *, worker_pool: ArqRedis | None = None):
        self.id = uuid.uuid4().hex
        self.key = f"{PREFIX}{role}:{self.id}"
        self._pool = worker_pool
        queue_name = worker_pool.default_queue_name if worker_pool is not None else default_queue_name
        self.value = json.dumps(identity(settings, queue_name=queue_name))
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self._publish())

    def _redis(self):
        from app.core.redis import get_redis

        return self._pool if self._pool is not None else get_redis()

    async def _publish(self) -> None:
        while True:
            # Liveness must remain accessible during a Redis outage. Release checks fail closed.
            with suppress(Exception):
                async with asyncio.timeout(3):
                    await self._redis().set(self.key, self.value, ex=TTL)
            await asyncio.sleep(15)

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
            with suppress(Exception):
                async with asyncio.timeout(2):
                    await self._redis().delete(self.key)


def start_runtime(role: str, settings: Settings, *, worker_pool: ArqRedis | None = None) -> RuntimeHeartbeat | None:
    if (
        settings.app_env not in DEPLOYED
        and not settings.lumen_instance_id.strip()
        and not settings.git_commit_sha.strip()
    ):
        return None
    heartbeat = RuntimeHeartbeat(role, settings, worker_pool=worker_pool)
    heartbeat.start()
    return heartbeat
