"""Ownership and recovery of manual jobs. Redis transports work, SQL owns the outcome."""

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.edge_rules import _is_derived_provenance_edge
from app.core.config import get_settings
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.models.task import TaskItem
from app.models.user import User
from app.orchestration.node_status_utils import reset_cancelled_node_status
from app.orchestration.upstream_text import context_line
from app.services.canvas_access import READONLY_CANVAS_DETAIL, find_accessible_node, resolve_canvas_access
from app.services.canvas_delivery import reserve_sync

logger = logging.getLogger(__name__)
MAX_POLL_RESUMES = 2
ACTIVE = ("queued", "running")
QUEUE_TTL = timedelta(minutes=15)
RETENTION = timedelta(days=7)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def output_key(node: CanvasNode) -> str:
    return output_digest(node.version, node.output or {})


def output_digest(version: int, output: dict[str, Any]) -> str:
    return digest(
        [
            version,
            *(
                output.get(k)
                for k in (
                    "asset_id",
                    "url",
                    "text",
                    "active_version_id",
                    "active_version",
                    "first_frame_url",
                    "last_frame_url",
                )
            ),
        ]
    )


def config_key(config: dict[str, Any]) -> str:
    return digest([config.get(k) for k in ("prompt", "model", "params")])


def target_key(node: CanvasNode) -> str:
    return digest([node.node_type, config_key(node.config or {}), output_key(node)])


@dataclass(frozen=True)
class InputKeys:
    sources: str
    context: str | None

    def dispatch_key(self, config: dict[str, Any]) -> str:
        settings = config_key(config)
        return digest([settings, self.context]) if self.context else settings

    def reservation_key(self, config: dict[str, Any]) -> str:
        return digest([self.sources, self.dispatch_key(config)])


async def input_key(
    db: AsyncSession,
    node: CanvasNode,
    *,
    parent_hashes: dict[str, str | None] | None = None,
) -> InputKeys:
    refs = await db.execute(
        select(CanvasEdge, CanvasNode)
        .join(CanvasNode, CanvasEdge.source_node_id == CanvasNode.id)
        .where(CanvasEdge.target_node_id == node.id, CanvasEdge.canvas_id == node.canvas_id)
        .order_by(CanvasEdge.created_at, CanvasEdge.id)
        .execution_options(populate_existing=True)
    )
    rows = refs.all()
    if parent_hashes:
        # Validate and fingerprint the exact same source snapshot.
        live = {src.id: output_key(src) for _, src in rows if src.id in parent_hashes and src.status == "done"}
        if live != parent_hashes:
            raise HTTPException(409, "前置任务或输出已变更，请核对后再生成")
    inputs = []
    context = []
    for edge, source in rows:
        if _is_derived_provenance_edge(edge):
            continue
        inputs.append((source.id, edge.edge_meta, output_key(source)))
        # Titles are also reference labels. Only text targets consume media
        # summaries and captions. Spoken audio never receives prompt context.
        include_line = node.node_type == "text" or (source.node_type == "text" and node.node_type != "audio")
        context.append((source.id, (source.title or "").strip(), context_line(source) if include_line else ""))
    return InputKeys(digest([node.node_type, output_key(node), inputs]), digest(context) if context else None)


async def locked_node(db: AsyncSession, node_id: str) -> CanvasNode | None:
    return await db.scalar(
        select(CanvasNode).where(CanvasNode.id == node_id).with_for_update().execution_options(populate_existing=True)
    )


