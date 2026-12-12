"""Single-channel Canvas Server-Sent Events (SSE) endpoint backed by Redis Streams.

IMPORTANT: Auth & Canvas lookup run inside a short-lived DB session that closes *before*
`StreamingResponse` starts, so connected SSE browser tabs hold ZERO PostgreSQL connections.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials

from app.api.deps import get_accessible_canvas, has_canvas_access
from app.core.database import get_db
from app.core.redis import normalize_stream_cursor, stream_canvas_events
from app.core.security import (
    bearer_scheme,
    decode_access_token_payload,
    is_token_payload_expired,
    verify_token_password_fingerprint,
)
from app.models.canvas import Canvas
from app.models.user import User

router = APIRouter(prefix="/canvases", tags=["events"])

_ACCESS_RECHECK_INTERVAL_SEC = 30.0


async def _has_live_canvas_access(
    db_dep: Any,
    canvas_id: str,
    user_id: str,
    token_payload: dict[str, Any] | None = None,
) -> bool:
    """Short-lived read check verifying `user_id` still has active access to `canvas_id`."""
    if token_payload is not None and is_token_payload_expired(token_payload):
        return False
    gen = db_dep()
    try:
        db = await anext(gen)
        user = await db.get(User, user_id)
        if user is None or not user.is_active:
            return False
        if bool(getattr(user, "must_change_password", False)):
            return False
        if token_payload is not None and not verify_token_password_fingerprint(
            token_payload, user
        ):
            return False
        canvas = await db.get(Canvas, canvas_id)
        return await has_canvas_access(db, canvas, user_id)
    finally:
        await gen.aclose()


def _is_access_revoked_for_user(ev_data: Any, user_id: str) -> bool:
    if not isinstance(ev_data, dict):
        return False
    target_uid = ev_data.get("user_id") or ev_data.get("revoked_user_id")
    target_uids = ev_data.get("revoked_user_ids")
    if target_uid == user_id or (isinstance(target_uids, list) and user_id in target_uids):
        return True
    if bool(ev_data.get("revoke_all")):
        except_uid = ev_data.get("except_user_id")
        except_uids = ev_data.get("except_user_ids")
        if except_uid and user_id == except_uid:
            return False
        if isinstance(except_uids, list) and user_id in except_uids:
            return False
        return True
    return False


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
    token_payload = decode_access_token_payload(raw_token)
    user_id = str(token_payload["sub"])

    db_dep = request.app.dependency_overrides.get(get_db, get_db)
    gen = db_dep()
    try:
        db = await anext(gen)
        user = await db.get(User, user_id)
        if user is None or not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或已被禁用")
        if not verify_token_password_fingerprint(token_payload, user):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="密码已变更或登录已失效，请重新登录",
            )
        if bool(getattr(user, "must_change_password", False)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="首次登录请先修改默认密码后再继续使用",
                headers={"X-Lumen-Error-Code": "PASSWORD_CHANGE_REQUIRED"},
            )
        await get_accessible_canvas(
            db, canvas_id, user.id, not_found_detail="Canvas not found"
        )
    finally:
        await gen.aclose()

    cursor = normalize_stream_cursor(last_event_id_header or last_event_id_query or "$")

    async def event_generator() -> AsyncIterator[str]:
        last_recheck = time.monotonic()

        async def _recheck_and_maybe_revoke() -> str | None:
            nonlocal last_recheck
            last_recheck = time.monotonic()
            try:
                still_ok = await _has_live_canvas_access(
                    db_dep, canvas_id, user_id, token_payload=token_payload
                )
            except Exception:
                return None
            if not still_ok:
                revoke_payload = {
                    "type": "canvas.access.revoked",
                    "canvas_id": canvas_id,
                    "data": {"user_id": user_id, "reason": "access_revoked"},
                }
                data_str = json.dumps(revoke_payload, ensure_ascii=False)
                return f"event: canvas.access.revoked\ndata: {data_str}\n\n"
            return None

        # Flush SSE response headers immediately so fetch()/EventSource clients and proxies
        # complete handshake without waiting up to 15s for the first heartbeat or event.
        yield ": connected\n\n"

        async for event_id, payload in stream_canvas_events(canvas_id, last_event_id=cursor):
            if await request.is_disconnected():
                break
            ptype = payload.get("type")
            if ptype == "noop":
                continue
            if ptype == "heartbeat":
                if (
                    is_token_payload_expired(token_payload)
                    or (time.monotonic() - last_recheck) >= _ACCESS_RECHECK_INTERVAL_SEC
                ):
                    revoked_frame = await _recheck_and_maybe_revoke()
                    if revoked_frame is not None:
                        yield revoked_frame
                        break
                yield ": heartbeat\n\n"
                continue
            if ptype == "canvas.access.revoked":
                if _is_access_revoked_for_user(payload.get("data"), user_id):
                    data_str = json.dumps(payload, ensure_ascii=False)
                    yield f"id: {event_id}\nevent: {ptype}\ndata: {data_str}\n\n"
                    break
                continue
            if (
                is_token_payload_expired(token_payload)
                or (time.monotonic() - last_recheck) >= _ACCESS_RECHECK_INTERVAL_SEC
            ):
                revoked_frame = await _recheck_and_maybe_revoke()
                if revoked_frame is not None:
                    yield revoked_frame
                    break
            if ptype == "memory.saved":
                ev_data = payload.get("data") or {}
                if (
                    isinstance(ev_data, dict)
                    and ev_data.get("scope") == "user"
                    and ev_data.get("user_id")
                    and ev_data.get("user_id") != user_id
                ):
                    continue
            if ptype == "notification.created":
                ev_data = payload.get("data") or {}
                if (
                    isinstance(ev_data, dict)
                    and ev_data.get("recipient_user_id")
                    and ev_data.get("recipient_user_id") != user_id
                ):
                    continue
            if ptype in ("agent.confirm.request", "agent.confirm.resolved"):
                ev_data = payload.get("data") or {}
                if isinstance(ev_data, dict):
                    explicit_req_uid = (
                        str(ev_data.get("requester_user_id") or "").strip() or None
                    )
                    ev_kind = str(ev_data.get("kind") or "delete_nodes").strip().lower()
                    if explicit_req_uid is not None and explicit_req_uid != user_id:
                        continue
                    if (
                        ev_kind in ("delete_assets", "delete_templates")
                        and explicit_req_uid != user_id
                    ):
                        continue
            if ptype in ("library.assets.updated", "library.templates.updated"):
                ev_data = payload.get("data") or {}
                if isinstance(ev_data, dict):
                    ev_space = str(ev_data.get("space_type") or "").strip().lower()
                    ev_req_uid = (
                        str(ev_data.get("requester_user_id") or "").strip() or None
                    )
                    if (
                        ev_space == "personal"
                        and ev_req_uid is not None
                        and ev_req_uid != user_id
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
