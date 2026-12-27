"""Load a consistent batch and apply the same dependency/selection rules at both approval gates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.session_policy import dependent_scope
from app.services.canvas_lock import begin_sqlite_canvas_write


@dataclass(slots=True)
class ApprovalScope:
    nodes: dict[str, CanvasNode]
    awaiting: list[TaskItem]
    approved: list[TaskItem]
    cancelled: list[TaskItem]
    reasons: dict[str, str]
    user_skips: list[str]
    locked_skips: list[str]
    cascaded_skips: list[str]

    def revision(self) -> tuple[Any, ...]:
        """Capture immutable DB versions before identity-map refresh under lock."""
        return (
            tuple(t.id for t in self.approved),
            tuple(self.reasons.items()),
            tuple((t.id, t.status, t.updated_at) for t in [*self.awaiting, *self.cancelled]),
            tuple((n.id, n.version, n.updated_at) for n in self.nodes.values()),
        )


async def load_scope(
    db: AsyncSession,
    run: AgentRun,
    approved_task_ids: list[str] | None,
    skipped_task_ids: list[str] | None,
    *,
    lock: bool,
) -> ApprovalScope:
    if lock:
        await begin_sqlite_canvas_write(db, run.canvas_id)
        locked = await db.scalar(
            select(AgentRun).where(AgentRun.id == run.id).with_for_update().execution_options(populate_existing=True)
        )
        if locked is None or locked.status != "waiting_approval":
            raise ValueError("审批状态已变化，请刷新后重新核对")
    stmt = (
        select(TaskItem)
        .where(TaskItem.run_id == run.id, TaskItem.status.in_(("pending", "ready", "failed", "cancelled")))
        .order_by(TaskItem.created_at, TaskItem.id)
        .execution_options(populate_existing=True)
    )
    tasks = list((await db.scalars(stmt.with_for_update() if lock else stmt)).all())
    ids = {t.target_node_id for t in tasks if t.target_node_id and t.status in ("pending", "ready")}
    nodes: dict[str, CanvasNode] = {}
    if ids:
        node_stmt = (
            select(CanvasNode)
            .where(CanvasNode.canvas_id == run.canvas_id, CanvasNode.id.in_(ids))
            .order_by(CanvasNode.id)
            .execution_options(populate_existing=True)
        )
        nodes = {n.id: n for n in await db.scalars(node_stmt.with_for_update() if lock else node_stmt)}
    return resolve_scope(tasks, nodes, approved_task_ids, skipped_task_ids)


def resolve_scope(
    all_run_tasks: list[TaskItem],
    nodes_by_id: dict[str, CanvasNode],
    approved_task_ids: list[str] | None,
    skipped_task_ids: list[str] | None,
) -> ApprovalScope:
    all_pending = [t for t in all_run_tasks if t.status in ("pending", "ready")]
    upstream_terminal_bad_ids = {t.id for t in all_run_tasks if t.status in ("failed", "cancelled")}
    approval_tasks = [
        pt for pt in all_pending if pt.status == "pending" and bool((pt.result_payload or {}).get("awaiting_approval"))
    ]

    explicit_skip_set = {str(tid).strip() for tid in (skipped_task_ids or []) if str(tid or "").strip()}
    explicit_approve_set = (
        {str(tid).strip() for tid in approved_task_ids if str(tid or "").strip()}
        if approved_task_ids is not None
        else None
    )

    skipped_set: set[str] = set()
    user_skipped_titles: list[str] = []
    locked_skipped_titles: list[str] = []
    cascaded_skipped_titles: list[str] = []
    skip_reasons: dict[str, str] = {}

    for pt in all_pending:
        nd = nodes_by_id.get(pt.target_node_id or "")
        lbl = (nd.title if nd is not None and nd.title else pt.title) or pt.id
        if nd is not None and bool((nd.config or {}).get("locked")):
            skipped_set.add(pt.id)
            locked_skipped_titles.append(lbl)
            skip_reasons[pt.id] = "节点已上锁，自动跳过生成"
        elif pt.id in explicit_skip_set or (
            explicit_approve_set is not None
            and bool((pt.result_payload or {}).get("awaiting_approval"))
            and pt.id not in explicit_approve_set
        ):
            skipped_set.add(pt.id)
            user_skipped_titles.append(lbl)
            skip_reasons[pt.id] = "已按审批勾选跳过本项生成"

    bad_dep_ids = dependent_scope(all_pending, skipped_set | upstream_terminal_bad_ids)
    for pt in all_pending:
        if pt.id in bad_dep_ids and pt.id not in skipped_set:
            skipped_set.add(pt.id)
            nd = nodes_by_id.get(pt.target_node_id or "")
            cascaded_skipped_titles.append((nd.title if nd is not None and nd.title else pt.title) or pt.id)
            if any(dep in upstream_terminal_bad_ids for dep in pt.depends_on or []):
                skip_reasons[pt.id] = "前置依赖任务已失败或取消，自动级联取消"
            else:
                skip_reasons[pt.id] = "前置依赖任务已跳过，自动级联取消"

    to_approve = [pt for pt in approval_tasks if pt.id not in skipped_set]
    to_cancel = [pt for pt in all_pending if pt.id in skipped_set]

    return ApprovalScope(
        nodes_by_id,
        approval_tasks,
        to_approve,
        to_cancel,
        skip_reasons,
        user_skipped_titles,
        locked_skipped_titles,
        cascaded_skipped_titles,
    )
