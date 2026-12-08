"""In-app notification inbox & real-time SSE stream endpoints."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import (
    normalize_stream_cursor,
    publish_user_notification_event,
    stream_user_notifications,
)
from app.core.security import bearer_scheme, decode_access_token, get_current_user
from app.models.collaboration import UserNotification
from app.models.user import User

router = APIRouter(prefix="/notifications", tags=["notifications"])


async def _count_unread(db: AsyncSession, user_id: str) -> int:
    cnt = await db.scalar(
        select(func.count())
        .select_from(UserNotification)
        .where(
            UserNotification.recipient_user_id == user_id,
            UserNotification.is_read.is_(False),
        )
    )
    return int(cnt or 0)


async def _count_unread_short_lived(request: Request, user_id: str) -> int:
    """Open and close a short-lived DB session strictly to read `unread_count` (zero idle pool hold)."""
    db_dep = request.app.dependency_overrides.get(get_db, get_db)
    gen = db_dep()
    db = await anext(gen)
    try:
        return await _count_unread(db, user_id)
    finally:
        try:
            await anext(gen)
        except StopAsyncIteration:
            pass


@router.get("/stream")
async def subscribe_notification_stream(
    request: Request,
    token: str | None = Query(default=None),
    last_event_id_query: str | None = Query(default=None, alias="last_event_id"),
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> StreamingResponse:
    """Stream real-time notification badge & inbox updates via SSE (`xread` + in-process fallback)."""
    raw_token = (credentials.credentials if credentials else None) or token
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录")
    user_id = decode_access_token(raw_token)

    db_dep = request.app.dependency_overrides.get(get_db, get_db)
    gen = db_dep()
    db = await anext(gen)
    try:
        user = await db.get(User, user_id)
        if user is None or not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或已被禁用")
        initial_unread = await _count_unread(db, user_id)
    finally:
        try:
            await anext(gen)
        except StopAsyncIteration:
            pass

    cursor = normalize_stream_cursor(last_event_id_header or last_event_id_query or "$")

    async def event_generator() -> AsyncIterator[str]:
        sync_frame = {"type": "notification.sync", "unread_count": initial_unread}
        yield f"data: {json.dumps(sync_frame, ensure_ascii=False)}\n\n"

        async for _event_id, payload in stream_user_notifications(user_id, last_event_id=cursor):
            if await request.is_disconnected():
                break
            if payload.get("type") == "keepalive":
                yield ": keepalive\n\n"
                continue
            unread_now = await _count_unread_short_lived(request, user_id)
            out_frame = {
                "type": "notification.updated",
                **payload,
                "unread_count": unread_now,
            }
            yield f"data: {json.dumps(out_frame, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/unread-count")
async def get_unread_notification_count(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    return {"unread_count": await _count_unread(db, current_user.id)}


@router.post("/read-all")
async def mark_all_notifications_read(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await db.execute(
        update(UserNotification)
        .where(
            UserNotification.recipient_user_id == current_user.id,
            UserNotification.is_read.is_(False),
        )
        .values(is_read=True, updated_at=datetime.now(UTC))
    )
    await db.commit()
    await publish_user_notification_event(
        current_user.id,
        {"type": "notification.updated", "reason": "read_all"},
    )
    return {"ok": True, "unread_count": 0}


@router.get("")
async def list_notifications(
    limit: int = Query(default=40, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    unread_count = await _count_unread(db, current_user.id)
    rows = (
        await db.scalars(
            select(UserNotification)
            .where(UserNotification.recipient_user_id == current_user.id)
            .order_by(UserNotification.created_at.desc())
            .limit(limit)
        )
    ).all()
    actor_ids = list({n.actor_user_id for n in rows if n.actor_user_id})
    actor_avatars: dict[str, str | None] = {}
    if actor_ids:
        av_rows = (
            await db.execute(select(User.id, User.avatar_url).where(User.id.in_(actor_ids)))
        ).all()
        actor_avatars = {str(uid): av for uid, av in av_rows}
    return {
        "unread_count": unread_count,
        "items": [
            {
                "id": n.id,
                "kind": n.kind,
                "title": n.title,
                "body": n.body,
                "payload": dict(n.payload or {}),
                "is_read": n.is_read,
                "actor_user_id": n.actor_user_id,
                "actor_avatar_url": actor_avatars.get(n.actor_user_id) if n.actor_user_id else None,
                "created_at": n.created_at,
            }
            for n in rows
        ],
    }


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    notif = await db.get(UserNotification, notification_id)
    if notif is None or notif.recipient_user_id != current_user.id:
        raise HTTPException(status_code=404, detail="通知不存在")

    if not notif.is_read:
        notif.is_read = True
        notif.updated_at = datetime.now(UTC)
        await db.commit()
        await publish_user_notification_event(
            current_user.id,
            {
                "type": "notification.updated",
                "reason": "read_one",
                "notification_id": notification_id,
            },
        )

    return {"ok": True, "unread_count": await _count_unread(db, current_user.id)}
