"""Health check endpoint."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.core.config import get_settings

router = APIRouter(tags=["system"])


@router.get("/health")
async def health_check() -> dict[str, Any]:
    from app.core.redis import get_redis, is_arq_worker_healthy

    settings = get_settings()
    redis_ok = False
    try:
        redis_ok = bool(await get_redis().ping())
    except Exception:
        redis_ok = False
    worker_ok = await is_arq_worker_healthy() if redis_ok else False
    return {
        "status": "ok",
        "app": settings.app_name,
        "env": settings.app_env,
        "redis": "ok" if redis_ok else "degraded",
        "worker": "ok" if worker_ok else "offline",
    }
