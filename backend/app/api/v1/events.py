"""Single-channel Canvas Server-Sent Events (SSE) endpoint backed by Redis Streams.

IMPORTANT: Auth & Canvas lookup run inside a short-lived DB session that closes *before*
`StreamingResponse` starts, so connected SSE browser tabs hold ZERO PostgreSQL connections.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials

from app.api.deps import get_accessible_canvas
from app.core.database import get_db
from app.core.redis import normalize_stream_cursor, stream_canvas_events
from app.core.security import bearer_scheme, decode_access_token
from app.models.user import User

router = APIRouter(prefix="/canvases", tags=["events"])


@router.get("/{canvas_id}/events")
async def subscribe_canvas_events(
    canvas_id: str,
    request: Request,
    last_event_id_query: str | None = Query(default=None, alias="last_event_id"),
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
    token_query: str | None = Query(default=None, alias="token"),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> StreamingResponse:
    """Stream all Reception messages, Task updates, and Canvas patches with reconnect replay."""
    raw_token = (credentials.credentials if credentials else None) or token_query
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
        await get_accessible_canvas(
            db, canvas_id, user.id, not_found_detail="Canvas not found"
        )
    finally:
        try:
            await anext(gen)
        except StopAsyncIteration:
            pass

    cursor = normalize_stream_cursor(last_event_id_header or last_event_id_query or "$")

    async def event_generator() -> AsyncIterator[str]:
        async for event_id, payload in stream_canvas_events(canvas_id, last_event_id=cursor):
            if await request.is_disconnected():
                break
            ptype = payload.get("type")
            if ptype == "noop":
                continue
            if ptype == "heartbeat":
                yield ": heartbeat\n\n"
                continue
            if ptype == "memory.saved":
                ev_data = payload.get("data") or {}
                if (
                    isinstance(ev_data, dict)
                    and ev_data.get("scope") == "user"
                    and ev_data.get("user_id")
                    and ev_data.get("user_id") != user_id
                ):
                    continue
            if ptype == "canvas.access.revoked":
                ev_data = payload.get("data") or {}
                if isinstance(ev_data, dict) and ev_data.get("user_id") == user_id:
                    data_str = json.dumps(payload, ensure_ascii=False)
                    yield f"id: {event_id}\nevent: {ptype}\ndata: {data_str}\n\n"
                    break
                continue
            if ptype == "notification.created":
                ev_data = payload.get("data") or {}
                if (
                    isinstance(ev_data, dict)
                    and ev_data.get("recipient_user_id")
                    and ev_data.get("recipient_user_id") != user_id
                ):
                    continue
            data_str = json.dumps(payload, ensure_ascii=False)
            yield f"id: {event_id}\nevent: {ptype or 'message'}\ndata: {data_str}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
