"""Lumen FastAPI application entry point."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.database import close_db, init_db_tables
from app.core.redis import close_redis
from app.providers import get_model_registry
from app.storage import get_storage_provider

_STATIC_STORAGE_CSP = (
    "sandbox; default-src 'none'; img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; style-src 'none'; script-src 'none'"
)
_STATIC_STORAGE_ATTACHMENT_TYPES = frozenset(
    {"image/svg+xml", "text/html", "application/xhtml+xml"}
)


class _StaticStorageSecurityHeadersMiddleware:
    """Apply strict sandbox CSP, nosniff, and forced download headers on `/static/storage`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if path != "/static/storage" and not path.startswith("/static/storage/"):
            await self.app(scope, receive, send)
            return

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Content-Security-Policy"] = _STATIC_STORAGE_CSP
                raw_ct = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if raw_ct in _STATIC_STORAGE_ATTACHMENT_TYPES:
                    headers["Content-Disposition"] = "attachment"
            await send(message)

        await self.app(scope, receive, _send_with_headers)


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
    app.add_middleware(_StaticStorageSecurityHeadersMiddleware)

    raw_local_root = (settings.storage_local_root or "").strip()
    if settings.storage_provider == "local":
        local_root = Path(raw_local_root or "./data/storage").resolve()
        local_root.mkdir(parents=True, exist_ok=True)
        app.mount("/static/storage", StaticFiles(directory=str(local_root)), name="local-storage")
    elif raw_local_root:
        local_root = Path(raw_local_root).resolve()
        if local_root.is_dir():
            # Plan A read-only fallback for pre-migration `/static/storage/...` assets
            app.mount("/static/storage", StaticFiles(directory=str(local_root)), name="local-storage")

    app.include_router(api_router)
    return app


app = create_app()
