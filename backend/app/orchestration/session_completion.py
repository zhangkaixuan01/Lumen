"""Persist the final response and schedule follow-up work under the session lease."""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

import app.orchestration.lease as _lease_mod
from app.agents.canvas_ops import summarize_changeset
from app.agents.context import (
    _format_folded_assistant_message,
    schedule_background_precompact,
)
from app.agents.deps import AgentDeps
from app.agents.steer_state import steer_preferences, unique_steers
from app.core.events import CanvasEvent
from app.core.pricing import (
    estimate_tokens_from_text,
)
from app.core.redis import get_arq_pool
from app.models.canvas import CanvasNode
from app.models.task import AgentRun
from app.models.thread import Message, Thread
from app.orchestration.lease import (
    _build_canvas_event,
    _build_folded_action_log,
    _safe_publish,
)
from app.orchestration.session_context import _sanitize_reply_with_entity_links, _sanitize_viewport_rect
from app.orchestration.session_meter import PendingMeter


def _sanitize_focused_node_ids(raw: Any) -> list[str]:
    """Sanitize ambient canvas `focused_node_ids` (non-empty trimmed strings <= 64 chars, max 24)."""
    if not isinstance(raw, (list, tuple)):
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = (item if isinstance(item, str) else str(item or "")).strip()[:64]
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
            if len(cleaned) >= 24:
                break
    return cleaned


def _public_failure_message(text: str) -> str:
    """Provider exceptions may contain request bodies. Do not persist or stream those."""
    if not re.search(
        r"status_code|model_name|body\s*[:=]|bearer\s|traceback|sk-[a-z0-9]{8}|https?://\S+\?"
        r"|(?:api[_ -]?key|authorization|access[_ -]?token|secret[_ -]?key)[\x22']?\s*[:=]",
        text,
        re.I,
    ):
        return text
    match = re.search(r"(?:status_code|http|status)\D{0,8}(\d{3})\b", text, re.I)
    status = match.group(1) if match else ""
    if status in {"401", "403"}:
        return "模型服务未授权，请检查模型访问权限。"
    if status == "402":
        return "模型账户余额不足，请检查服务商余额或切换模型。"
    if status == "429":
        return "模型服务限流，请检查额度或稍后重试。"
    if status in {"408", "504"}:
        return "模型服务响应超时，请先检查画布和用量。"
    if status in {"400", "422"}:
        return "模型未接受这次请求，请检查输入内容、参考素材和模型参数。"
    return "模型服务未完成请求，请检查服务配置或稍后再试。"


async def _persist_run_state(
    run_id: str,
    deps: AgentDeps,
    **kwargs: Any,
) -> tuple[bool, dict[str, Any]]:
    merged_extra = dict(kwargs.get("extra_state") or {})
    merged_extra["turn_audio_voice_dispatches"] = int(getattr(deps, "turn_audio_voice_dispatches", 0) or 0)
    merged_extra["approval_user_locked_models"] = dict(getattr(deps, "approval_user_locked_models", None) or {})
    merged_extra["focused_node_ids"] = _sanitize_focused_node_ids(getattr(deps, "focused_node_ids", None))
    kwargs["extra_state"] = merged_extra
    return await _lease_mod._persist_run_state(run_id, deps, **kwargs)


def _get_eval_trace_collector() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_trace_collector.get() if sb_mod is not None else None


def _get_active_spec_version_id() -> str | None:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.get_active_spec_version_id() if sb_mod is not None else None


async def _thread_still_exists(db: AsyncSession, thread_id: str | None) -> bool:
    if not thread_id:
        return False
    row_id = await db.scalar(select(Thread.id).where(Thread.id == thread_id).execution_options(populate_existing=True))
    return row_id is not None


def _set_run_status_clean(run: Any, status: str) -> None:
    """Sync in-memory `run.status` without marking the SQLAlchemy ORM row dirty on `db`."""
    if hasattr(run, "_sa_instance_state"):
        set_committed_value(run, "status", status)
    else:
        run.status = status


