"""Lumen FastAPI application entry point."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.v1.router import api_router
from app.core.client_ip import current_client_ip_var, extract_client_ip_from_headers
from app.core.config import get_settings
from app.core.database import close_db, ensure_default_admin_user, init_db_tables
from app.core.installation import DEPLOYED, InstallationError
from app.core.redis import close_redis
from app.core.runtime_identity import start_runtime
from app.core.stream_drain import watch_drain_file
from app.providers import get_model_registry
from app.providers.registry import close_cached_registries
from app.storage import get_storage_provider
from app.storage.local import resolve_local_storage_root
from app.storage.preflight import require_cloud_storage

logger = logging.getLogger(__name__)


def _omit_stream_query(record: logging.LogRecord) -> bool:
    """Speech and both SSE routes accept query tokens, including on rejected requests."""

    def safe_target(value):
        if isinstance(value, str) and value.startswith("/api/v1/") and "?" in value:
            path = value.partition("?")[0]
            if path.rstrip("/").endswith(("/stream", "/events")):
                return path
        return value

    # Uvicorn records WebSocket handshakes in uvicorn.error even without access logs.
    if isinstance(record.args, tuple):
        record.args = tuple(safe_target(arg) for arg in record.args)
    return True


_STATIC_STORAGE_CSP = (
    "sandbox; default-src 'none'; img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; style-src 'none'; script-src 'none'"
)
_STATIC_STORAGE_ATTACHMENT_TYPES = frozenset({"image/svg+xml", "text/html", "application/xhtml+xml"})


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


class _ClientIPContextMiddleware:
    """Populate `current_client_ip_var` safely on every HTTP/WebSocket request for audit logging."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        peer_host = client[0] if client and len(client) >= 1 else None
        raw_headers: dict[str, str] = {}
        for k, v in scope.get("headers") or ():
            name = k.decode("latin1").lower()
            val = v.decode("latin1")
            if name == "x-forwarded-for" and name in raw_headers:
                raw_headers[name] = f"{raw_headers[name]}, {val}"
            else:
                raw_headers[name] = val
        ip = extract_client_ip_from_headers(peer_host, raw_headers)
        token = current_client_ip_var.set(ip)
        try:
            await self.app(scope, receive, send)
        finally:
            current_client_ip_var.reset(token)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.app_env in DEPLOYED:
        require_cloud_storage(settings)
    if settings.app_env in ("development", "dev", "local"):
        try:
            await init_db_tables()
        except InstallationError:
            raise
        except Exception:
            raise InstallationError("Cannot initialize database. Check DATABASE_URL, access and migrations.") from None
    if settings.app_env != "test":
        try:
            await ensure_default_admin_user()
        except InstallationError:
            raise
        except Exception:
            raise InstallationError(
                "Cannot verify the user database. Check DATABASE_URL, access and migrations."
            ) from None
        try:
            from app.evals.spec_registry import ensure_current_agent_spec_version

            await ensure_current_agent_spec_version()
        except Exception as exc:
            logger.warning("ensure_current_agent_spec_version failed: %s", exc, exc_info=True)
        try:
            from app.evals.dataset_loader import sync_git_eval_cases

            await sync_git_eval_cases()
        except Exception as exc:
            logger.warning("sync_git_eval_cases failed: %s", exc, exc_info=True)
    # Warm up pluggable storage & model registries on startup so misconfiguration fails fast
    get_storage_provider()
    get_model_registry()
    async with watch_drain_file(app):
        heartbeat = start_runtime("api", settings)
        app.state.runtime_id = heartbeat.id if heartbeat else None
        try:
            yield
        finally:
            app.state.runtime_id = None
            if heartbeat:
                await heartbeat.close()
    with contextlib.suppress(Exception):
        from app.services.usage_audit import drain_pending_audit_tasks

        await drain_pending_audit_tasks(timeout_sec=5.0)
    with contextlib.suppress(Exception):
        await close_cached_registries()
    with contextlib.suppress(Exception):
        await get_model_registry().aclose()
    with contextlib.suppress(Exception):
        storage_provider = get_storage_provider()
        aclose_fn = getattr(storage_provider, "aclose", None)
        if callable(aclose_fn):
            await aclose_fn()
    with contextlib.suppress(Exception):
        from app.storage.base import aclose_shared_mirror_http_client

        await aclose_shared_mirror_http_client()
    await close_redis()
    await close_db()


def create_app() -> FastAPI:
    for name in ("uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).addFilter(_omit_stream_query)
    settings = get_settings()
    app = FastAPI(
        title=f"{settings.app_name} API",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Lumen-Error-Code", "Content-Disposition", "X-Audit-Export-Truncated", "X-Frame-Seconds"],
    )
    app.add_middleware(_StaticStorageSecurityHeadersMiddleware)
    app.add_middleware(_ClientIPContextMiddleware)

    raw_local_root = (settings.storage_local_root or "").strip()
    if settings.storage_provider == "local":
        local_root = resolve_local_storage_root(raw_local_root or "./data/storage")
        local_root.mkdir(parents=True, exist_ok=True)
        app.mount("/static/storage", StaticFiles(directory=str(local_root)), name="local-storage")
    elif raw_local_root:
        local_root = resolve_local_storage_root(raw_local_root)
        if local_root.is_dir():
            # Plan A read-only fallback for pre-migration `/static/storage/...` assets
            app.mount("/static/storage", StaticFiles(directory=str(local_root)), name="local-storage")

    app.include_router(api_router)
    return app


app = create_app()
