"""Collect collaboration side effects per SQLAlchemy transaction, including SAVEPOINTs.

Session events only change in-memory state. The outer owner explicitly awaits
delivery after commit, without doing network I/O inside synchronous callbacks.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

_KEY = "_collaboration_effects"
Checkpoint = tuple[int | None, str | None]


@dataclass
class _Batch:
    cancellations: list[tuple[str, str]] = field(default_factory=list)
    revocations: list[tuple[str, str]] = field(default_factory=list)
    notifications: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    cleanups: list[tuple[str, list[Checkpoint]]] = field(default_factory=list)

    def extend(self, child: _Batch) -> None:
        self.cancellations.extend(child.cancellations)
        self.revocations.extend(child.revocations)
        self.notifications.extend(child.notifications)
        self.cleanups.extend(child.cleanups)


@dataclass
class _Outbox:
    pending: dict[SessionTransaction, _Batch] = field(default_factory=dict)
    ready: list[_Batch] = field(default_factory=list)

    def committed(self, session: Session) -> None:
        tx = session.get_nested_transaction() or session.get_transaction()
        if tx is None or (batch := self.pending.pop(tx, None)) is None:
            return
        if tx.parent is None:
            self.ready.append(batch)
        else:
            self.pending.setdefault(tx.parent, _Batch()).extend(batch)

    def ended(self, _session: Session, tx: SessionTransaction) -> None:
        # A rollback or close receives no after_commit. Discard only its own work.
        self.pending.pop(tx, None)


def _pending(db: AsyncSession) -> _Batch:
    session = db.sync_session
    outbox = session.info.get(_KEY)
    if outbox is None:
        outbox = _Outbox()
        event.listen(session, "after_commit", outbox.committed)
        event.listen(session, "after_transaction_end", outbox.ended)
        session.info[_KEY] = outbox
    tx = session.get_nested_transaction() or session.get_transaction() or session.begin()
    return outbox.pending.setdefault(tx, _Batch())


def queue_cancellation(db: AsyncSession, kind: Literal["run", "task"], key: str) -> None:
    if key:
        _pending(db).cancellations.append((kind, key))


def queue_user_revocation(db: AsyncSession, user_id: str, reason: str) -> None:
    if user_id:
        _pending(db).revocations.append((str(user_id), str(reason or "access_changed")))


def queue_user_notification_event(db: AsyncSession, user_id: str, payload: dict[str, Any]) -> None:
    if user_id and isinstance(payload, dict):
        _pending(db).notifications.append((str(user_id), dict(payload)))


def queue_run_checkpoint_cleanup(db: AsyncSession, run_id: str, targets: list[Checkpoint]) -> None:
    if run_id and targets:
        _pending(db).cleanups.append((str(run_id), list(targets)))


async def flush_pending_user_revocations(db: AsyncSession) -> None:
    """Drain committed batches once. An open transaction cannot release its own events."""
    outbox = db.info.get(_KEY)
    if outbox is None:
        return
    batches, outbox.ready = outbox.ready, []
    for batch in batches:
        await _deliver(batch)


async def _deliver(batch: _Batch) -> None:
    from app.core import redis

    for kind, key in dict.fromkeys(batch.cancellations):
        try:
            if kind == "run":
                await redis.set_run_cancelled(key)
            else:
                await redis.set_task_cancelled(key)
        except Exception:
            pass
    for uid, reason in dict.fromkeys(batch.revocations):
        try:
            await redis.publish_user_revocation(uid, reason)
        except Exception:
            pass

    seen: set[tuple[str, str]] = set()
    for uid, payload in batch.notifications:
        try:
            token = uid, json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
            if token not in seen:
                seen.add(token)
                await redis.publish_user_notification_event(uid, payload)
        except Exception:
            pass

    merged: dict[str, list[Checkpoint]] = {}
    for rid, targets in batch.cleanups:
        bucket = merged.setdefault(rid, [])
        for target in targets:
            if target not in bucket:
                bucket.append(target)
    for rid, targets in merged.items():
        try:
            from app.orchestration.lease import cleanup_run_messages_checkpoints

            await cleanup_run_messages_checkpoints(rid, targets)
        except Exception:
            pass
