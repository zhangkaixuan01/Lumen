"""Compute context usage from committed history, including the latest reply."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.context import (
    _atomic_update_thread_summary,
    _clamp_persisted_summary_anchor,
    _format_folded_assistant_message,
    _format_user_history_message,
    _has_renderable_history_content,
    _slice_after_covered,
    _split_by_keep_recent_tokens,
    get_zone1_token_estimates,
    project_thread_context_tokens,
    resolve_compact_spec,
)
from app.core.pricing import estimate_tokens_from_text
from app.models.canvas import Canvas
from app.models.thread import Message
from app.providers import ModelRegistry


@dataclass(slots=True)
class PendingMeter:
    """Apply only the measured fields to the latest summary under the run and canvas locks."""

    update: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    async def stage(self, db: AsyncSession, canvas_id: str, thread_id: str) -> None:
        if self.update is not None:
            await _atomic_update_thread_summary(db, canvas_id, thread_id, self.update, commit=False)


async def finalize_thread_context_meter(
    db: AsyncSession,
    *,
    canvas_id: str,
    thread_id: str | None,
    agent_model: str,
    models: ModelRegistry,
    latest_input_tokens: int,
    latest_cache_hit_rate: float | None,
    reply_text: str,
    fallback_compacted_count: int,
    meter: PendingMeter,
) -> tuple[dict[str, Any] | None, bool, int]:
    """Estimate the reply metadata without writing before the final lease check."""
    if not canvas_id or not thread_id:
        return None, False, fallback_compacted_count

    spec = resolve_compact_spec(agent_model, settings=models.settings)
    sys_tokens, tools_tokens = get_zone1_token_estimates()
    all_msgs = list(
        (
            await db.scalars(
                select(Message)
                .where(Message.thread_id == thread_id)
                .order_by(Message.created_at.asc(), Message.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    valid_msgs = [m for m in all_msgs if m.sender_role in ("user", "assistant") and _has_renderable_history_content(m)]
    canvas_obj = await db.scalar(select(Canvas).where(Canvas.id == canvas_id).execution_options(populate_existing=True))
    cur_entry = (
        dict((canvas_obj.settings or {}).get("thread_summaries", {}).get(thread_id) or {})
        if canvas_obj is not None
        else {}
    )
    summary_text = str(cur_entry.get("summary") or "")
    cov_id = str(cur_entry.get("covered_until_id") or "")
    cov_ts = float(cur_entry.get("covered_until_ts") or 0.0)
    active_msgs = _slice_after_covered(valid_msgs, cov_id, cov_ts)

    z23_at_call = estimate_tokens_from_text(summary_text) + sum(
        estimate_tokens_from_text(
            _format_user_history_message(m) if m.sender_role == "user" else _format_folded_assistant_message(m)
        )
        for m in active_msgs
    )
    reply_toks = estimate_tokens_from_text((reply_text or "").strip())
    z23_after = z23_at_call + reply_toks

    has_content = bool(valid_msgs or reply_toks > 0)

    def _upd(cur: dict[str, Any]) -> dict[str, Any]:
        nxt = dict(cur)
        nxt["last_tokens"] = z23_after
        if latest_input_tokens > 0:
            nxt["anchor_input_tokens"] = latest_input_tokens
            nxt["anchor_zone23_tokens"] = z23_at_call
        proj, _, _ = project_thread_context_tokens(z23_after, nxt, has_messages=has_content)
        nxt["last_input_tokens"] = proj
        if latest_cache_hit_rate is not None:
            nxt["last_cache_hit_rate"] = latest_cache_hit_rate
        return nxt

    meter.update = _upd
    updated = _clamp_persisted_summary_anchor(_upd(cur_entry))
    summary_now = str(updated.get("summary") or summary_text)
    compacted_cnt = int(updated.get("compacted_count") or fallback_compacted_count)
    proj_tokens, _, _ = project_thread_context_tokens(z23_after, updated, has_messages=has_content)

    sim_msgs = list(active_msgs)
    if reply_toks > 0:
        sim_msgs.append(Message(thread_id=thread_id, sender_role="assistant", content=reply_text))
    to_compact_cand, _ = _split_by_keep_recent_tokens(sim_msgs, spec["keep_recent_tokens"])
    pending_existing = dict(updated.get("pending_compaction") or {})
    has_valid_pending = bool(
        pending_existing.get("summary")
        and float(pending_existing.get("covered_until_ts") or 0.0) > float(updated.get("covered_until_ts") or 0.0)
    )
    should_bg = (
        (z23_after >= spec["precompact_tokens"] or proj_tokens >= spec["precompact_tokens"])
        and len(to_compact_cand) > 0
        and not has_valid_pending
    )
    ctx_usage = {
        "tokens": proj_tokens,
        "limit_tokens": spec["hard_tokens"],
        "precompact_tokens": spec["precompact_tokens"],
        "keep_recent_tokens": spec["keep_recent_tokens"],
        "context_window": spec["context_window"],
        "system_tokens": sys_tokens,
        "tools_tokens": tools_tokens,
        "message_tokens": z23_after,
        "summary_preview": summary_now[:1200],
        "cache_hit_rate": updated.get("last_cache_hit_rate", latest_cache_hit_rate),
        "compacted_count": compacted_cnt,
    }
    return ctx_usage, should_bg, compacted_cnt
