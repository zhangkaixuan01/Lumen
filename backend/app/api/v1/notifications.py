"""In-app notification inbox & real-time SSE stream endpoints."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import (
    normalize_stream_cursor,
    publish_user_notification_event,
    stream_user_notifications,
)
from app.core.security import (
    bearer_scheme,
    decode_access_token_payload,
    get_current_user,
    is_token_payload_expired,
    verify_token_password_fingerprint,
)
from app.core.stream_drain import drainable_events
from app.models.canvas import Canvas
from app.models.collaboration import UserNotification
from app.models.folder import CanvasFolder
from app.models.team import Team, TeamMember
from app.models.user import User

router = APIRouter(prefix="/notifications", tags=["notifications"])

_AUTH_RECHECK_INTERVAL_SEC = 120.0
_REVOCATION_CLOCK_SKEW_SEC = 5.0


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


async def _is_notification_stream_authorized(
    db_dep: Any,
    user_id: str,
    token_payload: dict[str, Any] | None = None,
    *,
    include_unread: bool = False,
) -> tuple[bool, int | None]:
    """Short-lived check verifying the notification SSE session is still authorized (zero idle pool hold)."""
    if token_payload is not None and is_token_payload_expired(token_payload):
        return False, None
    gen = db_dep()
    try:
        db = await anext(gen)
        user = await db.get(User, user_id)
        if user is None or not user.is_active:
            return False, None
        if bool(getattr(user, "must_change_password", False)):
            return False, None
        if token_payload is not None and not verify_token_password_fingerprint(token_payload, user):
            return False, None
        unread = await _count_unread(db, user_id) if include_unread else None
        return True, unread
    finally:
        await gen.aclose()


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
        initial_unread = await _count_unread(db, user_id)
    finally:
        await gen.aclose()

    cursor = normalize_stream_cursor(last_event_id_header or last_event_id_query or "$")

    async def event_generator() -> AsyncIterator[str]:
        last_recheck = time.monotonic()
        last_rev_check_ts = connected_at
        sync_frame = {"type": "notification.sync", "unread_count": initial_unread}
        yield f"data: {json.dumps(sync_frame, ensure_ascii=False)}\n\n"

        async for event_id, payload in stream_user_notifications(user_id, last_event_id=cursor):
            if await request.is_disconnected():
                break
            if payload.get("type") == "keepalive":
                if (
                    is_token_payload_expired(token_payload)
                    or await _is_user_revocation_flagged(user_id, last_rev_check_ts)
                    or (time.monotonic() - last_recheck) >= _AUTH_RECHECK_INTERVAL_SEC
                ):
                    now_mono = time.monotonic()
                    check_started_at = time.time()
                    seen_rev_ts = await _get_user_revocation_ts(user_id)
                    checked_ok = False
                    try:
                        still_ok, _ = await _is_notification_stream_authorized(
                            db_dep,
                            user_id,
                            token_payload,
                            include_unread=False,
                        )
                        checked_ok = True
                    except Exception:
                        still_ok = True
                    if not still_ok:
                        break
                    if checked_ok:
                        last_recheck = now_mono
                        next_since = (
                            max(check_started_at, seen_rev_ts + _REVOCATION_CLOCK_SKEW_SEC + 1e-4)
                            if seen_rev_ts is not None
                            else check_started_at
                        )
                        last_rev_check_ts = max(last_rev_check_ts, next_since)
                yield ": keepalive\n\n"
                continue
            if payload.get("type") == "auth.revoked":
                now_mono = time.monotonic()
                check_started_at = time.time()
                seen_rev_ts = await _get_user_revocation_ts(user_id)
                if seen_rev_ts is None:
                    raw_ev_ts = payload.get("ts")
                    if isinstance(raw_ev_ts, (int, float)) and not isinstance(raw_ev_ts, bool):
                        seen_rev_ts = float(raw_ev_ts)
                checked_ok = False
                try:
                    still_ok, _ = await _is_notification_stream_authorized(
                        db_dep,
                        user_id,
                        token_payload,
                        include_unread=False,
                    )
                    checked_ok = True
                except Exception:
                    still_ok = True
                if not still_ok:
                    break
                if checked_ok:
                    last_recheck = now_mono
                    next_since = (
                        max(check_started_at, seen_rev_ts + _REVOCATION_CLOCK_SKEW_SEC + 1e-4)
                        if seen_rev_ts is not None
                        else check_started_at
                    )
                    last_rev_check_ts = max(last_rev_check_ts, next_since)
                continue
            now_mono = time.monotonic()
            check_started_at = time.time()
            seen_rev_ts = await _get_user_revocation_ts(user_id)
            checked_ok = False
            try:
                still_ok, unread_now = await _is_notification_stream_authorized(
                    db_dep,
                    user_id,
                    token_payload,
                    include_unread=True,
                )
                checked_ok = True
            except Exception:
                still_ok, unread_now = True, None
            if not still_ok:
                break
            if checked_ok:
                last_recheck = now_mono
                next_since = (
                    max(check_started_at, seen_rev_ts + _REVOCATION_CLOCK_SKEW_SEC + 1e-4)
                    if seen_rev_ts is not None
                    else check_started_at
                )
                last_rev_check_ts = max(last_rev_check_ts, next_since)
            out_frame: dict[str, Any] = {
                "type": "notification.updated",
                **payload,
            }
            if unread_now is not None:
                out_frame["unread_count"] = unread_now
            clean_eid = str(event_id or "").replace("\r", "").replace("\n", "").strip()
            id_prefix = f"id: {clean_eid}\n" if clean_eid else ""
            yield f"{id_prefix}data: {json.dumps(out_frame, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        drainable_events(request, event_generator()),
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


async def _annotate_pending_canvas_actions(
    db: AsyncSession,
    user_id: str,
    pending: list[dict[str, Any]],
) -> None:
    """Batch UI hints only. The resolve endpoint rechecks access and the exact folder under lock."""
    if not pending:
        return
    ids = {str(p.get("resource_id") or "") for p in pending}
    rows = await db.execute(
        select(
            Canvas.id,
            Canvas.folder_id,
            Canvas.user_id,
            CanvasFolder.user_id.label("folder_owner"),
            Team.owner_id,
        )
        .join(Team, Team.id == Canvas.team_id)
        .outerjoin(CanvasFolder, and_(CanvasFolder.id == Canvas.folder_id, CanvasFolder.team_id == Team.id))
        .where(
            Canvas.id.in_(ids),
            Canvas.space_type == "team",
            or_(
                Team.owner_id == user_id,
                Team.id.in_(select(TeamMember.team_id).where(TeamMember.user_id == user_id)),
            ),
        )
    )
    by_canvas = {row.id: row for row in rows}
    for item in pending:
        target = by_canvas.get(str(item.get("resource_id") or ""))
        item["can_resolve"] = bool(target and user_id in (target.user_id, target.folder_owner, target.owner_id))
        item["folder_changed"] = bool(target and item.get("folder_id") != target.folder_id)
        item["can_grant_folder"] = bool(
            target
            and target.folder_id
            and not item["folder_changed"]
            and user_id in (target.folder_owner, target.owner_id)
        )


@router.get("")
async def list_notifications(
    limit: int = Query(default=40, ge=1, le=200),
    before_created_at: datetime | None = Query(default=None),
    before_id: str | None = Query(default=None, min_length=1, max_length=64),
    unread_only: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if (before_created_at is None) != (before_id is None):
        raise HTTPException(status_code=400, detail="分页游标不完整")
    unread_count = await _count_unread(db, current_user.id)
    stmt = select(UserNotification).where(UserNotification.recipient_user_id == current_user.id)
    if unread_only:
        stmt = stmt.where(UserNotification.is_read.is_(False))
    if before_created_at is not None and before_id is not None:
        cursor = (
            before_created_at.astimezone(UTC) if before_created_at.tzinfo else before_created_at.replace(tzinfo=UTC)
        )
        stmt = stmt.where(
            or_(
                UserNotification.created_at < cursor,
                and_(UserNotification.created_at == cursor, UserNotification.id < before_id),
            )
        )
    rows = (
        await db.scalars(stmt.order_by(UserNotification.created_at.desc(), UserNotification.id.desc()).limit(limit + 1))
    ).all()
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = {"before_created_at": rows[-1].created_at, "before_id": rows[-1].id}

    actor_ids = list({n.actor_user_id for n in rows if n.actor_user_id})
    actor_avatars: dict[str, str | None] = {}
    if actor_ids:
        av_rows = (await db.execute(select(User.id, User.avatar_url).where(User.id.in_(actor_ids)))).all()
        actor_avatars = {str(uid): av for uid, av in av_rows}
    payloads = {n.id: dict(n.payload or {}) for n in rows}
    await _annotate_pending_canvas_actions(
        db,
        current_user.id,
        [
            payloads[n.id]
            for n in rows
            if n.kind == "edit_request"
            and payloads[n.id].get("request_status") == "pending"
            and payloads[n.id].get("resource_type") == "canvas"
        ],
    )
    return {
        "unread_count": unread_count,
        "next_cursor": next_cursor,
        "items": [
            {
                "id": n.id,
                "kind": n.kind,
                "title": n.title,
                "body": n.body,
                "payload": payloads[n.id],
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
