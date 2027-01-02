"""Health check endpoint."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.runtime_identity import HEADER

router = APIRouter(tags=["system"])


@router.get("/health")
async def health_check() -> dict[str, Any]:
    from app.core.redis import get_redis, is_arq_worker_healthy

    settings = get_settings()
    redis_ok = worker_ok = False
    try:
        async with asyncio.timeout(3):
            redis_ok = bool(await get_redis().ping())
            if redis_ok:
                worker_ok = await is_arq_worker_healthy()
    except Exception:
        worker_ok = False
    return {
        "status": "ok",
        "app": settings.app_name,
        "env": settings.app_env,
        "redis": "ok" if redis_ok else "degraded",
        "worker": "ok" if worker_ok else "offline",
    }


@router.get("/ready")
async def readiness(request: Request, response: Response, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Readiness for accepting background work. /health remains a liveness probe."""
    state = await health_check()
    if runtime_id := getattr(request.app.state, "runtime_id", None):
        response.headers[HEADER] = runtime_id
    try:
        async with asyncio.timeout(3):
            await db.execute(text("SELECT 1"))
        state["database"] = "ok"
    except Exception:
        state["database"] = "offline"
    if not all(state[k] == "ok" for k in ("database", "redis", "worker")):
        response.status_code = 503
        state["status"] = "degraded"
    return state
