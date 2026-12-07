"""Distributed Redis/DB run lease, heartbeat loop, steer polling, and SSOT cost persistence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import summarize_changeset
from app.agents.context import prune_large_run_observations
from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.models.task import AgentRun, TaskItem

if TYPE_CHECKING:
    from app.orchestration.stream_throttler import DeltaStreamThrottler

MAX_WALL_CLOCK_SECONDS = 600.0  # 10 minutes (excluding waiting_generation)
USER_CONCURRENCY_LIMITS: dict[str, int] = {"video": 2, "image": 4, "audio": 4, "text": 6}
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    import app.orchestration.agent_runner as _ar

    try:
        await _ar.publish_canvas_event(canvas_id, event)
    except Exception:
        pass


@asynccontextmanager
async def _fresh_db_scope(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Yield an isolated short-lived session on PostgreSQL (MVCC + FOR UPDATE), or reuse `db` on SQLite
    to prevent single-writer file-lock deadlocks while still forcing `populate_existing=True` disk reads.
    """
    import app.orchestration.agent_runner as _ar

    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    if is_pg:
        factory = _ar.get_session_factory()
        async with factory() as sdb:
            yield sdb
    else:
        yield db


def start_lease_heartbeat_task(
    *,
    run_id: str,
    lease_owner: str,
    lease_epoch: int,
    is_pg: bool,
    stop_hb: asyncio.Event,
    lease_lost: asyncio.Event,
) -> asyncio.Task[None]:
    """Spawn background heartbeat task renewing Redis lease & PG `heartbeat_at` timestamp."""
    import app.orchestration.agent_runner as _ar

    async def _heartbeat_loop() -> None:
        while not stop_hb.is_set():
            try:
                await asyncio.wait_for(stop_hb.wait(), timeout=20.0)
            except TimeoutError:
                ok = await _ar.renew_run_lease(run_id, lease_owner, ttl_seconds=90)
                if not ok:
                    lease_lost.set()
                    return
                if is_pg:
                    try:
                        async with _ar.get_session_factory()() as hdb:
                            h_is_pg = (
                                hdb.bind is not None
                                and getattr(hdb.bind.dialect, "name", "") == "postgresql"
                            )
                            h_stmt = (
                                select(AgentRun)
                                .where(AgentRun.id == run_id)
                                .execution_options(populate_existing=True)
                            )
                            if h_is_pg:
                                h_stmt = h_stmt.with_for_update()
                            hr = await hdb.scalar(h_stmt)
                            if (
                                hr is not None
                                and int((hr.state or {}).get("lease_epoch") or 0) == lease_epoch
                            ):
                                hst = dict(hr.state or {})
                                hst["heartbeat_at"] = datetime.now(UTC).isoformat()
                                hr.state = hst
                                flag_modified(hr, "state")
                                await hdb.commit()
                    except Exception:
                        pass

    return asyncio.create_task(_heartbeat_loop())


async def drain_queued_steers(
    db: AsyncSession, run_id: str, *, is_pg: bool
) -> list[dict[str, Any]]:
    """Atomically drain any steers queued while in `planning` / `waiting_generation` / `crash_recovery`."""
    queued_steers_now: list[dict[str, Any]] = []
    async with _fresh_db_scope(db) as sdb:
        sr_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        if is_pg:
            sr_stmt = sr_stmt.with_for_update()
        sr = await sdb.scalar(sr_stmt)
        if sr is not None:
            sst = dict(sr.state or {})
            if sst.get("queued_steers"):
                queued_steers_now = list(sst.get("queued_steers") or [])
                sst["queued_steers"] = []
                sr.state = sst
                flag_modified(sr, "state")
                await sdb.commit()
    return queued_steers_now


def _build_folded_action_log(changeset: list[dict[str, Any]], steps: list[dict[str, Any]]) -> str:
    summary = summarize_changeset(changeset)
    parts: list[str] = []
    for k, label in (
        ("created", "新建"),
        ("updated", "修改"),
        ("deleted", "删除"),
        ("connected", "连线"),
        ("grouped", "分组"),
        ("layout", "排版"),
        ("generated", "生成"),
    ):
        if summary[k] > 0:
            parts.append(f"{label} {summary[k]}")
    if parts:
        return "已执行：" + " · ".join(parts)
    if steps:
        return "已执行：" + "、".join(
            dict.fromkeys(str(s.get("summary") or "") for s in steps[-4:] if s.get("summary"))
        )
    return ""


async def _recompute_task_costs_ssot(db: AsyncSession, run_id: str) -> tuple[float, float]:
    """Compute `(generation_cny, reserved_cny)` directly from `TaskItem` rows (zero drift/leaks!)."""
    rows = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.run_id == run_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    gen_cny = 0.0
    res_cny = 0.0
    for r in rows:
        pl = dict(r.result_payload or {})
        est = float(pl.get("estimated_cny") or 0.0)
        if r.status == "completed":
            gen_cny += est
        elif r.status in ("pending", "ready", "running") and not pl.get("awaiting_approval"):
            res_cny += est
    return round(gen_cny, 6), round(res_cny, 6)


