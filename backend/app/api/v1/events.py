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
from app.core.stream_drain import drainable_events
from app.models.canvas import Canvas
from app.models.user import User
from app.services.timeline_state import is_personal_timeline_job

router = APIRouter(prefix="/canvases", tags=["events"])

_ACCESS_RECHECK_INTERVAL_SEC = 120.0
_REVOCATION_POLL_INTERVAL_SEC = 5.0
_REVOCATION_CLOCK_SKEW_SEC = 5.0
_EPHEMERAL_SSE_EVENT_TYPES = frozenset(
    {
        "reception.thinking.delta",
        "reception.message.delta",
        "collab.presence",
        "collab.spotlight",
    }
)


async def _is_user_revocation_flagged(user_id: str, since_ts: float) -> bool:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "is_user_revocation_flagged", None)
        if fn is not None:
            return bool(await fn(user_id, since_ts))
    except Exception:
        pass
    return False


async def _get_user_revocation_ts(user_id: str) -> float | None:
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "get_user_revocation_ts", None)
        if fn is not None:
            val = await fn(user_id)
            return float(val) if val is not None else None
    except Exception:
        pass
    return None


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
        if token_payload is not None and not verify_token_password_fingerprint(token_payload, user):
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

    connected_at = time.time()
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
        await get_accessible_canvas(db, canvas_id, user.id, not_found_detail="Canvas not found")
    finally:
        await gen.aclose()

    cursor = normalize_stream_cursor(last_event_id_header or last_event_id_query or "$")

    async def event_generator() -> AsyncIterator[str]:
        last_recheck = time.monotonic()
        last_rev_poll: float | None = None
        last_rev_check_ts = connected_at
        last_recheck_error: float | None = None

        async def _recheck_and_maybe_revoke() -> str | None:
            nonlocal last_recheck, last_rev_poll, last_rev_check_ts, last_recheck_error
            now_mono = time.monotonic()
            last_rev_poll = now_mono
            check_started_at = time.time()
            seen_rev_ts = await _get_user_revocation_ts(user_id)
            try:
                still_ok = await _has_live_canvas_access(db_dep, canvas_id, user_id, token_payload=token_payload)
            except Exception:
                last_recheck_error = time.monotonic()
                return None
            last_recheck_error = None
            last_recheck = now_mono
            if not still_ok:
                revoke_payload = {
                    "type": "canvas.access.revoked",
                    "canvas_id": canvas_id,
                    "data": {"user_id": user_id, "reason": "access_revoked"},
                }
                data_str = json.dumps(revoke_payload, ensure_ascii=False)
                return f"event: canvas.access.revoked\ndata: {data_str}\n\n"
            next_since = (
                max(check_started_at, seen_rev_ts + _REVOCATION_CLOCK_SKEW_SEC + 1e-4)
                if seen_rev_ts is not None
                else check_started_at
            )
            last_rev_check_ts = max(last_rev_check_ts, next_since)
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
                now_mono = time.monotonic()
                last_rev_poll = now_mono
                token_expired = is_token_payload_expired(token_payload)
                can_recheck_db = (
                    last_recheck_error is None or (now_mono - last_recheck_error) >= _REVOCATION_POLL_INTERVAL_SEC
                )
                if token_expired or (
                    can_recheck_db
                    and (
                        (now_mono - last_recheck) >= _ACCESS_RECHECK_INTERVAL_SEC
                        or await _is_user_revocation_flagged(user_id, last_rev_check_ts)
                    )
                ):
                    revoked_frame = await _recheck_and_maybe_revoke()
                    if revoked_frame is not None:
                        yield revoked_frame
                        break
                yield ": heartbeat\n\n"
                continue
            if ptype == "canvas.access.revoked":
                if _is_access_revoked_for_user(payload.get("data"), user_id):
                    # Verify live DB access before honoring `canvas.access.revoked` so historical
                    # 24h stream replays never kick re-invited / re-authorized users (P2-11).
                    try:
                        still_ok = await _has_live_canvas_access(
                            db_dep, canvas_id, user_id, token_payload=token_payload
                        )
                    except Exception:
                        still_ok = False
                    if still_ok:
                        continue
                    data_str = json.dumps(payload, ensure_ascii=False)
                    clean_eid = str(event_id or "").replace("\r", "").replace("\n", "").strip()
                    if clean_eid:
                        yield f"id: {clean_eid}\nevent: {ptype}\ndata: {data_str}\n\n"
                    else:
                        yield f"event: {ptype}\ndata: {data_str}\n\n"
                    break
                continue
            now_mono = time.monotonic()
            token_expired = is_token_payload_expired(token_payload)
            can_recheck_db = (
                last_recheck_error is None or (now_mono - last_recheck_error) >= _REVOCATION_POLL_INTERVAL_SEC
            )
            should_recheck = token_expired or (
                can_recheck_db and (now_mono - last_recheck) >= _ACCESS_RECHECK_INTERVAL_SEC
            )
            if (
                not should_recheck
                and can_recheck_db
                and (last_rev_poll is None or (now_mono - last_rev_poll) >= _REVOCATION_POLL_INTERVAL_SEC)
            ):
                last_rev_poll = now_mono
                should_recheck = await _is_user_revocation_flagged(user_id, last_rev_check_ts)
            if should_recheck:
                revoked_frame = await _recheck_and_maybe_revoke()
                if revoked_frame is not None:
                    yield revoked_frame
                    break
            if ptype == "timeline.render_progress":
                data = payload.get("data")
                if not isinstance(data, dict) or (is_personal_timeline_job(data) and data.get("user_id") != user_id):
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
            if ptype == "notification.created":
                ev_data = payload.get("data") or {}
                if (
                    isinstance(ev_data, dict)
                    and ev_data.get("recipient_user_id")
                    and ev_data.get("recipient_user_id") != user_id
                ):
                    continue
            if ptype in (
                "agent.confirm.request",
                "agent.confirm.resolved",
                "agent.confirm.updated",
            ):
                ev_data = payload.get("data") or {}
                if isinstance(ev_data, dict):
                    explicit_req_uid = str(ev_data.get("requester_user_id") or "").strip() or None
                    ev_kind = str(ev_data.get("kind") or "delete_nodes").strip().lower()
                    if explicit_req_uid is not None and explicit_req_uid != user_id:
                        continue
                    if (
                        ev_kind in ("delete_assets", "delete_templates", "mcp_tool_call")
                        and explicit_req_uid != user_id
                    ):
                        continue
            if ptype in ("library.assets.updated", "library.templates.updated"):
                ev_data = payload.get("data") or {}
                if isinstance(ev_data, dict):
                    ev_space = str(ev_data.get("space_type") or "").strip().lower()
                    ev_req_uid = str(ev_data.get("requester_user_id") or "").strip() or None
                    if ev_space == "personal" and ev_req_uid is not None and ev_req_uid != user_id:
                        continue
            data_str = json.dumps(payload, ensure_ascii=False)
            clean_eid = str(event_id or "").replace("\r", "").replace("\n", "").strip()
            if clean_eid and ptype not in _EPHEMERAL_SSE_EVENT_TYPES:
                yield f"id: {clean_eid}\nevent: {ptype or 'message'}\ndata: {data_str}\n\n"
            else:
                yield f"event: {ptype or 'message'}\ndata: {data_str}\n\n"

    return StreamingResponse(
        drainable_events(request, event_generator()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
