"""Read the current tasks. Apply the approval gate only inside the owned waiting transaction."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.core.pricing import HIGH_COST_APPROVAL_THRESHOLD_CNY
from app.models.canvas import CanvasNode
from app.models.task import TaskItem
from app.orchestration.approvals import _refresh_changeset_node_timestamps
from app.orchestration.session_policy import high_cost_scope, needs_generation_review, should_resume_review


async def _candidates(db: AsyncSession, run_id: str, ids: list[str], *, lock: bool = False) -> list[TaskItem]:
    stmt = (
        select(TaskItem)
        .where(TaskItem.run_id == run_id, TaskItem.id.in_(ids), TaskItem.status.in_(("pending", "ready")))
        .order_by(TaskItem.created_at, TaskItem.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    return list((await db.scalars(stmt)).all())


@dataclass(slots=True)
class ApprovalGate:
    run_id: str
    events: list[CanvasEvent] = field(default_factory=list)

    async def stage(self, db: AsyncSession, deps: AgentDeps) -> bool:
        """Re-evaluate after acquiring the run lock. No commit or publication here."""
        run_id = self.run_id
        cand_act_rows = await _candidates(db, run_id, deps.active_generation_task_ids, lock=True)
        high_cost_seed_ids, gated_ids = high_cost_scope(cand_act_rows)
        if not gated_ids:
            return False
        gated_rows = [r_act for r_act in cand_act_rows if r_act.id in gated_ids]
        gated_nids = [str(r.target_node_id) for r in gated_rows if r.target_node_id]
        gated_nodes_by_id: dict[str, CanvasNode] = {}
        if gated_nids:
            gn_rows = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == deps.canvas_id, CanvasNode.id.in_(gated_nids))
                        .order_by(CanvasNode.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            gated_nodes_by_id = {gn.id: gn for gn in gn_rows}
        parked_nodes_sse: list[CanvasNode] = []
        for gr in gated_rows:
            g_pl = dict(gr.result_payload or {})
            g_pl["awaiting_approval"] = True
            if gr.id in high_cost_seed_ids:
                g_pl["high_cost_guard"] = True
            gr.result_payload = g_pl
            if gr.status == "ready":
                gr.status = "pending"
            flag_modified(gr, "result_payload")
            if gr.target_node_id:
                gnd = gated_nodes_by_id.get(str(gr.target_node_id))
                if gnd is not None and gnd.status in ("queued", "idle"):
                    gnd.status = "needs_review"
                    parked_nodes_sse.append(gnd)
        await db.flush()
        parked_for_cs = [gnd for gnd in gated_nodes_by_id.values() if gnd.status == "needs_review"]
        if parked_for_cs and deps.changeset:
            cs_holder: dict[str, Any] = {"changeset": deps.changeset}
            _refresh_changeset_node_timestamps(cs_holder, parked_for_cs)
            deps.changeset = list(cs_holder.get("changeset") or [])
        deps.active_generation_task_ids = [tid for tid in deps.active_generation_task_ids if tid not in gated_ids]
        for gr in gated_rows:
            if gr.id not in deps.waiting_approval_task_ids:
                deps.waiting_approval_task_ids.append(gr.id)
        hc_titles = "、".join(
            f"「{gr.title}」(约 ¥{float((gr.result_payload or {}).get('estimated_cny') or 0.0):.2f})"
            for gr in gated_rows
            if gr.id in high_cost_seed_ids
        )
        hc_note = (
            f"高成本任务保护：{hc_titles} 单项预估超过 ¥{HIGH_COST_APPROVAL_THRESHOLD_CNY:.0f}，"
            "已自动转为待确认，请核对时长/模型后确认执行。"
        )
        if not str(deps.approval_plan_note or "").strip():
            deps.approval_plan_note = hc_note[:240]
        elif hc_note not in str(deps.approval_plan_note):
            deps.approval_plan_note = f"{hc_note}；{deps.approval_plan_note}"[:240]
        deps.suspend_reason = "waiting_approval"
        for pnd in parked_nodes_sse:
            self.events.append(
                CanvasEvent(
                    type="node.status",
                    canvas_id=deps.canvas_id,
                    run_id=run_id,
                    node_id=pnd.id,
                    data={"status": "needs_review", "progress": 0},
                ),
            )
        for gr in gated_rows:
            gr_pl = dict(gr.result_payload or {})
            self.events.append(
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=gr.canvas_id,
                    run_id=run_id,
                    node_id=gr.target_node_id,
                    data={
                        "task_id": gr.id,
                        "status": gr.status,
                        "progress": 0,
                        "awaiting_approval": True,
                        "high_cost_guard": bool(gr_pl.get("high_cost_guard")),
                        "estimated_cny": float(gr_pl.get("estimated_cny") or 0.0),
                    },
                ),
            )

        return True


async def plan_wait(
    deps: AgentDeps,
    *,
    resume_reason: str | None,
    perceived_node_ids_in_turn: set[str],
    turn_start_step_len: int,
    bg_terminal_at_start: set[str],
) -> None:
    db, run_id = deps.db, deps.run_id
    # When woken by `user_steer` (or `approval_rejected` with live Batch 1 tasks), only re-park
    # in `waiting_generation` if tasks are still in-flight or newly completed/failed without being
    # perceived during this turn (preventing duplicate `generation_done` double-reviews!).
    if deps.suspend_reason is None and should_resume_review(
        resume_reason, deps.active_generation_task_ids, deps.promised_review_task_ids
    ):
        bg_rows = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.run_id == run_id, TaskItem.id.in_(deps.active_generation_task_ids))
                    .execution_options(populate_existing=True)
                )
            ).all()
        )

        if needs_generation_review(
            bg_rows, perceived_node_ids_in_turn, deps.steps[turn_start_step_len:], bg_terminal_at_start
        ):
            deps.suspend_reason = "waiting_generation"
        else:
            deps.active_generation_task_ids = []
    if deps.suspend_reason is None and deps.waiting_approval_task_ids:
        live_wa_rows = await _candidates(db, run_id, deps.waiting_approval_task_ids)
        if live_wa_rows:
            deps.waiting_approval_task_ids = [r.id for r in live_wa_rows]
            deps.suspend_reason = "waiting_approval"
        else:
            deps.waiting_approval_task_ids = []
            deps.approval_plan_note = ""

    # For a turn that would otherwise finish, detect a last-minute expensive dispatch.
    # All actual waits (including this fallback) check the current rows under the run lock.
    if deps.suspend_reason is None and deps.active_generation_task_ids:
        candidates = await _candidates(db, run_id, deps.active_generation_task_ids)
        if high_cost_scope(candidates)[0]:
            deps.suspend_reason = "waiting_generation"
