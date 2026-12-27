"""Keep provisional object-store writes scoped to one generation until SQL owns them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.canvas import CanvasNode
from app.storage.base import StorageProvider, cleanup_orphan_storage_keys

logger = logging.getLogger(__name__)


@dataclass
class GenerationUploads:
    store: StorageProvider
    cancelled: Callable[[], Awaitable[bool]]
    keys: set[str] = field(default_factory=set)
    committing: bool = False
    committed: bool = False

    async def cleanup(self, db: AsyncSession, node_id: str) -> None:
        if self.committed or not self.keys:
            return
        if self.committing:
            # COMMIT can land even if its acknowledgment gets lost. A fresh
            # connection waits for the previous writer to release the node.
            # The asset and all sidecars (poster, layers) share one transaction.
            try:
                async with asyncio.timeout(8), AsyncSession(bind=db.bind) as observer:
                    await observer.scalar(select(CanvasNode.id).where(CanvasNode.id == node_id).with_for_update())
                    if await observer.scalar(
                        select(Asset.id)
                        .where(Asset.storage_provider == self.store.name, Asset.object_key.in_(self.keys))
                        .limit(1)
                    ):
                        return
            except Exception:
                logger.exception("Unable to prove rollback for %s, preserving generated assets", node_id)
                return
        await cleanup_orphan_storage_keys(self.store, self.keys)


# Layer fan-out tasks share the same journal. Only newly allocated generation
# keys are added; existing input media and historical versions never enter it.
current_uploads: ContextVar[GenerationUploads | None] = ContextVar("current_uploads", default=None)


async def check_download_active(store: StorageProvider) -> None:
    current = current_uploads.get()
    if current and current.store is store and await current.cancelled():
        from app.orchestration.direct_dispatch import ExecutionCancelledError

        raise ExecutionCancelledError("任务已取消，停止下载生成结果")