async def _stage_followup(sdb: AsyncSession, fresh_r: AgentRun) -> AgentRun | None:
    """Transfer the current thread and user slot before releasing the terminal run lock.

    At READ COMMITTED every admission sees either this active run or its successor.
    No new capacity is claimed and there is no unowned interval after the reply.
    """
    st = dict(fresh_r.state or {})
    leftover = unique_steers(st.get("queued_steers") or [])
    if not leftover or not fresh_r.thread_id:
        return None
    owner = (st.get("run_config") or {}).get("requester_user_id")
    if owner and any(item.get("user_id") not in (None, owner) for item in leftover):
        return None
    # Also tolerate legacy duplicate active rows. Never start a third run or mix actors.
    active = await sdb.scalar(
        select(AgentRun)
        .where(
            AgentRun.id != fresh_r.id,
            AgentRun.thread_id == fresh_r.thread_id,
            AgentRun.status.in_(("planning", "running", "waiting_generation", "waiting_approval")),
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if active is not None:
        current = dict(active.state or {})
        if (current.get("run_config") or {}).get("requester_user_id") != owner:
            return None
        prior = current.get("queued_steers") or []
        current["queued_steers"] = unique_steers([*leftover, *prior])
        active.state = current
    fresh_r.state = {**st, "queued_steers": []}
    if active is not None:
        return None
    combined_goal = "\n".join(str(x.get("content") or "") for x in leftover if x.get("content")).strip()
    cfg = dict(st.get("run_config") or {})
    steer_uid = cfg.get("requester_user_id") or leftover[-1].get("user_id")
    steer_mids = [str(x["message_id"]) for x in leftover if x.get("message_id")]
    leftover_sel: list[str] = []
    has_leftover_focused = False
    leftover_focused: list[str] = []
    leftover_atts: list[dict[str, Any]] = []
    leftover_chars: list[str] = []
    leftover_style_ids: list[str] = []
    leftover_anns: list[dict[str, Any]] = []
    leftover_vp: dict[str, float] | None = None
    leftover_pt: Any = None
    leftover_comment_ids: list[str] = []
    for x in leftover:
        for sid in list(x.get("selected_node_ids") or []):
            if sid and str(sid) not in leftover_sel:
                leftover_sel.append(str(sid))
        if "focused_node_ids" in x:
            has_leftover_focused = True
            leftover_focused = _sanitize_focused_node_ids(x.get("focused_node_ids"))
        for cid_item in list(x.get("character_ids") or []):
            if cid_item and str(cid_item) not in leftover_chars:
                leftover_chars.append(str(cid_item))
        for stid_item in list(x.get("style_card_ids") or []):
            stid_clean = str(stid_item or "").strip()
            if stid_clean:
                if stid_clean in leftover_style_ids:
                    leftover_style_ids.remove(stid_clean)
                leftover_style_ids.append(stid_clean)
        for cmt_id_item in list(x.get("comment_ids") or []):
            if cmt_id_item and str(cmt_id_item) not in leftover_comment_ids:
                leftover_comment_ids.append(str(cmt_id_item))
        for att_item in list(x.get("attachments") or []):
            if isinstance(att_item, dict):
                leftover_atts.append(att_item)
        for ann_item in list(x.get("annotations") or []):
            if isinstance(ann_item, dict):
                leftover_anns.append(ann_item)
        cand_vp = _sanitize_viewport_rect(x.get("viewport_rect"))
        if cand_vp is not None:
            leftover_vp = cand_vp
        if x.get("point_anchor") is not None:
            leftover_pt = x.get("point_anchor")
    leftover_style_ids = leftover_style_ids[-3:]

    if combined_goal or leftover_atts or leftover_anns or leftover_chars or leftover_style_ids or leftover_comment_ids:
        follow_goal = combined_goal or (
            "请处理指派的审片评论"
            if leftover_comment_ids
            else (
                "请处理附带的圈选标注与上传素材"
                if (leftover_anns and leftover_atts)
                else (
                    "请处理附带的画布空间标注"
                    if leftover_anns
                    else (
                        "请查看并处理附带的上传素材"
                        if leftover_atts
                        else ("请按指定的角色卡继续处理" if leftover_chars else "请按指定的参考风格继续创作")
                    )
                )
            )
        )
        next_cfg = {
            **cfg,
            **steer_preferences(leftover),
            "requester_user_id": steer_uid,
            "trigger_message_id": (steer_mids[-1] if steer_mids else cfg.get("trigger_message_id")),
            "steered_message_ids": steer_mids,
            "selected_node_ids": leftover_sel or cfg.get("selected_node_ids") or [],
            "focused_node_ids": (
                leftover_focused if has_leftover_focused else _sanitize_focused_node_ids(cfg.get("focused_node_ids"))
            ),
            "character_ids": leftover_chars or cfg.get("character_ids") or [],
            "style_card_ids": leftover_style_ids,
            "comment_ids": leftover_comment_ids,
            "attachments": leftover_atts,
            "annotations": leftover_anns,
            "point_anchor": leftover_pt if leftover_pt is not None else cfg.get("point_anchor"),
            "viewport_rect": leftover_vp if leftover_vp is not None else cfg.get("viewport_rect"),
        }
        follow_state: dict[str, Any] = {"run_config": next_cfg}
        if st.get("client_ip"):
            follow_state["client_ip"] = st["client_ip"]
        follow_canvas_id = fresh_r.canvas_id
        follow_thread_id = fresh_r.thread_id
        follow_run_kwargs: dict[str, Any] = {
            "canvas_id": follow_canvas_id,
            "thread_id": follow_thread_id,
            "goal": follow_goal,
            "status": "planning",
            "state": follow_state,
        }
        if hasattr(AgentRun, "agent_spec_version_id"):
            cand_spec_ver_id = _get_active_spec_version_id()
            if cand_spec_ver_id:
                from app.models.evals import AgentSpecVersion

                spec_exists = await sdb.scalar(
                    select(AgentSpecVersion.id).where(AgentSpecVersion.id == cand_spec_ver_id)
                )
                follow_run_kwargs["agent_spec_version_id"] = str(spec_exists) if spec_exists else None
            else:
                follow_run_kwargs["agent_spec_version_id"] = None
        follow_run = AgentRun(**follow_run_kwargs)
        sdb.add(follow_run)
        return follow_run
    return None


async def conclude_run(
    *,
    get_session_factory: Callable[[], async_sessionmaker[AsyncSession]],
    db: AsyncSession,
    run: AgentRun,
    deps: AgentDeps,
    reply_text: str,
    status: str = "completed",
    reasoning_text: str | None = None,
    thinking_seconds: int | None = None,
    error_code: str | None = None,
    context_tokens: int | None = None,
    cache_hit_rate: float | None = None,
    compacted_count: int | None = None,
    context_usage: dict[str, Any] | None = None,
    should_bg_compact: bool = False,
    bg_compact_model_spec: str | None = None,
    user_cache_key: str | None = None,
    lease_epoch: int | None = None,
    lease_lost: asyncio.Event | None = None,
    meter: PendingMeter | None = None,
    extra_state: dict[str, Any] | None = None,
) -> bool:
    """Atomically finalize an AgentRun (verifying `lease_epoch` BEFORE inserting Message or emitting SSE)."""

    is_err = (status == "failed") or bool(error_code)
    if is_err:
        reply_text = _public_failure_message(reply_text)
    clean_reply, entity_links = _sanitize_reply_with_entity_links(reply_text.strip(), deps.aliases)
    target_run_id = str(deps.run_id or run.id)

    conclude_canvas_id = str(deps.canvas_id)
    conclude_thread_id = deps.thread_id
    if not conclude_thread_id:
        conclude_thread_id = await db.scalar(select(AgentRun.thread_id).where(AgentRun.id == target_run_id))
    thread_alive = bool(conclude_thread_id and clean_reply) and await _thread_still_exists(db, conclude_thread_id)
    node_titles = dict(
        (
            await db.execute(select(CanvasNode.id, CanvasNode.title).where(CanvasNode.canvas_id == conclude_canvas_id))
        ).all()
    )
    cur_node_ids = list(node_titles)
    # Keep the name on the historical step even if a later undo removes its node.
    steps = []
    for step in deps.steps:
        names = {key: node_titles[key] for key in step.get("node_ids") or [] if node_titles.get(key)}
        steps.append({**step, "node_titles": names} if names else step)

    msg: Message | None = None

    def make_reply(refreshed_run: AgentRun, completed: dict[str, int]) -> Message | None:
        nonlocal msg, clean_reply, entity_links
        if not thread_alive or not conclude_thread_id or refreshed_run.thread_id != conclude_thread_id:
            return None
        if not is_err:
            from app.orchestration.generation_outcomes import grounded_status, grounded_usage

            corrected = grounded_status(
                reply_text.strip(), (refreshed_run.state or {}).get("generation_outcomes") or {}, completed
            )
            if deps.cost.spent_cny or deps.cost.reserved_cny or deps.cost.has_unpriced:
                corrected = grounded_usage(corrected)
            if corrected != reply_text.strip():
                clean_reply, entity_links = _sanitize_reply_with_entity_links(corrected, deps.aliases)
                refreshed_run.summary = clean_reply[:400]
        changeset_summary = summarize_changeset(deps.changeset)
        cost_dict = deps.cost.to_dict()
        latest_confirmations = list(
            (refreshed_run.state or {}).get("pending_confirmations") or deps.pending_confirmations
        )
        folded_log = _build_folded_action_log(
            deps.changeset,
            deps.steps,
            latest_confirmations,
            (refreshed_run.state or {}).get("generation_outcomes"),
        )
        msg = Message(
            thread_id=conclude_thread_id,
            sender_role="assistant",
            content=clean_reply,
            metadata_json={
                "run_id": target_run_id,
                "is_error": is_err,
                "error_code": error_code,
                "thinking_seconds": thinking_seconds,
                "reasoning": reasoning_text,
                "search_sources": deps.search_sources,
                "steps": steps,
                "changeset_summary": changeset_summary,
                "generation_outcomes": (refreshed_run.state or {}).get("generation_outcomes"),
                "folded_action_log": folded_log,
                "cost_basis": cost_dict.get("cost_basis"),
                "cost_cny": cost_dict["spent_cny"],
                "cost_breakdown": cost_dict["breakdown"],
                "budget_cny": deps.cost.budget_cny,
                "has_unpriced": deps.cost.has_unpriced,
                "suggestions": deps.suggestions,
                "client_actions": deps.client_actions,
                "model": deps.agent_model,
                "thinking_effort": deps.thinking_effort,
                "web_search": deps.web_search_enabled,
                "context_tokens": context_tokens,
                "cache_hit_rate": cache_hit_rate,
                "compacted_count": compacted_count,
                "context_usage": context_usage,
                "canvas_node_ids": cur_node_ids,
                "entity_links": entity_links,
            },
        )
        msg.metadata_json["estimated_tokens"] = estimate_tokens_from_text(_format_folded_assistant_message(msg))
        return msg

    follow_run: AgentRun | None = None

    async def stage_followup(sdb: AsyncSession, fresh: AgentRun) -> None:
        nonlocal follow_run
        follow_run = await _stage_followup(sdb, fresh)

    still_owner, _ = await _persist_run_state(
        target_run_id,
        deps,
        prune_messages=True,
        lease_epoch=lease_epoch,
        lease_lost=lease_lost,
        new_status=status,
        make_reply=make_reply,
        stage_followup=stage_followup if status in ("completed", "failed") else None,
        meter=meter,
        new_summary=clean_reply[:400] or deps.goal[:200],
        extra_state=extra_state,
    )
    if not still_owner:
        return False

    refreshed_run = await db.scalar(
        select(AgentRun).where(AgentRun.id == target_run_id).execution_options(populate_existing=True)
    )
    if refreshed_run is None:
        return False
    changeset_summary = summarize_changeset(deps.changeset)
    cost_dict = deps.cost.to_dict()
    msg_id = msg.id if msg is not None else ""
    if msg is not None and conclude_thread_id:
        await _safe_publish(
            conclude_canvas_id,
            CanvasEvent(
                type="reception.message.done",
                canvas_id=conclude_canvas_id,
                run_id=target_run_id,
                thread_id=conclude_thread_id,
                data={
                    "id": msg_id,
                    "run_id": target_run_id,
                    "requester_user_id": deps.requester_user_id,
                    "reply": clean_reply,
                    "entity_links": entity_links,
                    "is_error": is_err,
                    "error_code": error_code,
                    "thinking_seconds": thinking_seconds,
                    "reasoning": reasoning_text,
                    "search_sources": deps.search_sources,
                    "steps": steps,
                    "changeset_summary": changeset_summary,
                    "generation_outcomes": msg.metadata_json.get("generation_outcomes"),
                    "cost_basis": cost_dict.get("cost_basis"),
                    "cost_cny": cost_dict["spent_cny"],
                    "cost_breakdown": cost_dict["breakdown"],
                    "budget_cny": deps.cost.budget_cny,
                    "has_unpriced": deps.cost.has_unpriced,
                    "suggestions": deps.suggestions,
                    "client_actions": deps.client_actions,
                    "context_tokens": context_tokens,
                    "cache_hit_rate": cache_hit_rate,
                    "compacted_count": compacted_count,
                    "context_usage": context_usage,
                },
            ),
        )

    term_event = "run.failed" if status == "failed" else "run.stopped" if status == "cancelled" else "run.completed"
    await _safe_publish(
        conclude_canvas_id,
        CanvasEvent(
            type=term_event,
            canvas_id=conclude_canvas_id,
            run_id=target_run_id,
            thread_id=conclude_thread_id,
            data={
                "status": status,
                "requester_user_id": deps.requester_user_id,
                "completed_count": changeset_summary["total"],
                "changeset_summary": changeset_summary,
                "generation_outcomes": (refreshed_run.state or {}).get("generation_outcomes"),
                "error": clean_reply if status == "failed" else None,
                "error_code": error_code if status == "failed" else None,
                "message_id": msg_id or None,
                "entity_links": entity_links,
            },
        ),
    )

    if should_bg_compact and conclude_thread_id:
        schedule_background_precompact(
            session_factory=get_session_factory(),
            canvas_id=conclude_canvas_id,
            thread_id=conclude_thread_id,
            models=deps.models,
            model_spec=bg_compact_model_spec or deps.agent_model,
            user_cache_key=user_cache_key,
        )

    if follow_run is not None:
        follow_canvas_id, follow_thread_id = follow_run.canvas_id, follow_run.thread_id
        next_cfg = follow_run.state["run_config"]
        steer_uid = next_cfg.get("requester_user_id")
        steer_mids = next_cfg["steered_message_ids"]
        leftover_sel = next_cfg["selected_node_ids"]
        follow_goal = follow_run.goal
        await _safe_publish(
            follow_canvas_id,
            _build_canvas_event(
                type="run.steer.consumed",
                canvas_id=follow_canvas_id,
                run_id=target_run_id,
                thread_id=follow_thread_id,
                data={
                    "run_id": target_run_id,
                    "thread_id": follow_thread_id,
                    "message_ids": steer_mids,
                },
            ),
        )
        await _safe_publish(
            follow_canvas_id,
            _build_canvas_event(
                type="run.started",
                canvas_id=follow_canvas_id,
                run_id=follow_run.id,
                thread_id=follow_thread_id,
                data={
                    "run_id": follow_run.id,
                    "thread_id": follow_thread_id,
                    "status": "planning",
                    "requester_user_id": steer_uid,
                    "goal": follow_goal,
                    "from_run_id": target_run_id,
                },
            ),
        )
        await _safe_publish(
            follow_canvas_id,
            CanvasEvent(
                type="agent.step",
                canvas_id=follow_canvas_id,
                run_id=follow_run.id,
                thread_id=follow_thread_id,
                data={
                    "step": 0,
                    "tool": "steer",
                    "summary": "正在接续处理你刚补充的指令...",
                    "node_ids": leftover_sel,
                    "status": "running",
                },
            ),
        )
        try:
            pool = await get_arq_pool()
            await pool.enqueue_job(
                "job_run_reception",
                follow_run.id,
                steer_uid,
            )
        except Exception:
            pass
    return True
