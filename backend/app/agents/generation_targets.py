"""Recheck Agent targets in a short transaction after media preflight."""

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import CanvasNode
from app.models.direct_job import DirectJob
from app.models.task import TaskItem
from app.services.canvas_lock import begin_sqlite_canvas_write

BUSY_TARGET_STATUSES = ("generating", "queued", "planning", "needs_review")
TargetSnapshot = tuple[str, str, int, dict[str, Any]]


def generation_snapshot(node: CanvasNode) -> TargetSnapshot:
    return node.node_type, node.status, node.version, copy.deepcopy(node.config or {})


async def lock_generation_targets(db: AsyncSession, canvas_id: str, expected: dict[str, TargetSnapshot]) -> None:
    """Match direct-job locking. A busy or changed target invalidates the entire prepared batch."""
    ids = list(expected)
    await begin_sqlite_canvas_write(db, canvas_id)
    rows = await db.scalars(
        select(CanvasNode)
        .where(CanvasNode.canvas_id == canvas_id, CanvasNode.id.in_(ids))
        .order_by(CanvasNode.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    nodes = {node.id: node for node in rows}
    if nodes.keys() != expected.keys() or any(
        node.status in BUSY_TARGET_STATUSES or generation_snapshot(node) != expected[node.id] for node in nodes.values()
    ):
        raise ValueError("目标节点已变更或正在排队、等待确认，请刷新画布后重新核对")
    occupied = await db.scalar(
        select(TaskItem.id)
        .where(TaskItem.target_node_id.in_(ids), TaskItem.status.in_(("pending", "ready", "running")))
        .limit(1)
    )
    if occupied or await db.scalar(
        select(DirectJob.id).where(DirectJob.node_id.in_(ids), DirectJob.status.in_(("queued", "running"))).limit(1)
    ):
        raise ValueError("目标节点已有待确认或正在执行的任务，请等待完成或先取消原任务")