async def _persist_run_state(
    run_id: str,
    deps: AgentDeps,
    *,
    messages: list[ModelMessage] | None = None,
    prune_messages: bool = False,
    lease_epoch: int | None = None,
    new_status: str | None = None,
    new_summary: str | None = None,
    throttler: DeltaStreamThrottler | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Persist mutable run state via a fresh locked DB session (never stale!).
    Returns `(still_owner, merged_state)`.
    """
    async with _fresh_db_scope(deps.db) as sdb:
        stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        if sdb.bind is not None and getattr(sdb.bind.dialect, "name", "") == "postgresql":
            stmt = stmt.with_for_update()
        fresh = await sdb.scalar(stmt)
        if fresh is None:
            return False, {}
        state = dict(fresh.state or {})
        if lease_epoch is not None and int(state.get("lease_epoch") or 0) != lease_epoch:
            return False, state

        # Recompute generation_cny & reserved_cny from TaskItems SSOT!
        gen_cny, res_cny = await _recompute_task_costs_ssot(sdb, run_id)
        deps.cost.generation_cny = gen_cny
        deps.cost.reserved_cny = res_cny

        # Merge `pending_confirmations` preserving any concurrent `/confirm` approvals/rejections!
        db_cfms = {
            str(c.get("request_id")): c
            for c in list(state.get("pending_confirmations") or [])
            if c.get("request_id")
        }
        merged_cfms: list[dict[str, Any]] = []
        seen_cfm_ids: set[str] = set()
        for c in deps.pending_confirmations:
            cid = str(c.get("request_id") or "")
            if cid and cid in db_cfms and db_cfms[cid].get("status") != "pending":
                merged_cfms.append(db_cfms[cid])
            else:
                merged_cfms.append(c)
            if cid:
                seen_cfm_ids.add(cid)
        for cid, db_c in db_cfms.items():
            if cid not in seen_cfm_ids:
                merged_cfms.append(db_c)
        deps.pending_confirmations = merged_cfms

        # Preserve any concurrent changeset entries appended by `/confirm` or `execute_generation_task`
        db_cs = list(state.get("changeset") or [])
        if len(db_cs) > len(deps.changeset):
            extra = db_cs[len(deps.changeset) :]
            deps.changeset.extend(extra)

        if prune_messages:
            state["messages_json"] = None
            state["partial_thinking"] = ""
            state["partial_text"] = ""
        else:
            if messages is not None:
                pruned = prune_large_run_observations(messages)
                state["messages_json"] = ModelMessagesTypeAdapter.dump_json(pruned).decode("utf-8")
            if throttler is not None:
                state["partial_thinking"] = throttler.accumulated_thinking[-8000:]
                state["partial_text"] = throttler.accumulated_text[-12000:]
                state["throttler_step"] = throttler.step_idx
                state["throttler_emitted"] = throttler.emitted_any_text
                state["throttler_seq"] = throttler.seq

        # Note: `queued_steers` in `state` is intentionally preserved untouched unless explicitly drained!
        state["alias_refs"] = deps.aliases.export_refs()
        state["spatial_annotations"] = deps.spatial_annotations
        state["explicit_character_ids"] = list(
            dict.fromkeys(
                str(cid).strip()
                for cid in list(getattr(deps, "explicit_character_ids", None) or [])
                if str(cid or "").strip()
            )
        )
        state["selected_node_ids"] = list(
            dict.fromkeys(
                str(sid).strip()
                for sid in list(getattr(deps, "selected_node_ids", None) or [])
                if str(sid or "").strip()
            )
        )
        state["attachments"] = [
            dict(a) for a in list(getattr(deps, "attachments", None) or []) if isinstance(a, dict)
        ]
        state["changeset"] = deps.changeset
        state["executed_tool_calls"] = deps.executed_tool_calls
        state["steps"] = deps.steps
        state["pending_confirmations"] = deps.pending_confirmations
        state["search_sources"] = deps.search_sources
        state["suggestions"] = deps.suggestions
        state["client_actions"] = deps.client_actions
        state["cost"] = deps.cost.to_dict()
        state["dispatched_generation_batches"] = deps.dispatched_generation_batches
        state["unapproved_spent_cny"] = round(
            float(getattr(deps, "unapproved_spent_cny", 0.0) or 0.0), 6
        )
        state["active_generation_task_ids"] = deps.active_generation_task_ids
        state["waiting_approval_task_ids"] = deps.waiting_approval_task_ids
        state["node_retry_counts"] = deps.node_retry_counts
        state["node_aesthetic_reroll_counts"] = dict(
            getattr(deps, "node_aesthetic_reroll_counts", {}) or {}
        )
        state["recent_op_signatures"] = list(
            getattr(deps, "recent_op_signatures", []) or []
        )[-24:]
        state["step_counter"] = deps.step_counter
        state["repeat_tool_key"] = deps.repeat_tool_key
        state["repeat_tool_count"] = deps.repeat_tool_count
        state["latest_user_text"] = (deps.latest_user_text or "")[-4000:]
        state["pending_wake_reason"] = None
        state.pop("resume_prompt", None)
        state["heartbeat_at"] = datetime.now(UTC).isoformat()

        fresh.state = state
        if new_status is not None:
            fresh.status = new_status
        if new_summary is not None:
            fresh.summary = new_summary
        flag_modified(fresh, "state")
        await sdb.commit()
        return True, state
