"""Lumen FastAPI application entry point."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.database import close_db, init_db_tables
from app.core.redis import close_redis
from app.providers import get_model_registry
from app.storage import get_storage_provider


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.app_env == "development":
        await init_db_tables()
    # Warm up pluggable storage & model registries on startup so misconfiguration fails fast
    get_storage_provider()
    get_model_registry()
    yield
    await close_redis()
    await close_db()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=f"{settings.app_name} API",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if settings.storage_provider == "local":
        local_root = Path(settings.storage_local_root).resolve()
        local_root.mkdir(parents=True, exist_ok=True)
        app.mount("/static/storage", StaticFiles(directory=str(local_root)), name="local-storage")

    app.include_router(api_router)
    return app


app = create_app()
