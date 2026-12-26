"""A commit without its corresponding stream updates must leave a durable resync request."""

import logging

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import CanvasSyncRequest

logger = logging.getLogger(__name__)


def reserve_sync(db: AsyncSession, canvas_id: str) -> CanvasSyncRequest:
    pending = CanvasSyncRequest(canvas_id=canvas_id)
    db.add(pending)
    return pending


async def acknowledge_sync(db: AsyncSession, pending: CanvasSyncRequest) -> None:
    # Publishers can already be in a new transaction. Do not commit or roll back their work.
    try:
        async with AsyncSession(bind=db.bind) as ack:
            await ack.execute(delete(CanvasSyncRequest).where(CanvasSyncRequest.id == pending.id))
            await ack.commit()
    except Exception:
        logger.exception("Stream acknowledgement failed, retaining canvas resync request")
