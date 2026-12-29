"""Durable waits. Generation publishes the interim answer before releasing the
lease. Approval checks queued instructions before showing the confirmation card.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic_ai.messages import ModelMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.core.redis import get_arq_pool
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message
from app.orchestration.approvals import requires_high_cost_approval
from app.orchestration.lease import _fresh_db_scope, _safe_publish
from app.orchestration.session_completion import _persist_run_state, _set_run_status_clean, _thread_still_exists
from app.orchestration.session_context import _sanitize_reply_with_entity_links
from app.orchestration.session_progress import ApprovalGate
from app.orchestration.session_steer import replace_approval_if_steered
from app.orchestration.stream_throttler import DeltaStreamThrottler
from app.orchestration.task_executor import _try_wake_run_if_ready


async def current_wait_status(db: AsyncSession, run_id: str, lease_epoch: int) -> str:
    async with _fresh_db_scope(db) as sdb:
        result = (
            await sdb.execute(
                select(AgentRun.status, AgentRun.state["lease_epoch"].as_integer()).where(AgentRun.id == run_id)
            )
        ).first()
    if result is None or result[1] != lease_epoch:
        return "lease_superseded"
    return str(result[0])


@dataclass(kw_only=True, slots=True)
class SessionWait:
    run: AgentRun
    deps: AgentDeps
    lease_epoch: int
    lease_lost: asyncio.Event
    release: Callable[[], Awaitable[None]]
    messages: list[ModelMessage]
    throttler: DeltaStreamThrottler
    extra_state: dict[str, Any]
    requester: str | None
    woke_generation: bool = False

    async def _save(self, status: str, reply: Message | None = None) -> bool:
        gate = ApprovalGate(self.run.id) if self.deps.active_generation_task_ids else None
        self.deps.suspend_reason = status

        def make_interim(locked: AgentRun, _completed: dict[str, int]) -> Message | None:
            if locked.status != "waiting_generation" or reply is None or locked.thread_id != reply.thread_id:
                return None
            # Only consume the partial reply if the final quote allows the generation wait.
            locked.state.update(suggestions=[], partial_text="", partial_thinking="", throttler_emitted=False)
            return reply

        owned, _ = await _persist_run_state(
            self.run.id,
            self.deps,
            messages=self.messages,
            lease_epoch=self.lease_epoch,
            new_status=status,
            throttler=self.throttler,
            extra_state=self.extra_state,
            lease_lost=self.lease_lost,
            approval_gate=gate,
            make_reply=make_interim if reply else None,
        )
        if not owned:
            return False
        _set_run_status_clean(self.run, self.deps.suspend_reason)
        if gate:
            for event in gate.events:
                await _safe_publish(event.canvas_id, event)
        return True

    async def generation(self, raw_reply: str, resume_reason: str | None) -> str:
        deps, run, throttler = self.deps, self.run, self.throttler
        db, run_id, req_uid, lease_epoch = deps.db, run.id, self.requester, self.lease_epoch
        is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
        pending_interim_clean = ""
        pending_interim_links: list[dict[str, Any]] = []
        pending_interim_steps: list[dict[str, Any]] = []
        pending_interim_suggestions: list[str] = []
        pending_interim_client_actions: list[dict[str, Any]] = []
        if (
            resume_reason in ("user_steer", "approval_rejected")
            and run.thread_id
            and await _thread_still_exists(db, run.thread_id)
        ):
            raw_interim = raw_reply.strip()
            clean_interim, interim_links = _sanitize_reply_with_entity_links(raw_interim, deps.aliases)
            if clean_interim:
                pending_interim_clean = clean_interim
                pending_interim_links = interim_links
                pending_interim_steps = list(deps.steps)
                pending_interim_suggestions = list(deps.suggestions)
                pending_interim_client_actions = list(deps.client_actions)

        interim_msg = None
        if pending_interim_clean and run.thread_id:
            interim_msg = Message(
                thread_id=run.thread_id,
                sender_role="assistant",
                content=pending_interim_clean,
                metadata_json={
                    "run_id": run.id,
                    "interim_steer_reply": True,
                    "model": deps.agent_model,
                    "steps": pending_interim_steps,
                    "suggestions": pending_interim_suggestions,
                    "client_actions": pending_interim_client_actions,
                    "entity_links": pending_interim_links,
                },
            )
        if not await self._save("waiting_generation", reply=interim_msg):
            return "lease_superseded"
        if deps.suspend_reason == "waiting_approval":
            return await self._after_approval()
        if interim_msg is not None and interim_msg.id:
            deps.suggestions = []
            throttler.accumulated_text = ""
            throttler.accumulated_thinking = ""
            throttler.emitted_any_text = False
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="reception.message.done",
                    canvas_id=run.canvas_id,
                    run_id=run.id,
                    thread_id=run.thread_id,
                    data={
                        "id": interim_msg.id,
                        "run_id": run.id,
                        "requester_user_id": deps.requester_user_id,
                        "reply": pending_interim_clean,
                        "entity_links": pending_interim_links,
                        "interim": True,
                        "is_error": False,
                        "steps": pending_interim_steps,
                        "suggestions": pending_interim_suggestions,
                        "client_actions": pending_interim_client_actions,
                    },
                ),
            )

        await self.release()
        status = await current_wait_status(db, run_id, lease_epoch)
        if status != "waiting_generation":
            return status
        t_rows = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.run_id == run_id, TaskItem.id.in_(deps.active_generation_task_ids or ["__none__"]))
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        pending_rows = [t for t in t_rows if t.status in ("pending", "ready", "running")]
        if pending_rows:
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="run.waiting_generation",
                    canvas_id=run.canvas_id,
                    run_id=run_id,
                    thread_id=run.thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": run.thread_id,
                        "requester_user_id": req_uid,
                        "pending_task_ids": [t.id for t in pending_rows],
                        "titles": [t.title for t in pending_rows],
                    },
                ),
            )
        # Re-check DB steers AFTER releasing lease so steers arrived before/during commit->release wake!
        woke_steer = False
        async with _fresh_db_scope(db) as sdb:
            wg_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
            if is_pg:
                wg_stmt = wg_stmt.with_for_update()
            wg_run = await sdb.scalar(wg_stmt)
            if wg_run is None or int((wg_run.state or {}).get("lease_epoch") or 0) != lease_epoch:
                return "lease_superseded"
            if wg_run.status != "waiting_generation":
                return str(wg_run.status)
            if (wg_run.state or {}).get("queued_steers"):
                wg_st = dict(wg_run.state or {})
                wg_st["pending_wake_reason"] = "user_steer"
                wg_st["heartbeat_at"] = datetime.now(UTC).isoformat()
                wg_run.status = "running"
                wg_run.state = wg_st
                flag_modified(wg_run, "state")
                await sdb.commit()
                woke_steer = True
        if woke_steer:
            _set_run_status_clean(run, "running")
            try:
                pool = await get_arq_pool()
                await pool.enqueue_job("job_run_reception", run_id, req_uid, "user_steer", expected_epoch=lease_epoch)
            except Exception:
                pass

            return "running"
        # The last task can finish between the wait commit and lease release.
        self.woke_generation = await _try_wake_run_if_ready(run_id, expected_epoch=lease_epoch)
        if self.woke_generation:
            _set_run_status_clean(run, "running")
            return "running"
        return await current_wait_status(db, run_id, lease_epoch)

    async def approval(self) -> str:
        if not await self._save("waiting_approval"):
            return "lease_superseded"
        return await self._after_approval()

    async def _after_approval(self) -> str:
        deps, run, req_uid = self.deps, self.run, self.requester
        db, run_id = deps.db, run.id
        await self.release()
        status = await replace_approval_if_steered(db, run, self.lease_epoch, req_uid)
        if status != "waiting_approval":
            return status
        a_rows = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.run_id == run_id, TaskItem.id.in_(deps.waiting_approval_task_ids or ["__none__"]))
                    .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        approval_rows = [
            t
            for t in a_rows
            if t.status in ("pending", "ready") and bool((t.result_payload or {}).get("awaiting_approval"))
        ] or [t for t in a_rows if t.status in ("pending", "ready")]
        if approval_rows:
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="run.waiting_approval",
                    canvas_id=run.canvas_id,
                    run_id=run_id,
                    thread_id=run.thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": run.thread_id,
                        "status": "waiting_approval",
                        "requester_user_id": req_uid,
                        "pending_task_ids": [t.id for t in approval_rows],
                        "pending_titles": [t.title for t in approval_rows],
                        "waiting_titles": [t.title for t in approval_rows],
                        "approval_plan_note": str(getattr(deps, "approval_plan_note", "") or ""),
                        "high_cost_warning": any(
                            requires_high_cost_approval((t.result_payload or {}).get("estimated_cny"))
                            for t in approval_rows
                        ),
                        "estimated_cny": round(
                            sum(float((t.result_payload or {}).get("estimated_cny") or 0.0) for t in approval_rows),
                            4,
                        ),
                        "tasks": [
                            {
                                "id": t.id,
                                "run_id": t.run_id,
                                "thread_id": (t.result_payload or {}).get("thread_id") or run.thread_id,
                                "title": t.title,
                                "target_node_id": t.target_node_id,
                                "status": t.status,
                                "estimated_cny": float((t.result_payload or {}).get("estimated_cny") or 0.0),
                                "high_cost_warning": requires_high_cost_approval(
                                    (t.result_payload or {}).get("estimated_cny")
                                ),
                                "modality": (t.result_payload or {}).get("modality")
                                or (t.assigned_agent or "").removesuffix("_agent")
                                or None,
                                "model_spec": (t.result_payload or {}).get("model_spec"),
                                "params": (
                                    (t.result_payload or {}).get("params")
                                    if isinstance((t.result_payload or {}).get("params"), dict)
                                    else None
                                ),
                                "depends_on": list(t.depends_on or []),
                                "awaiting_approval": bool((t.result_payload or {}).get("awaiting_approval")),
                            }
                            for t in approval_rows
                        ],
                    },
                ),
            )

        return "waiting_approval"