async def active_job(db: AsyncSession, node_id: str) -> DirectJob | None:
    return await db.scalar(
        select(DirectJob)
        .where(DirectJob.node_id == node_id, DirectJob.status.in_(ACTIVE))
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def replay(db: AsyncSession, user_id: str, request_id: str, node_id: str, payload_hash: str) -> DirectJob | None:
    prior = await db.scalar(select(DirectJob).where(DirectJob.user_id == user_id, DirectJob.request_id == request_id))
    if prior and prior.node_id is None:
        raise HTTPException(409, "原生成请求对应的节点已删除，请核对后使用新请求编号")
    if prior and (prior.node_id != node_id or prior.payload_hash != payload_hash):
        raise HTTPException(409, "该请求编号已用于其他生成参数")
    return prior


async def reserve(
    db: AsyncSession,
    node_id: str,
    user_id: str,
    request_id: str | None,
    payload_hash: str,
    parents: dict[str, str],
    *,
    validated_target: str,
    busy: bool,
) -> tuple[DirectJob, bool]:
    node = await locked_node(db, node_id)
    if node is None:
        raise HTTPException(404, "节点已删除")
    request_id = request_id or generate_id("req")
    prior = await replay(db, user_id, request_id, node_id, payload_hash)
    if prior:
        return prior, False
    if (node.config or {}).get("is_group") or target_key(node) != validated_target:
        raise HTTPException(409, "生成参数或素材在校验期间发生变化，请核对后再生成")
    if (
        busy
        or (node.config or {}).get("locked")
        or node.status in ("planning", "queued", "generating")
        or await active_job(db, node_id)
        or await db.scalar(
            select(TaskItem.id)
            .where(TaskItem.target_node_id == node_id, TaskItem.status.in_(("ready", "running", "pending")))
            .limit(1)
        )
    ):
        raise HTTPException(409, "该节点已锁定或正在生成中，请勿重复提交")
    parent_hashes = {}
    if parents:
        receipts = await db.scalars(
            select(DirectJob).where(
                DirectJob.user_id == user_id, DirectJob.request_id.in_(parents.values()), DirectJob.status == "done"
            )
        )
        parent_hashes = {
            r.node_id: r.result_hash for r in receipts if r.node_id and parents.get(r.node_id) == r.request_id
        }
        if len(parent_hashes) != len(parents):
            raise HTTPException(409, "前置任务已变更，请核对后再生成")
    keys = await input_key(db, node, parent_hashes=parent_hashes)
    job = DirectJob(
        node_id=node_id,
        user_id=user_id,
        request_id=request_id,
        payload_hash=payload_hash,
        input_hash=keys.reservation_key(node.config or {}),
        status="queued",
        deadline=datetime.now(UTC) + QUEUE_TTL,
    )
    db.add(job)
    node.status = "queued"
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        prior = await replay(db, user_id, request_id, node_id, payload_hash)
        if prior:
            return prior, False
        raise HTTPException(409, "节点已有生成请求，请核对状态") from None
    return job, True


def event_owner(job_id: str | None, created_at: datetime | None) -> dict[str, str | int]:
    """Order manual events by reservation, never by delayed publication time."""
    if not job_id:
        return {}
    fields: dict[str, str | int] = {"direct_job_id": job_id}
    if created_at:
        # SQLite drops the UTC offset when reading DateTime values.
        utc = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
        fields["direct_job_created_us"] = round(utc.timestamp() * 1_000_000)
    return fields


async def claim(db: AsyncSession, job_id: str, node_id: str, user_id: str | None) -> datetime | None:
    now = datetime.now(UTC)
    result = await db.execute(
        update(DirectJob)
        .where(
            DirectJob.id == job_id,
            DirectJob.node_id == node_id,
            DirectJob.user_id == user_id,
            DirectJob.status == "queued",
            DirectJob.deadline > now,
        )
        .values(status="running", deadline=now + timedelta(seconds=get_settings().arq_job_timeout_seconds + 120))
        .returning(DirectJob.created_at)
        .execution_options(synchronize_session=False)
    )
    created_at = result.scalar_one_or_none()
    await db.commit()
    return created_at


async def check_inputs(
    db: AsyncSession, job_id: str, node_id: str, *, preparing: bool = False, expected_config: str | None = None
) -> tuple[DirectJob, InputKeys]:
    job = await db.scalar(
        select(DirectJob)
        .where(DirectJob.id == job_id, DirectJob.node_id == node_id, DirectJob.status == "running")
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise ValueError("任务已停止")
    if not await db.scalar(select(User.is_active).where(User.id == job.user_id)):
        raise ValueError("生成发起人已不可用")
    pair = await find_accessible_node(db, node_id, job.user_id, fresh=True)
    if pair is None:
        raise ValueError("Node not found")
    node, canvas = pair
    if not (await resolve_canvas_access(db, canvas, job.user_id))[0]:
        raise ValueError(READONLY_CANVAS_DETAIL)
    cfg = node.config or {}
    keys = await input_key(db, node)
    if (
        cfg.get("locked")
        or cfg.get("is_group")
        or (expected_config is not None and expected_config != keys.dispatch_key(cfg))
        or job.input_hash != (keys.reservation_key(cfg) if preparing else keys.sources)
    ):
        raise ValueError("生成参数、素材版本或引用已改变，请核对后重试")
    return job, keys


async def prepare(db: AsyncSession, job_id: str, node_id: str, config: dict[str, Any]) -> str:
    # Keep the exact inputs just validated. Re-reading them here could accept
    # a concurrent change. Check normalized settings until dispatch, then
    # allow editing the next prompt while awaiting an already paid result.
    job, keys = await check_inputs(db, job_id, node_id, preparing=True)
    job.input_hash = keys.sources
    return keys.dispatch_key(config)


async def finish(db: AsyncSession, node: CanvasNode, job_id: str) -> bool:
    # The caller already holds the node lock. Cancellation serializes on the
    # same row. Only the current owner can commit the output and its receipt.
    result = await db.execute(
        update(DirectJob)
        .where(
            DirectJob.id == job_id,
            DirectJob.node_id == node.id,
            DirectJob.status == "running",
        )
        .values(status="done", result_hash=output_key(node), poll_snapshot=None)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def terminate(
    db: AsyncSession,
    node_id: str,
    job_id: str,
    reason: str,
    *,
    cancel: bool = False,
    only_queued: bool = False,
    expired_at: datetime | None = None,
) -> str | None:
    node = await locked_node(db, node_id)
    if node is None:
        await db.rollback()
        return None
    guard = [DirectJob.id == job_id, DirectJob.node_id == node_id, DirectJob.status.in_(ACTIVE)]
    if only_queued:
        guard.append(DirectJob.status == "queued")
    if expired_at is not None:
        guard.append(DirectJob.deadline <= expired_at)
    outcome = "cancelled" if cancel else "failed"
    result = await db.execute(
        update(DirectJob)
        .where(*guard)
        .values(status=outcome, poll_snapshot=None)
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        await db.rollback()
        return None
    if node.status in ("queued", "generating"):
        node.status = reset_cancelled_node_status(node) if cancel else "failed"
        if not cancel:
            node.output = {**(node.output or {}), "error": reason[:500]}
    reserve_sync(db, node.canvas_id)
    status = node.status
    await db.commit()
    return status


async def remember_video(db: AsyncSession, job_id: str, node_id: str, snapshot: dict[str, Any]) -> None:
    """A callback may arrive after cancellation or deletion. Never restore ownership."""
    await db.execute(
        update(DirectJob)
        .where(
            DirectJob.id == job_id,
            DirectJob.node_id == node_id,
            DirectJob.status == "running",
            DirectJob.poll_snapshot.is_(None),
        )
        .values(poll_snapshot=snapshot)
    )
    await db.commit()


async def interrupt_poll(db: AsyncSession, job_id: str, node_id: str) -> bool:
    """Hand a submitted video to the sweeper on worker interruption, never on a user stop."""
    changed = await db.execute(
        update(DirectJob)
        .where(
            DirectJob.id == job_id,
            DirectJob.node_id == node_id,
            DirectJob.status == "running",
            DirectJob.poll_snapshot.is_not(None),
        )
        .values(deadline=datetime.now(UTC))
    )
    await db.commit()
    return bool(changed.rowcount)


async def _queue_poll(db: AsyncSession, job_id: str, node_id: str, now: datetime) -> bool:
    from app.core.redis import get_arq_pool

    node = await locked_node(db, node_id)
    row = await db.scalar(
        select(DirectJob)
        .where(
            DirectJob.id == job_id,
            DirectJob.node_id == node_id,
            DirectJob.status.in_(ACTIVE),
            DirectJob.deadline <= now,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    snapshot = row.poll_snapshot if row else None
    if (
        row is None
        or node is None
        or node.node_type != "video"
        or not isinstance(snapshot, dict)
        or not str(snapshot.get("task_id") or "").strip()
        or snapshot.get("provider") not in {"volcengine", "dashscope", "minimax", "kling"}
        or snapshot.get("version") != 1
        or not isinstance(snapshot.get("attempts", 0), int)
        or snapshot.get("attempts", 0) >= MAX_POLL_RESUMES
    ):
        await db.rollback()
        return False
    attempts = snapshot.get("attempts", 0) + 1
    user_id = row.user_id
    row.poll_snapshot = {**snapshot, "attempts": attempts}
    row.status = "queued"
    row.deadline = now + QUEUE_TTL
    await db.commit()
    try:
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "job_execute_node_direct",
            node_id,
            "",
            user_id=user_id,
            direct_job_id=job_id,
            poll_only=True,
            _job_id=f"{job_id}:poll:{attempts}",
        )
    except Exception:
        # Ambiguous enqueue: the queued receipt can only be claimed once.
        # Sweep it again after the deadline. It must never become a new POST.
        logger.exception("Could not confirm video poll delivery for %s", job_id)
    return True


async def _expire_unowned_polls(db: AsyncSession, now: datetime) -> None:
    """Recover a hard crash when the Redis lease expires, without waiting the full render timeout."""
    from app.core.redis import is_node_locked

    candidates = (
        await db.execute(
            select(DirectJob.id, DirectJob.node_id, DirectJob.updated_at)
            .where(
                DirectJob.status == "running",
                DirectJob.node_id.is_not(None),
                DirectJob.poll_snapshot.is_not(None),
                DirectJob.updated_at < now - timedelta(seconds=90),
                DirectJob.deadline > now,
            )
            .order_by(DirectJob.deadline)
            .limit(100)
        )
    ).all()
    if not candidates:
        return
    await db.commit()
    leases = await asyncio.gather(
        *(is_node_locked(node_id, default_on_error=True) for _, node_id, _ in candidates), return_exceptions=True
    )
    for (job_id, node_id, seen), held in zip(candidates, leases, strict=True):
        if held is not False:
            continue
        await db.execute(
            update(DirectJob)
            .where(
                DirectJob.id == job_id,
                DirectJob.node_id == node_id,
                DirectJob.status == "running",
                DirectJob.updated_at == seen,
                DirectJob.poll_snapshot.is_not(None),
            )
            .values(deadline=now)
            .execution_options(synchronize_session=False)
        )
    await db.commit()


async def recover(db: AsyncSession) -> int:
    now = datetime.now(UTC)
    await _expire_unowned_polls(db, now)
    expired = (
        await db.execute(
            select(DirectJob.node_id, DirectJob.id, DirectJob.poll_snapshot.is_not(None))
            .where(DirectJob.node_id.is_not(None), DirectJob.status.in_(ACTIVE), DirectJob.deadline <= now)
            .order_by(DirectJob.deadline)
            .limit(100)
        )
    ).all()
    count = 0
    for node_id, job_id, can_poll in expired:
        if can_poll and await _queue_poll(db, job_id, node_id, now):
            count += 1
            continue
        if await terminate(db, node_id, job_id, "生成任务中断或超时，请核对结果后再操作", expired_at=now):
            count += 1
    # Detached jobs cannot be claimed or finished. Keep their request keys
    # through the normal retention period without touching a restored node.
    await db.execute(
        update(DirectJob)
        .where(DirectJob.node_id.is_(None), DirectJob.status.in_(ACTIVE))
        .values(status="cancelled", poll_snapshot=None)
    )
    old = select(DirectJob.id).where(~DirectJob.status.in_(ACTIVE), DirectJob.updated_at < now - RETENTION).limit(500)
    await db.execute(delete(DirectJob).where(DirectJob.id.in_(old)).execution_options(synchronize_session=False))
    await db.commit()
    return count
