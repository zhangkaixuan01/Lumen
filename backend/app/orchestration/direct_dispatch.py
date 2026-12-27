"""One dispatch per attempt. A video can be sent before its task ID is known."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_readonly_tx
from app.models.canvas import CanvasNode
from app.providers import ModelRegistry
from app.providers._async_utils import submission_guard
from app.providers.base import ProgressCallback
from app.services.usage_audit import AuditHandle, resume_audit_by_vendor_task
from app.storage import StorageProvider


@dataclass
class GenerationAttempt:
    """One worker attempt, independent of graceful-stop eligibility for async jobs."""

    started: bool = False
    received: bool = False
    video_quote: dict[str, Any] | None = None

    @contextlib.contextmanager
    def dispatch(self):
        self.started = True
        yield
        self.received = True


class ExecutionCancelledError(RuntimeError):
    """Raised when an agent run/task was cancelled or reverted while generation was in-flight."""


class NodeLockBusyError(RuntimeError):
    """Raised when another worker already holds the execution lock for a node."""


class NodeLockLostError(RuntimeError):
    """Raised when a node's execution lock expired or was lost mid-generation."""


class DispatchGuard(Protocol):
    async def __call__(self, *, allow_graceful_resume: bool = False) -> None: ...


@dataclass(frozen=True, slots=True)
class GenerationIO:
    """Live dependencies for lookups and storage. Candidate outputs are staged separately."""

    db: AsyncSession
    node: CanvasNode
    models: ModelRegistry
    storage: StorageProvider
    persist: Callable[..., Awaitable[dict[str, Any]]]


@dataclass(slots=True, kw_only=True)
class Dispatch:
    attempt: GenerationAttempt
    guard: DispatchGuard
    progress: ProgressCallback
    cancelled: Callable[[], Awaitable[bool]]
    begin_audit: Callable[..., Awaitable[AuditHandle]]
    # Eligibility for stop_after_land is separate from the retry policy.
    dispatched: bool = False

    async def before_enroll(self) -> None:
        await self.guard()
        # Enrollment is itself a paid POST. On an ambiguous failure the task
        # executor must not retry it as though only local preparation had run.
        self.attempt.started = True

    @contextlib.asynccontextmanager
    async def audit(
        self, db: AsyncSession, *, resume_id: str | None = None, **details: Any
    ) -> AsyncIterator[AuditHandle]:
        await release_readonly_tx(db)
        await self.guard(allow_graceful_resume=bool(resume_id))
        if resume_id:
            handle = await resume_audit_by_vendor_task(vendor_task_id=resume_id, **details)
        else:
            handle = await self.begin_audit(**details)
        try:
            # The audit insert/lookup can wait for a connection. Recheck at
            # the last suspension point before sending the provider request.
            await self.guard(allow_graceful_resume=bool(resume_id))
            yield handle
        except BaseException as exc:
            # finish is idempotent if conversion already reported detailed usage.
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await handle.finish(
                    status="cancelled"
                    if isinstance(exc, (ExecutionCancelledError, asyncio.CancelledError))
                    else "failed",
                    error=exc,
                    **(
                        {"parent_vendor_task_id": details["parent_vendor_task_id"]}
                        if "parent_vendor_task_id" in details
                        else {}
                    ),
                )
            raise

    @contextlib.contextmanager
    def submit(self, audit: AuditHandle, *, wait_for_task_id: bool = False, poll_only: bool = False):
        async def reject_creation() -> None:
            raise ValueError("续查已有视频时禁止创建新任务")

        self.dispatched = not wait_for_task_id
        token = submission_guard.set(reject_creation if poll_only else self.guard)
        try:
            with audit.bind(), self.attempt.dispatch():
                yield
        finally:
            submission_guard.reset(token)
        self.dispatched = True
