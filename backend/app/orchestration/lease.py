"""Distributed Redis/DB run lease, heartbeat loop, steer polling, and SSOT cost persistence."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ToolReturnPart
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import summarize_changeset
from app.agents.context import prune_large_run_observations
from app.agents.deps import AgentDeps, RunCostTracker
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.redis import delete_run_messages_checkpoint, save_run_messages_checkpoint
from app.models.task import AgentRun
from app.orchestration.generation_outcomes import generation_summary, outcome_labels
from app.services.run_costs import refresh_run_cost

if TYPE_CHECKING:
    from app.models.thread import Message
    from app.orchestration.session_meter import PendingMeter
    from app.orchestration.session_progress import ApprovalGate
    from app.orchestration.stream_throttler import DeltaStreamThrottler

MAX_WALL_CLOCK_SECONDS = 600.0  # 10 minutes (excluding waiting_generation)
USER_CONCURRENCY_LIMITS: dict[str, int] = {"video": 2, "image": 4, "audio": 4, "text": 6}
PROVIDER_USER_CONCURRENCY_LIMITS: dict[str, int] = {"kling": 2}
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})


def resolve_user_concurrency_limit(node_type: str, provider_key: str = "default") -> int:
    """Resolve effective per-user concurrency cap by modality and vendor (`kling` -> 2)."""
    pk = str(provider_key or "").strip().lower()
    if pk in PROVIDER_USER_CONCURRENCY_LIMITS:
        return PROVIDER_USER_CONCURRENCY_LIMITS[pk]
    return USER_CONCURRENCY_LIMITS.get(str(node_type or "").strip().lower(), 4)


logger = logging.getLogger(__name__)


def pop_run_messages_checkpoint_meta(
    state: dict[str, Any],
) -> list[tuple[int | None, str | None]]:
    """Clear inline/checkpoint message fields and return deduplicated Redis targets to delete.

    MUST be called before incrementing/mutating `state["lease_epoch"]` so the active epoch
    checkpoint key is included in the returned cleanup targets.
    """
    raw_prev_cp_epoch = state.get("messages_checkpoint_epoch")
    prev_cp_epoch = (
        raw_prev_cp_epoch if isinstance(raw_prev_cp_epoch, int) and not isinstance(raw_prev_cp_epoch, bool) else None
    )
    raw_prev_cp_token = state.get("messages_checkpoint_token")
    prev_cp_token = (
        raw_prev_cp_token.strip() if isinstance(raw_prev_cp_token, str) and raw_prev_cp_token.strip() else None
    )
    raw_cur_lease_epoch = state.get("lease_epoch")
    cur_lease_epoch = (
        raw_cur_lease_epoch
        if isinstance(raw_cur_lease_epoch, int) and not isinstance(raw_cur_lease_epoch, bool)
        else None
    )

    state["messages_json"] = None
    state["partial_thinking"] = ""
    state["partial_text"] = ""
    state["throttler_thinking_sec"] = 0.0
    state["messages_checkpoint_in_redis"] = False
    state.pop("messages_checkpoint_epoch", None)
    state.pop("messages_checkpoint_token", None)

    candidates: list[tuple[int | None, str | None]] = []
    if prev_cp_epoch is not None or prev_cp_token is not None:
        candidates.append((prev_cp_epoch, prev_cp_token))
    if cur_lease_epoch is not None:
        candidates.append((cur_lease_epoch, None))
    candidates.append((None, None))

    targets: list[tuple[int | None, str | None]] = []
    seen: set[tuple[int | None, str | None]] = set()
    for pair in candidates:
        if pair not in seen:
            seen.add(pair)
            targets.append(pair)
    return targets


async def cleanup_run_messages_checkpoints(
    run_id: str,
    targets: list[tuple[int | None, str | None]],
) -> None:
    """Best-effort post-commit deletion of Redis run-message checkpoints."""
    seen: set[tuple[int | None, str | None]] = set()
    for ep, tok in targets:
        pair = (ep, tok)
        if pair in seen:
            continue
        seen.add(pair)
        try:
            await delete_run_messages_checkpoint(run_id, epoch=ep, token=tok)
        except Exception as exc:
            logger.debug(
                "Failed to delete run messages checkpoint run_id=%s epoch=%s token=%s: %s",
                run_id,
                ep,
                tok,
                exc,
            )


def _coerce_lease_epoch(deps: Any) -> int | None:
    """Safely coerce `deps.lease_epoch` (`int | str | None`) into an integer fencing token."""
    raw = getattr(deps, "lease_epoch", None)
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None


def _build_canvas_event(
    *,
    type: str,
    canvas_id: str,
    run_id: str | None = None,
    thread_id: str | None = None,
    node_id: str | None = None,
    data: dict[str, Any] | None = None,
) -> CanvasEvent:
    """Build a CanvasEvent defensively so newly introduced event types never raise before events.py syncs."""
    try:
        return CanvasEvent(
            type=type,  # type: ignore[arg-type]
            canvas_id=canvas_id,
            run_id=run_id,
            thread_id=thread_id,
            node_id=node_id,
            data=data or {},
        )
    except Exception:
        return CanvasEvent.model_construct(
            type=type,  # type: ignore[arg-type]
            canvas_id=canvas_id,
            run_id=run_id,
            thread_id=thread_id,
            node_id=node_id,
            data=data or {},
            timestamp=datetime.now(UTC),
        )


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
        await release_readonly_tx(db)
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
                ok = False
                for attempt in range(2):
                    try:
                        ok = await _ar.renew_run_lease(run_id, lease_owner, ttl_seconds=90)
                    except Exception:
                        ok = False
                    if ok or stop_hb.is_set():
                        break
                    if attempt == 0:
                        try:
                            await asyncio.wait_for(stop_hb.wait(), timeout=1.5)
                            return
                        except TimeoutError:
                            pass
                if stop_hb.is_set():
                    return
                if not ok:
                    lease_lost.set()
                    return
                if is_pg:
                    try:
                        async with _ar.get_session_factory()() as hdb:
                            h_is_pg = hdb.bind is not None and getattr(hdb.bind.dialect, "name", "") == "postgresql"
                            h_stmt = (
                                select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
                            )
                            if h_is_pg:
                                h_stmt = h_stmt.with_for_update()
                            hr = await hdb.scalar(h_stmt)
                            if hr is not None and int((hr.state or {}).get("lease_epoch") or 0) == lease_epoch:
                                hst = dict(hr.state or {})
                                hst["heartbeat_at"] = datetime.now(UTC).isoformat()
                                hr.state = hst
                                flag_modified(hr, "state")
                                await hdb.commit()
                    except Exception:
                        pass

    return asyncio.create_task(_heartbeat_loop())


async def drain_queued_steers(
    db: AsyncSession,
    run_id: str,
    *,
    is_pg: bool,
    lease_epoch: int | None = None,
) -> list[dict[str, Any]]:
    """Atomically drain any steers queued while in `planning` / `waiting_generation` / `crash_recovery`.

    Preserves drained steers in `state["in_flight_steers"]` until `_persist_run_state` commits the first
    checkpoint so a worker crash before Step 1 never drops user steers.
    Enforces terminal-status and optional `lease_epoch` fencing under `FOR UPDATE` so a stale zombie
    worker can never steal steers intended for a newer epoch or terminal run.
    """
    queued_steers_now: list[dict[str, Any]] = []
    canvas_id: str | None = None
    thread_id: str | None = None
    async with _fresh_db_scope(db) as sdb:
        if is_pg:
            try:
                probe_row = (
                    await sdb.execute(
                        select(
                            AgentRun.status,
                            AgentRun.state["queued_steers"],
                            AgentRun.state["in_flight_steers"],
                        ).where(AgentRun.id == run_id)
                    )
                ).first()
                if (
                    probe_row is None
                    or probe_row[0] in TERMINAL_RUN_STATUSES
                    or (not probe_row[1] and not probe_row[2])
                ):
                    return []
            except Exception:
                await sdb.rollback()
        sr_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        if is_pg:
            sr_stmt = sr_stmt.with_for_update()
        sr = await sdb.scalar(sr_stmt)
        if sr is None or sr.status in TERMINAL_RUN_STATUSES:
            if sdb is not db and sdb.in_transaction():
                await sdb.rollback()
            return []
        sst = dict(sr.state or {})
        if lease_epoch is not None and int(sst.get("lease_epoch") or 0) != lease_epoch:
            if sdb is not db and sdb.in_transaction():
                await sdb.rollback()
            return []
        if sst.get("in_flight_steers") or sst.get("queued_steers"):
            from app.agents.steer_state import claim_steers

            queued_steers_now = claim_steers(sst, recover=True)
            canvas_id = sr.canvas_id
            thread_id = sr.thread_id
            if sst != sr.state:
                sr.state = sst
                flag_modified(sr, "state")
                await sdb.commit()
    if queued_steers_now and canvas_id:
        msg_ids = [str(s["message_id"]) for s in queued_steers_now if isinstance(s, dict) and s.get("message_id")]
        await _safe_publish(
            canvas_id,
            _build_canvas_event(
                type="run.steer.consumed",
                canvas_id=canvas_id,
                run_id=run_id,
                thread_id=thread_id,
                data={
                    "run_id": run_id,
                    "thread_id": thread_id,
                    "message_ids": msg_ids,
                },
            ),
        )
    return queued_steers_now


def _build_folded_action_log(
    changeset: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    pending_confirmations: list[dict[str, Any]] | None = None,
    outcomes: dict[str, int] | None = None,
) -> str:
    summary = summarize_changeset(changeset)
    parts: list[str] = []
    for k, label in (
        ("created", "新建"),
        ("updated", "修改"),
        ("moved", "移动"),
        ("deleted", "删除"),
        ("connected", "连线"),
        ("grouped", "分组"),
        ("layout", "排版"),
        ("generated", "生成请求"),
    ):
        if summary[k] > 0 and not (k == "generated" and outcomes):
            parts.append(f"{label} {summary[k]}")
    if outcomes:
        parts.extend(outcome_labels(outcomes))

    resolved_mcp_entries: list[str] = []
    resolved_mcp_titles: set[str] = set()
    has_unresolved_mcp = False
    for c in list(pending_confirmations or []):
        if not isinstance(c, dict) or c.get("kind") != "mcp_tool_call":
            continue
        st = str(c.get("status") or "").strip().lower()
        c_name = str(c.get("connector_name") or c.get("connector_slug") or "MCP").strip()
        t_name = str(c.get("tool_name") or "").strip()
        t_desc = f"{c_name} · {t_name}" if t_name else c_name
        if st in ("pending", "executing"):
            has_unresolved_mcp = True
        elif st == "approved":
            resolved_mcp_titles.add(t_desc)
            clean_prev = re.sub(r"[\r\n\t]+", " ", str(c.get("result_preview") or "")).strip()
            media_urls = [str(u) for u in list(c.get("media_urls") or []) if str(u or "").strip()]
            prev_clause = f" (外部返回不可信摘要: {clean_prev})" if clean_prev else ""
            media_sfx = f"（已转存媒体: {', '.join(media_urls)}）" if media_urls else ""
            resolved_mcp_entries.append(f"用户已确认执行外部连接器「{t_desc}」{prev_clause}{media_sfx}")
        elif st == "rejected":
            resolved_mcp_titles.add(t_desc)
            resolved_mcp_entries.append(f"用户已取消外部连接器写入「{t_desc}」")
        elif st == "cancelled":
            resolved_mcp_titles.add(t_desc)

    base_log = ""
    if parts:
        base_log = "已执行：" + " · ".join(parts)
    elif steps:
        filtered_summaries: list[str] = []
        for s in steps:
            s_sum = str(s.get("summary") or "").strip()
            if not s_sum:
                continue
            if pending_confirmations is not None and s_sum.startswith("等待确认外部写入："):
                wait_target = s_sum.removeprefix("等待确认外部写入：").strip()
                if not has_unresolved_mcp or wait_target in resolved_mcp_titles:
                    continue
            filtered_summaries.append(s_sum)
        if filtered_summaries:
            base_log = "已执行：" + "、".join(dict.fromkeys(filtered_summaries[-4:]))

    if resolved_mcp_entries:
        mcp_tail = "；".join(dict.fromkeys(resolved_mcp_entries))
        return f"{base_log}；{mcp_tail}" if base_log else mcp_tail
    return base_log


async def _recompute_task_costs_ssot(
    db: AsyncSession, run_id: str, cost: RunCostTracker | None = None
) -> tuple[float, float]:
    """Refresh all cost buckets while retaining the original two-value facade."""
    tracker = cost if cost is not None else RunCostTracker()
    await refresh_run_cost(db, run_id, tracker)
    return tracker.generation_cny, tracker.reserved_cny


def _call_prune_observations_for_deps(messages: list[ModelMessage], deps: AgentDeps) -> list[ModelMessage]:
    sig = inspect.signature(prune_large_run_observations)
    kwargs: dict[str, Any] = {}
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if accepts_var_kw or "explicit_character_ids" in sig.parameters:
        kwargs["explicit_character_ids"] = getattr(deps, "explicit_character_ids", None)
    if accepts_var_kw or "character_cards" in sig.parameters:
        kwargs["character_cards"] = getattr(deps, "character_cards", None)
    loaded_sk = getattr(deps, "loaded_skills", None)
    if isinstance(loaded_sk, set) and (accepts_var_kw or "on_skill_pruned" in sig.parameters):
        kwargs["on_skill_pruned"] = loaded_sk.clear
    return prune_large_run_observations(messages, **kwargs)


def _merge_single_changeset_entry(mem_e: dict[str, Any], db_e: dict[str, Any]) -> dict[str, Any]:
    out = dict(mem_e)
    if db_e.get("entry_id") and not out.get("entry_id"):
        out["entry_id"] = db_e["entry_id"]
    mem_ver = int(out.get("after_version") or 0)
    db_ver = int(db_e.get("after_version") or 0)
    mem_ts = str(out.get("after_updated_at") or "")
    db_ts = str(db_e.get("after_updated_at") or "")
    if db_ver > mem_ver or (db_ver == mem_ver and db_ts > mem_ts):
        if db_e.get("after_version") is not None:
            out["after_version"] = db_e["after_version"]
        if db_ts:
            out["after_updated_at"] = db_ts
    for field_name in (
        "spawned_subtitle_node_id",
        "spawned_subtitle_edge_id",
        "updated_subtitle_group_id",
        "updated_layer_group_id",
        "updated_audio_derived_group_id",
    ):
        if db_e.get(field_name) and not out.get(field_name):
            out[field_name] = db_e[field_name]
    for list_field in (
        "spawned_layer_node_ids",
        "spawned_layer_edge_ids",
        "spawned_audio_derived_node_ids",
        "spawned_audio_derived_edge_ids",
    ):
        db_vals = db_e.get(list_field)
        mem_vals = out.get(list_field)
        if isinstance(db_vals, list) and db_vals:
            if not isinstance(mem_vals, list) or len(db_vals) >= len(mem_vals):
                out[list_field] = list(dict.fromkeys([*(mem_vals or []), *db_vals]))
    if out.get("kind") == "layout" and isinstance(db_e.get("before_positions"), list):
        db_pos_by_nid = {
            str(p.get("node_id")): p for p in db_e["before_positions"] if isinstance(p, dict) and p.get("node_id")
        }
        if db_pos_by_nid and isinstance(out.get("before_positions"), list):
            new_positions: list[dict[str, Any]] = []
            for p in out["before_positions"]:
                if not isinstance(p, dict):
                    new_positions.append(p)
                    continue
                p_copy = dict(p)
                db_p = db_pos_by_nid.get(str(p_copy.get("node_id") or ""))
                if db_p is not None:
                    p_ver = int(p_copy.get("after_version") or 0)
                    dp_ver = int(db_p.get("after_version") or 0)
                    p_ts = str(p_copy.get("after_updated_at") or "")
                    dp_ts = str(db_p.get("after_updated_at") or "")
                    if dp_ver > p_ver or (dp_ver == p_ver and dp_ts > p_ts):
                        if db_p.get("after_version") is not None:
                            p_copy["after_version"] = db_p["after_version"]
                        if dp_ts:
                            p_copy["after_updated_at"] = dp_ts
                new_positions.append(p_copy)
            out["before_positions"] = new_positions
    return out


def _merge_changesets(
    mem_cs: list[dict[str, Any]],
    db_cs: list[dict[str, Any]],
    *,
    removed_task_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Idempotent key-based changeset merge preserving DB task_executor updates & respecting removals."""
    removed_tids = {str(tid).strip() for tid in (removed_task_ids or ()) if str(tid or "").strip()}

    def _is_removed(entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        tid = str(entry.get("task_id") or "").strip()
        return bool(tid and tid in removed_tids)

    def _fallback_base(
        entry: dict[str, Any],
    ) -> tuple[str, str, str, str, str, str, str, str, str]:
        return (
            str(entry.get("kind") or ""),
            str(entry.get("task_id") or ""),
            str(entry.get("node_id") or ""),
            str(entry.get("edge_id") or ""),
            str(entry.get("asset_id") or ""),
            str(entry.get("template_id") or ""),
            str(entry.get("card_id") or ""),
            str(entry.get("folder_name") or ""),
            str(entry.get("comment_id") or ""),
        )

    db_filtered: list[dict[str, Any]] = [dict(e) for e in db_cs if isinstance(e, dict) and not _is_removed(e)]
    db_by_eid: dict[str, int] = {}
    db_by_fb: dict[tuple[tuple[str, str, str, str, str, str, str, str, str], int], int] = {}
    db_fb_counts: dict[tuple[str, str, str, str, str, str, str, str, str], int] = {}
    for idx, d_e in enumerate(db_filtered):
        d_eid = str(d_e.get("entry_id") or "").strip()
        if d_eid:
            if d_eid not in db_by_eid:
                db_by_eid[d_eid] = idx
        else:
            base = _fallback_base(d_e)
            occ = db_fb_counts.get(base, 0)
            db_fb_counts[base] = occ + 1
            db_by_fb[(base, occ)] = idx

    matched_db_indices: set[int] = set()
    mem_fb_counts: dict[tuple[str, str, str, str, str, str, str, str, str], int] = {}
    merged: list[dict[str, Any]] = []

    for m_e in mem_cs:
        if not isinstance(m_e, dict) or _is_removed(m_e):
            continue
        eid = str(m_e.get("entry_id") or "").strip()

        match_idx: int | None = None
        if eid:
            cand_eid = db_by_eid.get(eid)
            if cand_eid is not None and cand_eid not in matched_db_indices:
                match_idx = cand_eid
        else:
            base = _fallback_base(m_e)
            occ = mem_fb_counts.get(base, 0)
            mem_fb_counts[base] = occ + 1
            cand = db_by_fb.get((base, occ))
            if cand is not None and cand not in matched_db_indices:
                match_idx = cand

        if match_idx is not None:
            matched_db_indices.add(match_idx)
            merged.append(_merge_single_changeset_entry(m_e, db_filtered[match_idx]))
        else:
            merged.append(dict(m_e))

    for idx, d_e in enumerate(db_filtered):
        if idx not in matched_db_indices:
            merged.append(d_e)

    return merged


def _dump_messages_json_sync(messages: list[ModelMessage]) -> str:
    return ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8")


async def _persist_run_state(
    run_id: str,
    deps: AgentDeps,
    *,
    messages: list[ModelMessage] | None = None,
    prune_messages: bool = False,
    lease_epoch: int | None = None,
    enforce_lease: bool = True,
    lease_lost: asyncio.Event | None = None,
    approval_gate: ApprovalGate | None = None,
    meter: PendingMeter | None = None,
    make_reply: Callable[[AgentRun, dict[str, int]], Message | None] | None = None,
    stage_followup: Callable[[AsyncSession, AgentRun], Awaitable[None]] | None = None,
    new_status: str | None = None,
    new_summary: str | None = None,
    throttler: DeltaStreamThrottler | None = None,
    extra_state: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Persist mutable run state via a fresh locked DB session (never stale!).
    Returns `(still_owner, merged_state)`.
    """
    if lease_lost is not None and lease_lost.is_set():
        return False, {}
    if lease_epoch is None and enforce_lease:
        lease_epoch = _coerce_lease_epoch(deps)

    # Offload multi-MB message pruning & Pydantic JSON dump off the event loop and outside PG row lock!
    # Immutable `(epoch, token)` Redis keys (`lumen:run_msgs:{run_id}:ep{lease_epoch}:{token}`) isolate
    # zombie workers & concurrent saves from live checkpoints while keeping Redis I/O outside PG FOR UPDATE.
    dumped_messages_json: str | None = None
    saved_checkpoint_to_redis = False
    new_cp_token: str | None = None
    persist_messages_to_db = new_status in (
        "waiting_approval",
        "waiting_generation",
        *TERMINAL_RUN_STATUSES,
    )
    acked_tool_steers: set[str] = set()
    if not prune_messages and messages is not None:
        pruned = _call_prune_observations_for_deps(messages, deps)
        receipts = getattr(deps, "tool_steer_receipts", None) or {}
        if receipts:
            returns = [
                part.content
                for message in pruned
                for part in message.parts
                if isinstance(part, ToolReturnPart) and isinstance(part.content, str)
            ]
            acked_tool_steers = {
                mid for mid, suffix in receipts.items() if suffix and any(suffix in text for text in returns)
            }
        dumped_messages_json = await asyncio.to_thread(_dump_messages_json_sync, pruned)
        if lease_epoch is not None and not persist_messages_to_db:
            new_cp_token = uuid.uuid4().hex[:16]
            try:
                saved_checkpoint_to_redis = await save_run_messages_checkpoint(
                    run_id,
                    dumped_messages_json,
                    epoch=lease_epoch,
                    token=new_cp_token,
                )
            except Exception:
                saved_checkpoint_to_redis = False
            if not saved_checkpoint_to_redis:
                new_cp_token = None

    checkpoints_to_delete_after_commit: list[tuple[int | None, str | None]] = []
    should_cleanup_orphan = saved_checkpoint_to_redis and bool(new_cp_token)
    try:
        async with _fresh_db_scope(deps.db) as sdb:
            if stage_followup is not None:
                # Match admission lock order. Concurrent messages either queue here or see the successor.
                from app.models.thread import Thread
                from app.services.canvas_lock import begin_sqlite_canvas_write

                await begin_sqlite_canvas_write(sdb, deps.canvas_id)
                thread_id = select(AgentRun.thread_id).where(AgentRun.id == run_id).scalar_subquery()
                await sdb.scalar(select(Thread.id).where(Thread.id == thread_id).with_for_update())
            stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
            if sdb.bind is not None and getattr(sdb.bind.dialect, "name", "") == "postgresql":
                stmt = stmt.with_for_update()
            fresh = await sdb.scalar(stmt)
            if fresh is None:
                return False, {}
            state = dict(fresh.state or {})
            if fresh.status in TERMINAL_RUN_STATUSES and (
                fresh.status != "completed" or new_status is not None or lease_epoch is not None
            ):
                return False, state
            if lease_epoch is not None and int(state.get("lease_epoch") or 0) != lease_epoch:
                return False, state

            if lease_lost is not None and lease_lost.is_set():
                return False, state
            # Lock order is run -> tasks -> nodes. Do not park expensive tasks
            # separately from the approval card that can wake them.
            if approval_gate is not None:
                if new_status not in ("waiting_generation", "waiting_approval") or approval_gate.run_id != run_id:
                    raise ValueError("Approval gate does not match the waiting run")
                if await approval_gate.stage(sdb, deps):
                    new_status = "waiting_approval"

            await _recompute_task_costs_ssot(sdb, run_id, deps.cost)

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
                if cid and cid in db_cfms:
                    merged_cfms.append(db_cfms[cid])
                else:
                    merged_cfms.append(c)
                if cid:
                    seen_cfm_ids.add(cid)
            for cid, db_c in db_cfms.items():
                if cid not in seen_cfm_ids:
                    merged_cfms.append(db_c)
            deps.pending_confirmations = merged_cfms

            # Idempotent key-based changeset merge preserving DB `task_executor` updates & explicit removals
            db_cs = list(state.get("changeset") or [])
            removed_tids = set(getattr(deps, "removed_changeset_task_ids", None) or set()) | {
                str(t).strip() for t in list(state.get("pruned_changeset_task_ids") or []) if str(t or "").strip()
            }
            deps.changeset = _merge_changesets(deps.changeset, db_cs, removed_task_ids=removed_tids)

            raw_prev_cp_epoch = state.get("messages_checkpoint_epoch")
            prev_cp_epoch = int(raw_prev_cp_epoch) if raw_prev_cp_epoch is not None else None
            raw_prev_cp_token = state.get("messages_checkpoint_token")
            prev_cp_token = (
                str(raw_prev_cp_token).strip()
                if raw_prev_cp_token is not None and str(raw_prev_cp_token).strip()
                else None
            )
            had_prev_redis_cp = bool(
                state.get("messages_checkpoint_in_redis") or prev_cp_epoch is not None or prev_cp_token is not None
            )

            if prune_messages:
                state["messages_json"] = None
                state.pop("messages_checkpoint_in_redis", None)
                state.pop("messages_checkpoint_epoch", None)
                state.pop("messages_checkpoint_token", None)
                state["partial_thinking"] = ""
                state["partial_text"] = ""
                state["approval_plan_note"] = ""
                if hasattr(deps, "approval_plan_note"):
                    deps.approval_plan_note = ""
                state["throttler_thinking_sec"] = 0.0
                if had_prev_redis_cp:
                    checkpoints_to_delete_after_commit.append((prev_cp_epoch, prev_cp_token))
                if lease_epoch is not None:
                    checkpoints_to_delete_after_commit.append((lease_epoch, None))
                checkpoints_to_delete_after_commit.append((None, None))  # legacy unscoped key cleanup
            else:
                if dumped_messages_json is not None:
                    if (
                        lease_epoch is not None
                        and saved_checkpoint_to_redis
                        and new_cp_token
                        and not persist_messages_to_db
                    ):
                        # Mid-run step: keep `AgentRun.state` lightweight in PG;
                        # immutable `(epoch, token)` checkpoint lives in Redis.
                        state["messages_json"] = None
                        state["messages_checkpoint_in_redis"] = True
                        state["messages_checkpoint_epoch"] = lease_epoch
                        state["messages_checkpoint_token"] = new_cp_token
                        if had_prev_redis_cp and (prev_cp_epoch != lease_epoch or prev_cp_token != new_cp_token):
                            checkpoints_to_delete_after_commit.append((prev_cp_epoch, prev_cp_token))
                    else:
                        # Durable suspend/terminal state, enforce_lease=False, or Redis unavailable:
                        # persist full messages in PG JSONB and retire any prior Redis checkpoint.
                        state["messages_json"] = dumped_messages_json
                        state["messages_checkpoint_in_redis"] = False
                        state.pop("messages_checkpoint_epoch", None)
                        state.pop("messages_checkpoint_token", None)
                        if had_prev_redis_cp:
                            checkpoints_to_delete_after_commit.append((prev_cp_epoch, prev_cp_token))
                if throttler is not None:
                    state["partial_thinking"] = throttler.accumulated_thinking[-8000:]
                    state["partial_text"] = throttler.accumulated_text[-12000:]
                    state["throttler_step"] = throttler.step_idx
                    state["throttler_emitted"] = throttler.emitted_any_text
                    state["throttler_seq"] = throttler.seq
                    state["throttler_thinking_sec"] = throttler.thinking_accum_seconds

            # Note: `queued_steers` in `state` is intentionally preserved untouched unless explicitly drained!
            state["alias_refs"] = deps.aliases.export_refs()
            state["spatial_annotations"] = deps.spatial_annotations
            state["assigned_comment_ids"] = list(
                dict.fromkeys(
                    str(cid).strip()
                    for cid in list(getattr(deps, "assigned_comment_ids", None) or [])
                    if str(cid or "").strip()
                )
            )[-50:]
            state["explicit_character_ids"] = list(
                dict.fromkeys(
                    str(cid).strip()
                    for cid in list(getattr(deps, "explicit_character_ids", None) or [])
                    if str(cid or "").strip()
                )
            )
            state["explicit_style_card_ids"] = list(
                dict.fromkeys(
                    str(sid).strip()
                    for sid in list(getattr(deps, "explicit_style_card_ids", None) or [])
                    if str(sid or "").strip()
                )
            )[:3]
            dep_inj_styles = [
                str(sid).strip()
                for sid in list(getattr(deps, "bb_injected_style_ids", None) or [])
                if str(sid or "").strip()
            ]
            if dep_inj_styles:
                state["bb_injected_style_ids"] = list(
                    dict.fromkeys(
                        [
                            *[
                                str(x).strip()
                                for x in list(state.get("bb_injected_style_ids") or [])
                                if str(x or "").strip()
                            ],
                            *dep_inj_styles,
                        ]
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
            state["loaded_skills"] = (
                []
                if prune_messages
                else sorted(
                    str(s).strip() for s in (getattr(deps, "loaded_skills", None) or ()) if str(s or "").strip()
                )
            )
            state["steps"] = deps.steps
            state["pending_confirmations"] = deps.pending_confirmations
            state["pending_spec_confirmation"] = bool(getattr(deps, "pending_spec_confirmation", False))
            state["search_sources"] = deps.search_sources
            state["suggestions"] = deps.suggestions
            state["client_actions"] = deps.client_actions
            state["cost"] = deps.cost.to_dict()
            state["dispatched_generation_batches"] = deps.dispatched_generation_batches
            state["approval_plan_note"] = (
                str(getattr(deps, "approval_plan_note", "") or "")
                if not prune_messages
                and (
                    new_status == "waiting_approval"
                    or (new_status in (None, "running", "planning") and bool(deps.waiting_approval_task_ids))
                )
                else ""
            )
            state["unapproved_spent_cny"] = round(float(getattr(deps, "unapproved_spent_cny", 0.0) or 0.0), 6)
            state["active_generation_task_ids"] = deps.active_generation_task_ids
            state["promised_review_task_ids"] = [
                tid for tid in getattr(deps, "promised_review_task_ids", ()) if tid in deps.active_generation_task_ids
            ]
            state["waiting_approval_task_ids"] = deps.waiting_approval_task_ids
            state["failed_edit_instruction"] = deps.failed_edit_instruction
            state["result_evidence"] = dict(deps.result_evidence)
            state["comment_baselines"] = dict(deps.comment_baselines)
            state["node_retry_counts"] = deps.node_retry_counts
            state["node_aesthetic_reroll_counts"] = dict(getattr(deps, "node_aesthetic_reroll_counts", {}) or {})
            state["turn_audio_voice_dispatches"] = int(getattr(deps, "turn_audio_voice_dispatches", 0) or 0)
            state["approval_user_locked_models"] = dict(getattr(deps, "approval_user_locked_models", None) or {})
            state["recent_op_signatures"] = list(getattr(deps, "recent_op_signatures", []) or [])[-24:]
            state["step_counter"] = deps.step_counter
            state["mcp_tool_calls_count"] = int(getattr(deps, "mcp_tool_calls_count", 0) or 0)
            cur_cfg_mcp = (state.get("run_config") or {}).get("mcp_connector_ids")
            if "mcp_connector_ids" in state or deps.mcp_connector_ids != cur_cfg_mcp:
                state["mcp_connector_ids"] = (
                    list(deps.mcp_connector_ids) if isinstance(deps.mcp_connector_ids, list) else None
                )
            state["repeat_tool_key"] = deps.repeat_tool_key
            state["repeat_tool_count"] = deps.repeat_tool_count
            state["latest_user_text"] = (deps.latest_user_text or "")[-4000:]
            # A metadata-only tool checkpoint has not persisted its return or the live steer suffix.
            if prune_messages or (messages and dumped_messages_json is not None):
                state["pending_wake_reason"] = None
                state.pop("resume_prompt", None)
                pending = set(getattr(deps, "tool_steer_receipts", {}) or {}) - acked_tool_steers
                in_flight = state.pop("in_flight_steers", None) or []
                missing = [item for item in in_flight if item.get("message_id") in pending]
                if missing and not prune_messages:
                    state["in_flight_steers"] = missing
            if extra_state:
                for k, v in extra_state.items():
                    if k == "queued_steers":
                        continue
                    if k == "bb_injected_style_ids" and dep_inj_styles:
                        state[k] = list(
                            dict.fromkeys(
                                [
                                    *[
                                        str(x).strip()
                                        for x in list(state.get("bb_injected_style_ids") or [])
                                        if str(x or "").strip()
                                    ],
                                    *[str(x).strip() for x in list(v or []) if str(x or "").strip()],
                                    *dep_inj_styles,
                                ]
                            )
                        )
                    else:
                        state[k] = v
            mid_guard_ti = getattr(deps, "mid_turn_guard_intent", None)
            if isinstance(mid_guard_ti, dict) and (
                mid_guard_ti.get("label") == "internal_probe" or bool(mid_guard_ti.get("is_internal_probe"))
            ):
                prev_ti_dict = state.get("turn_intent") if isinstance(state.get("turn_intent"), dict) else {}
                state["turn_intent"] = {**prev_ti_dict, **mid_guard_ti}
            state["heartbeat_at"] = datetime.now(UTC).isoformat()
            if make_reply is not None:
                completed_ids: set[str] = set()
                state["generation_outcomes"], completed = await generation_summary(
                    sdb, run_id, completed_ids=completed_ids
                )
                # Submission alone is not evidence of an output on the canvas.
                for entry in deps.changeset:
                    if entry.get("kind") == "generate":
                        entry["completed"] = entry.get("task_id") in completed_ids

            fresh.state = state
            if new_status is not None:
                fresh.status = new_status
            if new_summary is not None:
                fresh.summary = new_summary
            flag_modified(fresh, "state")
            # Only construct a reply from merged confirmations, changeset and cost.
            # Its FK and the state change must succeed in a single commit.
            if make_reply is not None:
                reply = make_reply(fresh, completed)
                if reply is not None:
                    if meter is not None:
                        await meter.stage(sdb, fresh.canvas_id, reply.thread_id)
                    sdb.add(reply)
            if stage_followup is not None and state.get("queued_steers"):
                await stage_followup(sdb, fresh)
                state = fresh.state
            if lease_lost is not None and lease_lost.is_set():
                await sdb.rollback()
                return False, {}
            should_cleanup_orphan = False
            try:
                await sdb.commit()
            except Exception:
                should_cleanup_orphan = saved_checkpoint_to_redis and bool(new_cp_token)
                raise
    finally:
        if should_cleanup_orphan:
            try:
                await delete_run_messages_checkpoint(run_id, epoch=lease_epoch, token=new_cp_token)
            except Exception:
                pass

    for mid in acked_tool_steers:
        deps.tool_steer_receipts.pop(mid, None)
    seen_del_cps: set[tuple[int | None, str | None]] = set()
    for old_ep, old_tok in checkpoints_to_delete_after_commit:
        pair = (old_ep, old_tok)
        if pair in seen_del_cps:
            continue
        seen_del_cps.add(pair)
        try:
            await delete_run_messages_checkpoint(run_id, epoch=old_ep, token=old_tok)
        except Exception:
            pass
    return True, state
