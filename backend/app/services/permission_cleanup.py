"""Update permission rows and queue notifications in the caller transaction."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.models.collaboration import (
    EditPermissionGrant,
    EditPermissionRequest,
    UserNotification,
)
from app.services.canvas_access import invalidate_perm_cache
from app.services.post_commit import queue_user_notification_event, queue_user_revocation


async def mark_request_notifications_resolved(
    db: AsyncSession,
    request_ids: set[str],
    *,
    request_status: str,
    resolved_scope: str | None = None,
) -> None:
    """Mark matching `edit_request` notifications read & resolved across all manager recipients."""
    req_id_list = [str(rid) for rid in request_ids if rid]
    if not req_id_list:
        return
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    req_id_expr = (
        UserNotification.payload.op("->>")("request_id")
        if is_pg
        else func.json_extract(UserNotification.payload, "$.request_id")
    )
    notifs: list[UserNotification] = []
    for idx in range(0, len(req_id_list), 500):
        chunk = req_id_list[idx : idx + 500]
        batch = (
            await db.scalars(
                select(UserNotification).where(
                    UserNotification.kind == "edit_request",
                    req_id_expr.in_(chunk),
                )
            )
        ).all()
        notifs.extend(batch)
    now_utc = datetime.now(UTC)
    affected_recipients: set[str] = set()
    for n in notifs:
        pl = dict(n.payload or {})
        if str(pl.get("request_id") or "") in request_ids:
            pl["request_status"] = request_status
            if resolved_scope is not None:
                pl["resolved_scope"] = resolved_scope
            n.payload = pl
            n.is_read = True
            n.updated_at = now_utc
            flag_modified(n, "payload")
            if n.recipient_user_id:
                affected_recipients.add(n.recipient_user_id)

    invalidate_perm_cache(db)
    if affected_recipients:
        notif_reason = f"request_{request_status}" if request_status else "request_resolved"
        for uid in affected_recipients:
            queue_user_notification_event(
                db,
                str(uid),
                {"type": "notification.updated", "reason": notif_reason},
            )


async def cleanup_resource_permissions(
    db: AsyncSession,
    *,
    canvas_ids: Sequence[str] = (),
    folder_ids: Sequence[str] = (),
) -> None:
    """Delete grants/requests and resolve pending manager notifications for deleted or relocated resources."""
    cids = [c for c in set(canvas_ids) if c]
    fids = [f for f in set(folder_ids) if f]
    if not cids and not fids:
        return

    grant_clauses = []
    req_clauses = []
    if cids:
        grant_clauses.append(
            and_(
                EditPermissionGrant.resource_type == "canvas",
                EditPermissionGrant.resource_id.in_(cids),
            )
        )
        req_clauses.append(
            and_(
                EditPermissionRequest.resource_type == "canvas",
                EditPermissionRequest.resource_id.in_(cids),
            )
        )
    if fids:
        grant_clauses.append(
            and_(
                EditPermissionGrant.resource_type == "folder",
                EditPermissionGrant.resource_id.in_(fids),
            )
        )
        req_clauses.append(
            and_(
                EditPermissionRequest.resource_type == "folder",
                EditPermissionRequest.resource_id.in_(fids),
            )
        )

    revoked_grantees = list(
        (await db.scalars(select(EditPermissionGrant.grantee_user_id).distinct().where(or_(*grant_clauses)))).all()
    )
    await db.execute(delete(EditPermissionGrant).where(or_(*grant_clauses)))
    invalidate_perm_cache(db)

    pending_req_ids = set(
        (
            await db.scalars(
                select(EditPermissionRequest.id).where(
                    EditPermissionRequest.status == "pending",
                    or_(*req_clauses),
                )
            )
        ).all()
    )
    if pending_req_ids:
        await mark_request_notifications_resolved(
            db,
            pending_req_ids,
            request_status="rejected",
        )

    await db.execute(delete(EditPermissionRequest).where(or_(*req_clauses)))
    for uid in revoked_grantees:
        if uid:
            queue_user_revocation(db, str(uid), "permission_revoked")
