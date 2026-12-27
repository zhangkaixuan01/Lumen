"""Lightweight recovery probes and fenced resumption of already accepted videos."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_readonly_tx
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem


@dataclass(frozen=True, slots=True)
class TaskProbe:
    id: str
    status: str
    depends_on: list[str]
    awaiting_approval: bool
    updated_at: datetime


async def task_probes(db: AsyncSession, run_ids: list[str]) -> dict[str, list[TaskProbe]]:
    grouped: dict[str, list[TaskProbe]] = defaultdict(list)
    rows = await db.execute(
        select(
            TaskItem.run_id,
            TaskItem.id,
            TaskItem.status,
            TaskItem.depends_on,
            TaskItem.result_payload["awaiting_approval"].as_boolean(),
            TaskItem.updated_at,
        )
        .where(TaskItem.run_id.in_(run_ids))
        .order_by(TaskItem.run_id, TaskItem.id)
    )
    for rid, tid, status, deps, awaiting, updated_at in rows:
        grouped[rid].append(TaskProbe(tid, status, deps or [], bool(awaiting), updated_at))
    return grouped


async def waiting_batches(
    db: AsyncSession, *, page_size: int = 128
) -> AsyncIterator[tuple[str, str, bool, set[str], list[TaskProbe]]]:
    """Use keyset pages so a long sweep neither fetches message histories nor holds a cursor over commits."""
    cursor = ""
    while True:
        runs = (
            await db.execute(
                select(
                    AgentRun.id,
                    AgentRun.canvas_id,
                    AgentRun.state["queued_steers"],
                    AgentRun.state["active_generation_task_ids"],
                )
                .where(AgentRun.status == "waiting_generation", AgentRun.id > cursor)
                .order_by(AgentRun.id)
                .limit(page_size)
            )
        ).all()
        if not runs:
            break
        cursor = runs[-1][0]
        tasks = await task_probes(db, [rid for rid, *_ in runs])
        await release_readonly_tx(db)
        for rid, cid, steers, active in runs:
            yield rid, cid, bool(steers), set(active or ()), tasks.get(rid, [])
        if len(runs) < page_size:
            break


def polling_payload(payload: dict[str, Any], *, max_retries: int) -> dict[str, Any] | None:
    """A worker crash and a transient error spend the same retry allowance."""
    vendor_id = str(payload.get("provider_task_id") or "").strip()
    model = str(payload.get("model_spec") or "").strip()
    provider = str(payload.get("provider_key") or "").strip()
    try:
        retries = int(payload.get("transient_retries") or 0)
    except (ValueError, TypeError, OverflowError):
        return None
    if not vendor_id or not model or not provider or not 0 <= retries < max_retries:
        return None
    if ":" in model and model.split(":", 1)[0] != provider:
        return None
    snapshot = payload.get("_video_poll_snapshot")
    if snapshot is not None and (
        not isinstance(snapshot, dict)
        or snapshot.get("task_id") != vendor_id
        or snapshot.get("provider") != provider
        or not snapshot.get("model_id")
        or model != f"{provider}:{snapshot['model_id']}"
    ):
        return None
    if payload.get("force_abandoned") or payload.get("awaiting_approval"):
        return None
    stage = "服务已恢复，正在续查原视频任务"
    return {**payload, "transient_retries": retries + 1, "stage": stage, "status_message": stage}


async def stage_video_poll(
    db: AsyncSession,
    run_id: str,
    task_id: str,
    node_id: str,
    cutoff: datetime,
    *,
    max_retries: int,
    cancelled: bool,
) -> bool:
    """Caller checked expired worker lock and cancellation markers. Recheck live SQL owners."""
    status = await db.scalar(select(AgentRun.status).where(AgentRun.id == run_id).with_for_update())
    if status is None or status == "failed":
        return False
    task = await db.scalar(
        select(TaskItem)
        .where(
            TaskItem.id == task_id,
            TaskItem.run_id == run_id,
            TaskItem.target_node_id == node_id,
            TaskItem.status == "running",
            TaskItem.updated_at < cutoff,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        return False
    payload = polling_payload(task.result_payload or {}, max_retries=max_retries)
    if not payload or ((cancelled or status == "cancelled") and not payload.get("stop_after_land")):
        return False
    node = await db.scalar(
        select(CanvasNode)
        .where(CanvasNode.id == node_id, CanvasNode.canvas_id == task.canvas_id, CanvasNode.node_type == "video")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if node is None or node.status not in ("queued", "generating", "failed"):
        return False
    task.status = "ready"
    task.error_message = None
    task.result_payload = payload
    node.status = "queued"
    return True
