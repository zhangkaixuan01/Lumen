"""Unified Canvas Agent State Machine (`run_canvas_agent_session`): hydration, turn loop & finalization."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import inspect
import json
import logging
import math
import random
import re
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic_ai import Agent, UsageLimits
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified, set_committed_value

import app.agents.aliases as _aliases_mod
import app.orchestration.lease as _lease_mod
import app.providers.deepseek.llm as _ds_llm
from app.agents.aliases import AliasRegistry, is_group_node, sanitize_reply_aliases
from app.agents.canvas_agent import _emit_step, build_unified_canvas_agent
from app.agents.canvas_ops import summarize_changeset
from app.agents.character_cards import (
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
)
from app.agents.context import (
    _atomic_update_thread_summary,
    _escape_memory_guidance_tags,
    _format_assigned_comments_block,
    _format_folded_assistant_message,
    _format_pending_assigned_comments_reminder,
    _format_user_history_message,
    _has_renderable_history_content,
    _slice_after_covered,
    _split_by_keep_recent_tokens,
    build_canvas_blackboard_and_diff,
    build_thread_history_messages,
    compact_thread_history,
    get_zone1_token_estimates,
    project_thread_context_tokens,
    prune_large_run_observations,
    resolve_compact_spec,
    schedule_background_precompact,
)
from app.agents.deps import AgentDeps, RunCostTracker, normalize_generation_mode
from app.agents.knowledge.catalog import get_builtin_style_card
from app.agents.ops.serializers import append_user_turn_text
from app.agents.perception import (
    DEFAULT_GENERIC_TITLES,
    _detect_mime_type,
    perceive_media_nodes_for_agent,
    select_referenced_media_nodes,
)
from app.agents.tools.common import reset_loop_breaker
from app.agents.turn_intent import (
    CHITCHAT_MAX_OUTPUT_TOKENS,
    INTERNAL_PROBE_MAX_OUTPUT_TOKENS,
    TurnIntent,
    build_turn_intent_hint,
    classify_turn_intent,
    downgrade_agent_model_for_chitchat,
    is_probe_followup_prompt,
    log_turn_intent,
)
from app.core.client_ip import get_current_client_ip
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.pricing import (
    HIGH_COST_APPROVAL_THRESHOLD_CNY,
    calculate_actual_cost_cny,
    estimate_tokens_from_text,
)
from app.core.redis import get_arq_pool, load_run_messages_checkpoint, set_task_cancelled
from app.core.user_credentials import assert_registry_can_generate
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration.approvals import (
    _refresh_changeset_node_timestamps,
    requires_high_cost_approval,
    select_approval_scoped_tasks,
)
from app.orchestration.lease import (
    MAX_WALL_CLOCK_SECONDS,
    TERMINAL_RUN_STATUSES,
    _build_canvas_event,
    _build_folded_action_log,
    _fresh_db_scope,
    _recompute_task_costs_ssot,
    _safe_publish,
    drain_queued_steers,
    start_lease_heartbeat_task,
)
from app.orchestration.stream_throttler import (
    DeltaStreamThrottler,
    _extract_latest_step_tokens,
    _friendly_tool_running_label,
    stream_model_request_step,
)
from app.orchestration.task_executor import _try_wake_run_if_ready
from app.providers import ModelRegistry
from app.providers.deepseek.llm import resolve_adaptive_deepseek_effort
from app.providers.deepseek.search import extract_deepseek_response_telemetry
from app.providers.volcengine.client import translate_volcengine_error
from app.services.usage_audit import AuditHandle, audit_scope, begin_audit
from app.storage import StorageProvider

logger = logging.getLogger(__name__)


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


async def _persist_run_state(
    run_id: str,
    deps: AgentDeps,
    **kwargs: Any,
) -> tuple[bool, dict[str, Any]]:
    merged_extra = dict(kwargs.get("extra_state") or {})
    merged_extra["turn_audio_voice_dispatches"] = int(
        getattr(deps, "turn_audio_voice_dispatches", 0) or 0
    )
    merged_extra["approval_user_locked_models"] = dict(
        getattr(deps, "approval_user_locked_models", None) or {}
    )
    merged_extra["focused_node_ids"] = _sanitize_focused_node_ids(
        getattr(deps, "focused_node_ids", None)
    )
    kwargs["extra_state"] = merged_extra
    return await _lease_mod._persist_run_state(run_id, deps, **kwargs)


def _get_eval_trace_collector() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_trace_collector.get() if sb_mod is not None else None


def _get_active_spec_version_id() -> str | None:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.get_active_spec_version_id() if sb_mod is not None else None


def _extract_unpruned_loaded_skills(
    messages: list[ModelMessage],
    candidate_skills: set[str] | None = None,
) -> set[str]:
    """Return skill names still present as unpruned full `load_skill` tool returns in `messages`."""
    from app.agents.context import _OLD_OBS_PRUNE_MARKER, _SINGLE_OBS_OMIT_MARKER
    from app.agents.skills import SKILL_CARDS

    tc_id_to_skill: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, ModelResponse):
            continue
        for part in msg.parts:
            if not isinstance(part, ToolCallPart) or part.tool_name != "load_skill":
                continue
            tc_id = str(part.tool_call_id or "").strip()
            if not tc_id:
                continue
            try:
                args_d = part.args_as_dict()
            except Exception:
                args_d = {}
            sk_name = str(args_d.get("name") or "").strip()
            if sk_name:
                tc_id_to_skill[tc_id] = sk_name

    cand_pool = list(SKILL_CARDS.keys())
    for extra_sk in candidate_skills or ():
        if extra_sk and extra_sk not in cand_pool:
            cand_pool.append(extra_sk)

    present: set[str] = set()
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if not isinstance(part, ToolReturnPart) or part.tool_name != "load_skill":
                continue
            txt = part.content if isinstance(part.content, str) else str(part.content or "")
            if not txt.strip():
                continue
            if _OLD_OBS_PRUNE_MARKER in txt or _SINGLE_OBS_OMIT_MARKER in txt:
                continue
            if "无需重复加载" in txt or txt.startswith("未知技能卡"):
                continue
            tc_id = str(part.tool_call_id or "").strip()
            sk_name = tc_id_to_skill.get(tc_id, "")
            if not sk_name:
                for cand_sk in cand_pool:
                    if f"【Skill · {cand_sk} " in txt or f"【Skill · {cand_sk}】" in txt:
                        sk_name = cand_sk
                        break
            if not sk_name:
                for cand_sk in cand_pool:
                    if cand_sk in txt:
                        sk_name = cand_sk
                        break
            if sk_name:
                present.add(sk_name)
    return present


class _AuditedDeltaStreamThrottler(DeltaStreamThrottler):
    """DeltaStreamThrottler subclass that marks TTFT on the first thinking/text/tool-call delta."""

    def __init__(self, *args: Any, audit_handle: AuditHandle | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._audit_handle = audit_handle

    def end_thinking_phase(self, *, use_now: bool = True) -> None:
        if use_now and self._audit_handle is not None:
            self._audit_handle.mark_first_token()
        super().end_thinking_phase(use_now=use_now)

    async def push_thinking(self, delta: str) -> None:
        if delta and self._audit_handle is not None:
            self._audit_handle.mark_first_token()
        await super().push_thinking(delta)

    async def push_text(self, delta: str) -> None:
        if delta and self._audit_handle is not None:
            self._audit_handle.mark_first_token()
        await super().push_text(delta)


async def _was_previous_turn_internal_probe(
    db: AsyncSession,
    *,
    thread_id: str | None,
    current_run_id: str,
    current_run_state: dict[str, Any] | None = None,
) -> bool:
    if isinstance(current_run_state, dict):
        cur_ti = current_run_state.get("turn_intent")
        return isinstance(cur_ti, dict) and (
            cur_ti.get("label") == "internal_probe" or bool(cur_ti.get("is_internal_probe"))
        )
    if not thread_id:
        return False
    prev_run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.thread_id == thread_id, AgentRun.id != current_run_id)
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if prev_run is None:
        return False
    prev_ti = (prev_run.state or {}).get("turn_intent")
    return isinstance(prev_ti, dict) and (
        prev_ti.get("label") == "internal_probe" or bool(prev_ti.get("is_internal_probe"))
    )


async def _apply_probe_followup_if_needed(
    db: AsyncSession,
    *,
    intent: TurnIntent | None,
    prompt_text: str,
    thread_id: str | None,
    current_run_id: str,
    current_run_state: dict[str, Any] | None = None,
) -> TurnIntent | None:
    if intent is not None and intent.is_internal_probe:
        return intent
    if not is_probe_followup_prompt(prompt_text):
        return intent
    if not await _was_previous_turn_internal_probe(
        db,
        thread_id=thread_id,
        current_run_id=current_run_id,
        current_run_state=current_run_state,
    ):
        return intent
    if intent is not None and intent.is_unsafe_suspect:
        return TurnIntent(
            "unsafe_suspect",
            [*intent.reasons, "internal_probe:followup"],
            also_internal_probe=True,
        )
    return TurnIntent("internal_probe", ["internal_probe:followup"])


async def _classify_drained_steer_probe_or_unsafe(
    db: AsyncSession,
    *,
    steer_txts: list[str],
    thread_id: str | None,
    current_run_id: str,
    current_run_state: dict[str, Any] | None = None,
) -> TurnIntent | None:
    raw_steer = "\n".join(t for t in steer_txts if t).strip()
    if not raw_steer:
        return None
    steer_intent = classify_turn_intent(raw_steer, resume_reason="user_steer")
    steer_intent = await _apply_probe_followup_if_needed(
        db,
        intent=steer_intent,
        prompt_text=raw_steer,
        thread_id=thread_id,
        current_run_id=current_run_id,
        current_run_state=current_run_state,
    )
    if steer_intent is not None and (
        steer_intent.is_internal_probe or steer_intent.is_unsafe_suspect
    ):
        return steer_intent
    return None

_MAX_VIEWPORT_DIM = 20000.0
_MAX_VIEWPORT_COORD = 1_000_000.0


def _sanitize_viewport_rect(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    raw_x = raw.get("x", 0.0)
    raw_y = raw.get("y", 0.0)
    raw_w = raw.get("w", raw.get("width", 0.0))
    raw_h = raw.get("h", raw.get("height", 0.0))
    if any(isinstance(v, bool) for v in (raw_x, raw_y, raw_w, raw_h)):
        return None
    try:
        x = float(raw_x)
        y = float(raw_y)
        w = float(raw_w)
        h = float(raw_h)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(w) and math.isfinite(h)):
        return None
    if w <= 0.0 or h <= 0.0:
        return None
    clamped_w = min(w, _MAX_VIEWPORT_DIM)
    clamped_h = min(h, _MAX_VIEWPORT_DIM)
    raw_cx = raw.get("cx")
    raw_cy = raw.get("cy")
    has_cx = isinstance(raw_cx, (int, float)) and not isinstance(raw_cx, bool) and math.isfinite(float(raw_cx))
    has_cy = isinstance(raw_cy, (int, float)) and not isinstance(raw_cy, bool) and math.isfinite(float(raw_cy))
    x = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, x))
    y = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, y))
    if has_cx:
        cx = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, float(raw_cx)))
        if clamped_w < w:
            x = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, cx - clamped_w / 2.0))
    else:
        cx = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, x + clamped_w / 2.0))
    if has_cy:
        cy = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, float(raw_cy)))
        if clamped_h < h:
            y = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, cy - clamped_h / 2.0))
    else:
        cy = max(-_MAX_VIEWPORT_COORD, min(_MAX_VIEWPORT_COORD, y + clamped_h / 2.0))
    return {"x": x, "y": y, "w": clamped_w, "h": clamped_h, "cx": cx, "cy": cy}


async def _thread_still_exists(db: AsyncSession, thread_id: str | None) -> bool:
    if not thread_id:
        return False
    row_id = await db.scalar(
        select(Thread.id)
        .where(Thread.id == thread_id)
        .execution_options(populate_existing=True)
    )
    return row_id is not None


def _sanitize_reply_with_entity_links(
    text: str, aliases: AliasRegistry
) -> tuple[str, list[dict[str, Any]]]:
    fn = getattr(_aliases_mod, "sanitize_reply_aliases_with_links", None)
    if callable(fn):
        try:
            res = fn(text, aliases)
            if isinstance(res, tuple) and len(res) == 2:
                clean_txt, links = res
                return str(clean_txt), list(links or [])
        except Exception:
            pass
    return sanitize_reply_aliases(text, aliases), []


def _is_pure_structural_turn(
    text: str,
    *,
    has_spatial_annotations: bool = False,
    has_attachments: bool = False,
    has_assigned_comments: bool = False,
) -> bool:
    if has_attachments or has_assigned_comments:
        return False
    fn = getattr(_ds_llm, "is_pure_structural_canvas_goal", None)
    if callable(fn):
        try:
            return bool(
                fn(
                    text,
                    has_spatial_annotations=has_spatial_annotations,
                    has_attachments=has_attachments,
                )
            )
        except TypeError:
            try:
                return bool(fn(text, has_spatial_annotations=has_spatial_annotations))
            except TypeError:
                return bool(fn(text))
    if has_spatial_annotations:
        return False
    t = (text or "").strip()
    if not t or len(t) > 80:
        return False
    low = t.lower()
    structural_kw = (
        "改名",
        "重命名",
        "rename",
        "移动",
        "排版",
        "整理布局",
        "自动排版",
        "打组",
        "分组",
        "锁定",
        "解锁",
        "图钉",
        "标色",
    )
    creative_kw = (
        "生成",
        "出图",
        "重绘",
        "画",
        "视频",
        "配音",
        "配乐",
        "润色",
        "修改画面",
        "审片",
        "看看",
        "分析",
        "粗剪",
        "素材",
        "角色",
        "模板",
        "团队",
        "目录",
        "文件夹",
        "别名",
        "参考图",
        "描述",
        "标签",
        "资产",
        "历史",
        "收藏",
    )
    return any(k in low for k in structural_kw) and not any(c in low for c in creative_kw)


_STEER_REVIEW_KEYWORDS: tuple[str, ...] = (
    "/review",
    "审片",
    "质检",
    "review",
    "检查画面",
    "检查画布",
    "审阅",
    "巡检",
    "critique",
)


def _call_resolve_effort(
    thinking_effort: str,
    *,
    goal: str,
    resume_reason: str | None = None,
    has_media_or_attachments: bool = False,
    has_attachments: bool = False,
    is_wrapup_step: bool = False,
    has_spatial_annotations: bool = False,
    has_assigned_comments: bool = False,
    has_style_cards: bool = False,
    selected_count: int = 0,
    canvas_node_count: int = 0,
    all_generations_succeeded: bool = False,
) -> str:
    resolver_fn = getattr(_ds_llm, "resolve_auto_thinking_effort", None) or resolve_adaptive_deepseek_effort
    sig = inspect.signature(resolver_fn)
    kwargs: dict[str, Any] = {
        "goal": goal,
        "resume_reason": resume_reason,
        "has_media_or_attachments": has_media_or_attachments,
        "is_wrapup_step": is_wrapup_step,
    }
    optional_extra = {
        "has_attachments": has_attachments,
        "has_spatial_annotations": bool(has_spatial_annotations or has_assigned_comments),
        "has_assigned_comments": has_assigned_comments,
        "has_style_cards": has_style_cards,
        "selected_count": selected_count,
        "canvas_node_count": canvas_node_count,
        "all_generations_succeeded": all_generations_succeeded,
    }
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    for k, v in optional_extra.items():
        if accepts_var_kw or k in sig.parameters:
            kwargs[k] = v
    return resolver_fn(thinking_effort, **kwargs)


def _call_prune_observations(
    messages: list[ModelMessage],
    *,
    max_obs_tokens: int = 40_000,
    deps: AgentDeps | None = None,
) -> list[ModelMessage]:
    sig = inspect.signature(prune_large_run_observations)
    kwargs: dict[str, Any] = {}
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if deps is not None:
        if accepts_var_kw or "explicit_character_ids" in sig.parameters:
            kwargs["explicit_character_ids"] = getattr(deps, "explicit_character_ids", None)
        if accepts_var_kw or "character_cards" in sig.parameters:
            kwargs["character_cards"] = getattr(deps, "character_cards", None)
        loaded_sk = getattr(deps, "loaded_skills", None)
        if isinstance(loaded_sk, set) and (accepts_var_kw or "on_skill_pruned" in sig.parameters):
            kwargs["on_skill_pruned"] = loaded_sk.clear
    return prune_large_run_observations(messages, max_obs_tokens=max_obs_tokens, **kwargs)


def _compute_guidance_fingerprint(
    *,
    custom_instructions: str,
    user_memories: list[dict[str, Any]],
    folder_memories: list[dict[str, Any]],
    canvas_memories: list[dict[str, Any]],
    learn_from_generations: bool,
    production_bible: Any,
) -> str:
    payload = json.dumps(
        {
            "ci": custom_instructions or "",
            "um": user_memories or [],
            "fm": folder_memories or [],
            "cm": canvas_memories or [],
            "lfg": bool(learn_from_generations),
            "pb": production_bible,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _build_model_override_wake_notice(tr_pl: dict[str, Any] | None) -> str:
    """Format an explicit model-override warning when the user switched models on the Approval Card."""
    payload = dict(tr_pl or {})
    user_ov_m = str(payload.get("user_overrode_model") or "").strip()
    if not user_ov_m:
        return ""
    prev_ov_m = str(payload.get("previous_model_spec") or "").strip()
    return (
        f" 【⚠️ 用户在审批卡手动将模型由 {prev_ov_m or '原模型'} 切换为 {user_ov_m}，"
        "请严格尊重用户选择，本轮严禁擅自改回原模型】"
    )


def _has_kling_creds(m_set_entry: Any) -> bool:
    return bool(
        getattr(m_set_entry, "kling_api_key", None)
        or (
            getattr(m_set_entry, "kling_access_key", None)
            and getattr(m_set_entry, "kling_secret_key", None)
        )
    )


def _build_configured_media_engines_line(m_set_entry: Any) -> str:
    """Render blackboard media engine availability across Volcengine, Bailian, MiniMax, and Kling."""
    has_ark_eng = bool(getattr(m_set_entry, "volcengine_ark_api_key", ""))
    has_ds_audio_eng = bool(getattr(m_set_entry, "dashscope_api_key", None))
    has_ds_eng = bool(has_ds_audio_eng and getattr(m_set_entry, "dashscope_base_url", ""))
    has_sp_eng = bool(
        getattr(m_set_entry, "volcengine_speech_api_key", "")
        or (
            getattr(m_set_entry, "volcengine_speech_app_id", "")
            and getattr(m_set_entry, "volcengine_speech_access_token", "")
        )
    )
    has_volc_icl_eng = bool(
        has_sp_eng and getattr(m_set_entry, "volcengine_icl_speaker_id", None)
    )
    has_mm_eng = bool(getattr(m_set_entry, "minimax_api_key", None))
    has_kl_eng = _has_kling_creds(m_set_entry)

    eng_bits: list[str] = []
    if has_ark_eng:
        eng_bits.append(
            "火山方舟(Seedream生图/Seedance视频/Seed Audio 1.5配乐音效与分轨翻配)"
            "[含 Seedance 2.6 / Seed Evolving]"
        )
    if has_ds_eng:
        eng_bits.append(
            "阿里云百炼(HappyWan/HappyWan Prime 2~45s视频；"
            "高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
            "[含 Wan 3.0 / Wan 2.2 数字人口型 / Qwen-Image 3.0 Pro / Wan 2.7 Image Pro / Qwen 3.8 Omni]"
        )
    elif has_ds_audio_eng:
        eng_bits.append(
            "阿里云百炼语音(高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
            "[仅凭百炼Key亦可用 Wan 3.0 / Wan 3.0 Prime 2~30s视频、"
            "Qwen-Image 3.0 Pro / Wan 2.7 Image Pro 生图、Wan 2.2 数字人口型、Qwen 3.8 Omni]"
        )
    if has_sp_eng:
        eng_bits.append(
            "火山语音(ICL 2.0声音复刻已配 S_ 槽位 / Seed Audio 1.0)"
            if has_volc_icl_eng
            else "火山语音(Seed Audio 1.0；ICL 2.0复刻需配 S_ 槽位)"
        )
    if has_mm_eng:
        eng_bits.append("MiniMax(Speech 2.8 / Music 3.0 / 海螺视频 / M4)")
    if has_kl_eng:
        eng_bits.append("可灵Kling(Kling 3.0 / Omni / 4.5)")

    unavail_bits: list[str] = []
    if eng_bits:
        if not has_ds_eng and not has_ds_audio_eng:
            unavail_bits.append(
                "阿里云百炼(dashscope:happywan / happywan-prime 未配齐百炼 Key 与业务空间域名，"
                "严禁建该模型节点或作为默认执行方案，仅可在补充选项提示用户去个人设置配置)"
            )
        elif has_ds_audio_eng and not has_ds_eng:
            unavail_bits.append(
                "阿里云百炼视频(仅 dashscope:happywan / happywan-prime 需配业务空间域名；"
                "Wan 3.0 / Wan 2.2 S2V / 生图 / CosyVoice v3 仅凭百炼 Key 可直接执行)"
            )
        if not has_ark_eng:
            unavail_bits.append(
                "火山方舟(Seedream/Seedance/Seed Audio 1.5 未配置方舟 Key，不可直接执行生成)"
            )
        if not has_sp_eng:
            unavail_bits.append(
                "火山语音(volcengine:seed-audio-1.0 未配置语音 Key，配音/音效请用方舟 1.5)"
                if has_ark_eng
                else "火山语音(volcengine:seed-audio-1.0 未配置语音 Key)"
            )
    return "已配置媒体引擎: " + (
        " | ".join(eng_bits)
        + (f"；未配置不可直接执行: {' | '.join(unavail_bits)}" if unavail_bits else "")
        if eng_bits
        else "暂未配置生图/视频引擎（派发生成会提示用户去个人设置配置 Key）"
    )


def _infer_thinking_part_origin_provider(resp: ModelResponse, part: ThinkingPart) -> str:
    """Infer canonical provider (`deepseek`, `volcengine`, `dashscope`, `minimax`, `unknown`) of a `ThinkingPart`."""
    p_prov = str(getattr(part, "provider_name", None) or "").strip().lower()
    r_prov = str(getattr(resp, "provider_name", None) or "").strip().lower()
    r_url = str(getattr(resp, "provider_url", None) or "").strip().lower()
    r_model = str(getattr(resp, "model_name", None) or "").strip().lower()
    if "volc" in p_prov or "volc" in r_prov or "volces.com" in r_url:
        return "volcengine"
    if (
        "deepseek" in p_prov
        or "deepseek" in r_prov
        or "deepseek.com" in r_url
        or "deepseek" in r_url
    ):
        return "deepseek"
    if (
        "dashscope" in p_prov
        or "dashscope" in r_prov
        or "dashscope" in r_url
        or "aliyuncs.com" in r_url
    ):
        return "dashscope"
    if (
        "minimax" in p_prov
        or "minimax" in r_prov
        or "minimax" in r_url
        or "minimaxi" in r_url
    ):
        return "minimax"
    if r_model.startswith(("volcengine:", "ark:")) or any(
        k in r_model for k in ("doubao", "seed-", "ep-")
    ):
        return "volcengine"
    if "deepseek" in r_model:
        return "deepseek"
    if "qwen" in r_model or r_model.startswith(("dashscope:", "bailian:")):
        return "dashscope"
    if "minimax" in r_model:
        return "minimax"
    return "unknown"


def _strip_foreign_thinking_parts(
    messages: list[ModelMessage],
    turn_provider: str | None,
) -> list[ModelMessage]:
    """Strip foreign-brain `ThinkingPart`s so switching `deepseek <-> volcengine` never leaks raw `<think>` tags."""
    clean_tp = str(turn_provider or "").strip().lower()
    if not clean_tp or not messages:
        return messages
    cleaned_msgs: list[ModelMessage] = []
    changed_any = False
    for msg in messages:
        if not isinstance(msg, ModelResponse) or not any(
            isinstance(p, ThinkingPart) for p in msg.parts
        ):
            cleaned_msgs.append(msg)
            continue
        kept_parts = []
        dropped = False
        for part in msg.parts:
            if isinstance(part, ThinkingPart):
                origin = _infer_thinking_part_origin_provider(msg, part)
                if origin != clean_tp:
                    dropped = True
                    continue
            kept_parts.append(part)
        if not dropped:
            cleaned_msgs.append(msg)
            continue
        changed_any = True
        if not kept_parts:
            kept_parts = [TextPart(content="")]
        cleaned_msgs.append(dataclasses.replace(msg, parts=kept_parts))
    return cleaned_msgs if changed_any else messages


def _build_dynamic_cross_vendor_recovery_note(
    m_settings: Any,
    *,
    modality: str,
    failed_model: str,
    err_low: str,
    reason_kind: str,
) -> str:
    """Recommend ONLY the user's actually configured alternate engines on vendor failure."""
    if m_settings is None:
        return ""
    has_ark = bool(getattr(m_settings, "volcengine_ark_api_key", ""))
    has_ds_key = bool(getattr(m_settings, "dashscope_api_key", None))
    has_ds_full = bool(has_ds_key and getattr(m_settings, "dashscope_base_url", ""))
    has_mm = bool(getattr(m_settings, "minimax_api_key", None))
    has_kl = _has_kling_creds(m_settings)
    has_sp = bool(
        getattr(m_settings, "volcengine_speech_api_key", "")
        or (
            getattr(m_settings, "volcengine_speech_app_id", "")
            and getattr(m_settings, "volcengine_speech_access_token", "")
        )
    )

    fm_low = str(failed_model or "").strip().lower()
    failed_prov = ""
    if ":" in fm_low:
        failed_prov = fm_low.split(":", 1)[0].strip()
    elif any(k in fm_low or k in err_low for k in ("kling", "可灵")):
        failed_prov = "kling"
    elif any(k in fm_low or k in err_low for k in ("minimax", "hailuo", "海螺", "speech-2", "music-3")):
        failed_prov = "minimax"
    elif any(
        k in fm_low or k in err_low
        for k in ("dashscope", "happywan", "wan3", "wan2", "qwen", "cosyvoice", "百炼")
    ):
        failed_prov = "dashscope"
    elif any(k in fm_low or k in err_low for k in ("seedance", "seedream", "doubao", "seed-audio", "方舟", "volc")):
        failed_prov = "volcengine"

    mod_low = str(modality or "video").strip().lower()
    alts: list[str] = []
    if mod_low == "video":
        if has_ark and failed_prov != "volcengine":
            alts.append("火山方舟 volcengine:doubao-seedance-2-6-261215 / doubao-seedance-2-5-flash")
        is_failed_happywan = "happywan" in fm_low or "happy-wan" in fm_low
        if has_ds_full and failed_prov != "dashscope":
            alts.append("百炼视频 dashscope:wan3.0-video / dashscope:happywan")
        elif has_ds_key and (
            (not has_ds_full and (failed_prov != "dashscope" or is_failed_happywan))
            or (has_ds_full and is_failed_happywan)
        ):
            alts.append("百炼视频 dashscope:wan3.0-video / dashscope:wan3.0-video-prime")
        if has_ds_key and (failed_prov != "dashscope" or "wan2.2-s2v" not in fm_low):
            alts.append("百炼数字人口型 dashscope:wan2.2-s2v（1图+≤20s语音直出说话视频）")
        if has_kl and failed_prov != "kling":
            alts.append("可灵 kling:kling-v3 / kling:kling-v3-omni / kling:kling-4.5-preview")
        if has_mm and failed_prov != "minimax":
            alts.append("海螺 minimax:MiniMax-Hailuo-2.3 / minimax:MiniMax-H3")
    elif mod_low == "image":
        if has_ark and failed_prov != "volcengine":
            alts.append("火山方舟 volcengine:doubao-seedream-5-5-261028 / doubao-seedream-5-0-flash")
        if has_ds_key and failed_prov != "dashscope":
            alts.append("百炼生图 dashscope:wan2.7-image-pro / dashscope:qwen-image-3.0-pro")
    elif mod_low == "audio":
        if has_ark and failed_prov != "volcengine":
            alts.append("火山方舟 volcengine:doubao-seed-audio-1-5-261128")
        if has_mm and failed_prov != "minimax":
            alts.append("MiniMax minimax:speech-2.8-hd（配音） / minimax:music-3.0（歌曲配乐）")
        if has_ds_key and failed_prov != "dashscope":
            alts.append("百炼声音复刻 dashscope:cosyvoice-v3-flash")
        if has_sp and failed_prov != "volcengine":
            alts.append("火山语音 volcengine:seed-audio-1.0")

    if reason_kind == "portrait_privacy":
        if alts:
            return (
                "；④ 当前账号已配置可直接落地的跨平台替代引擎："
                + "、".join(alts)
                + "，可保留原真人参考图用 suggest_replies 询问或切换至上述已配置模型出片！"
            )
        return (
            "（若当前账号未配百炼/可灵/海螺凭证，仅可补充提示配置后可用 HappyWan / Wan 3.0 / 可灵 / 海螺，"
            "严禁直接建无 Key 模型节点）"
        )
    if not alts:
        return ""
    if reason_kind == "task_type_mismatch":
        return (
            "（输入素材槽位组合不被当前模型支持 TaskTypeMismatch：严禁同参数原样重试；"
            f"当前账号已配置可切换引擎：{'、'.join(alts)}）"
        )
    if reason_kind == "quota_or_balance":
        return (
            "（当前厂商账户额度或余额不足：严禁继续重试同一厂商；"
            f"当前账号已配置可切换的跨平台引擎：{'、'.join(alts)}，请建议或切换至已配置引擎继续）"
        )
    if reason_kind == "timeout_or_congestion":
        return (
            "（当前厂商队列拥堵或轮询超时：若无需死等同一模型，"
            f"当前账号已配置可切换的备选引擎：{'、'.join(alts)}）"
        )
    return ""


def _build_generation_critique_question(
    *,
    goal: str,
    done_nodes: list[CanvasNode],
    aliases: AliasRegistry,
    character_cards: list[dict[str, Any]],
    explicit_character_ids: list[str],
) -> str:
    """Build a modality-aware critique prompt for `generation_done` perception."""
    node_summaries: list[str] = []
    batch_nodes = done_nodes[:6]
    has_visual = any(dn.node_type in ("image", "video") for dn in batch_nodes)
    has_audio = any(dn.node_type == "audio" for dn in batch_nodes)
    has_video = any(dn.node_type == "video" for dn in batch_nodes)
    for dn in batch_nodes:
        al = aliases.alias_of(dn.id)
        p_txt = str((dn.config or {}).get("prompt") or (dn.output or {}).get("prompt") or "").strip()
        p_clip = p_txt.replace("\n", " ")[:140]
        node_summaries.append(
            f"- {al}「{dn.title}」({dn.node_type})" + (f" 目标提示词：{p_clip}" if p_clip else "")
        )

    if has_audio and not has_visual:
        return (
            f"请围绕用户目标「{(goal or '')[:220]}」对以下刚生成的音频进行审听质检：\n"
            + "\n".join(node_summaries)
            + "\n审听核查要点：\n"
            + "1. 台词与目标贴合度（逐字核对实际念出的内容是否与目标台词一致、有无吞字漏句；"
            "重点核查是否误把“参考音频/语气要求/重音落在/无配乐”等提示词指令也念了出来）；\n"
            + "2. 音色、情绪与语速节奏（说话人年龄性别质感、情绪张力、语速快慢及句间停顿是否自然匹配目标时长）；\n"
            + "3. 物理声学与首尾静音核查（清晰度、底噪杂音、有效人声真实起止秒数，以及尾部是否拖带异常长静音）。"
        )

    char_names: list[str] = []
    cid_set = set(explicit_character_ids)
    if cid_set and character_cards:
        for cc in character_cards:
            if isinstance(cc, dict) and str(cc.get("id") or "").strip() in cid_set:
                cname = str(cc.get("name") or "").strip().lstrip("@").strip()
                if cname and cname not in char_names:
                    char_names.append(cname)
    char_list_str = "、".join("@" + n for n in char_names[:6])
    char_clause = (
        f"2. `@角色` 一致性核查（重点核对 {char_list_str} 的五官、发型、服饰与关键特征是否一致无走样）；\n"
        if char_names
        else "2. 角色与风格一致性核查（如含人物或固定设定，核对前后特征是否稳定一致）；\n"
    )
    extra_clauses: list[str] = []
    next_idx = 4
    if has_video:
        extra_clauses.append(
            f"{next_idx}. 视频时间线与音画核查（检查动态流畅度、起止帧衔接、有无卡顿/闪烁/黑帧，"
            "以及人声/配乐/音效是否存在且与画面匹配）"
        )
        next_idx += 1
    if has_audio:
        extra_clauses.append(
            f"{next_idx}. 音频节点专项核查（逐字核对台词与目标是否一致、"
            "重点核查是否误把“参考音频/语气要求/重音落在/无配乐”等提示词指令也念了出来，"
            "以及音色情绪节奏、清晰度底噪与首尾静音是否正常）"
        )
    extra_suffix = ("\n" + "；\n".join(extra_clauses) + "。") if extra_clauses else ""
    return (
        f"请围绕用户目标「{(goal or '')[:220]}」对以下刚生成的媒体进行审片质检：\n"
        + "\n".join(node_summaries)
        + "\n审片核查要点：\n"
        + "1. 目标与提示词贴合度（主体、构图、景别、动作与画风是否准确还原预期）；\n"
        + char_clause
        + "3. 瑕疵与文字核查（是否存在畸形肢体、多指、人脸崩坏、乱码/错别字、水印或穿帮）；"
        + extra_suffix
    )


def _find_current_run_suffix_start(
    msgs: list[ModelMessage], saved_prefix_len: int | None
) -> int:
    """Locate the earliest safe `ModelRequest` index where this Run's own messages start."""
    n = len(msgs)
    if n == 0:
        return 0

    def _is_safe_user_request(idx: int) -> bool:
        if idx < 0 or idx >= n:
            return False
        m = msgs[idx]
        return (
            isinstance(m, ModelRequest)
            and any(isinstance(p, UserPromptPart) for p in m.parts)
            and not any(isinstance(p, ToolReturnPart) for p in m.parts)
        )

    if (
        saved_prefix_len is not None
        and 0 < saved_prefix_len < n
        and _is_safe_user_request(saved_prefix_len)
    ):
        return saved_prefix_len

    for i, m in enumerate(msgs):
        if not _is_safe_user_request(i):
            continue
        joined = " ".join(
            str(p.content)
            for p in m.parts
            if isinstance(p, UserPromptPart) and isinstance(p.content, str)
        )
        if "【画布 L1 焦点节点详情" in joined or "【用户当前消息】" in joined:
            return i

    for i in range(n - 1, -1, -1):
        if _is_safe_user_request(i):
            return i
    return 0


async def _call_perceive_media_nodes(
    *,
    db: AsyncSession,
    nodes: list[CanvasNode],
    models: ModelRegistry,
    storage: StorageProvider,
    agent_model_spec: str,
    requester_user_id: str | None,
    aliases: AliasRegistry,
    spatial_annotations: list[dict[str, Any]] | None = None,
    character_cards: list[dict[str, Any]] | None = None,
    explicit_character_ids: list[str] | None = None,
    question: str | None = None,
    deps: Any = None,
    on_item_done: Any = None,
) -> Any:
    sig = inspect.signature(perceive_media_nodes_for_agent)
    kwargs: dict[str, Any] = {
        "db": db,
        "nodes": nodes,
        "models": models,
        "storage": storage,
        "agent_model_spec": agent_model_spec,
        "requester_user_id": requester_user_id,
        "aliases": aliases,
    }
    optional_extra = {
        "spatial_annotations": spatial_annotations,
        "character_cards": character_cards,
        "explicit_character_ids": explicit_character_ids,
        "question": question,
        "deps": deps,
        "on_item_done": on_item_done,
    }
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    for k, v in optional_extra.items():
        if v is not None and (accepts_var_kw or k in sig.parameters):
            kwargs[k] = v
    return await perceive_media_nodes_for_agent(**kwargs)


async def _refresh_presence_and_viewport(
    canvas_id: str,
    req_uid: str | None,
    client_id: str | None,
) -> tuple[set[str], dict[str, float] | None]:
    import app.orchestration.agent_runner as _ar

    presence_entries = await _ar.get_canvas_presence_entries(canvas_id)
    presence_vp: dict[str, float] | None = None
    active_ids: set[str] = set()
    for pe in presence_entries:
        for aid in list(pe.get("active_node_ids") or []):
            if aid:
                active_ids.add(str(aid))
        if pe.get("editing_node_id"):
            active_ids.add(str(pe["editing_node_id"]))
        if pe.get("user_id") == req_uid and (not client_id or pe.get("client_id") == client_id):
            zoom = max(0.1, float(pe.get("zoom") or 1.0))
            vw = float(pe.get("viewport_w") or 1280.0) / zoom
            vh = float(pe.get("viewport_h") or 760.0) / zoom
            vx = -float(pe.get("x") or 0.0) / zoom
            vy = -float(pe.get("y") or 0.0) / zoom
            presence_vp = {
                "x": vx,
                "y": vy,
                "w": vw,
                "h": vh,
                "cx": vx + vw / 2.0,
                "cy": vy + vh / 2.0,
            }
    return active_ids, presence_vp


def _safe_ann_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val if val is not None else default)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _extract_point_norm_pct(pnorm: Any) -> tuple[int, int] | None:
    if not isinstance(pnorm, dict):
        return None
    has_pct = "x_pct" in pnorm or "y_pct" in pnorm
    has_xy = "x" in pnorm or "y" in pnorm
    if not (has_pct or has_xy):
        return None
    if has_pct:
        raw_x = _safe_ann_float(pnorm.get("x_pct", pnorm.get("x", 0.0)))
        raw_y = _safe_ann_float(pnorm.get("y_pct", pnorm.get("y", 0.0)))
        return max(0, min(100, int(round(raw_x)))), max(0, min(100, int(round(raw_y))))
    raw_x = _safe_ann_float(pnorm.get("x", 0.0))
    raw_y = _safe_ann_float(pnorm.get("y", 0.0))
    scale = 100.0 if (0.0 <= raw_x <= 1.0 and 0.0 <= raw_y <= 1.0) else 1.0
    return (
        max(0, min(100, int(round(raw_x * scale)))),
        max(0, min(100, int(round(raw_y * scale)))),
    )


def _extract_point_norm_999(pnorm: Any) -> tuple[int, int] | None:
    if not isinstance(pnorm, dict):
        return None
    has_pct = "x_pct" in pnorm or "y_pct" in pnorm
    has_xy = "x" in pnorm or "y" in pnorm
    if not (has_pct or has_xy):
        return None
    unit_low = str(pnorm.get("unit") or "").strip().lower()
    is_pct_mode = has_pct or unit_low in ("pct", "percent", "%")
    if is_pct_mode:
        raw_x = _safe_ann_float(pnorm.get("x_pct", pnorm.get("x", 0.0)))
        raw_y = _safe_ann_float(pnorm.get("y_pct", pnorm.get("y", 0.0)))
        return (
            min(999, max(0, round((raw_x / 100.0) * 1000.0))),
            min(999, max(0, round((raw_y / 100.0) * 1000.0))),
        )
    raw_x = _safe_ann_float(pnorm.get("x", 0.0))
    raw_y = _safe_ann_float(pnorm.get("y", 0.0))
    scale = 1000.0 if (0.0 <= raw_x <= 1.0 and 0.0 <= raw_y <= 1.0) else 10.0
    return (
        min(999, max(0, round(raw_x * scale))),
        min(999, max(0, round(raw_y * scale))),
    )


def _format_spatial_annotations(raw_annotations: Any) -> str:
    """Format CircleToAgent spatial marks (loops, points, in-image regions, arrows) into Chinese context."""
    if not raw_annotations:
        return ""
    if not isinstance(raw_annotations, list):
        return f"画布圈画标注信息: {_escape_memory_guidance_tags(str(raw_annotations)[:600])}"
    lines: list[str] = []
    for idx, item in enumerate(raw_annotations[:8], start=1):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "loop").strip().lower()
        raw_cmt = re.sub(
            r"\s+",
            " ",
            str(item.get("note") or item.get("comment") or item.get("text") or ""),
        ).strip()[:600]
        cmt = _escape_memory_guidance_tags(raw_cmt)
        cmt_suffix = f" — 备注：「{cmt}」" if cmt else ""
        raw_t_titles = item.get("target_node_titles") or (
            [item["target_node_title"]] if item.get("target_node_title") else []
        )
        t_titles = [
            _escape_memory_guidance_tags(re.sub(r"\s+", " ", str(t)).strip()[:120])
            for t in (raw_t_titles if isinstance(raw_t_titles, list) else [])
            if str(t or "").strip()
        ]
        target_nid = _escape_memory_guidance_tags(
            str(item.get("target_node_id") or item.get("node_id") or "").strip()[:64]
        )
        reg = item.get("region_norm") or item.get("bbox_norm") or item.get("rect_norm")
        if kind == "comment":
            # Defensive fallback for legacy cached clients that pass a canvas comment pin inside `annotations`
            cid_lbl = _escape_memory_guidance_tags(
                str(item.get("comment_id") or item.get("id") or "").strip()[:64]
            )
            cid_part = f" (批注ID: {cid_lbl})" if cid_lbl else ""
            pt_anc = item.get("point_anchor") or item.get("center") or item.get("start")
            if not isinstance(pt_anc, dict) or ("x" not in pt_anc and "y" not in pt_anc):
                pt_anc = item
            cx = int(_safe_ann_float(pt_anc.get("x", 0)))
            cy = int(_safe_ann_float(pt_anc.get("y", 0)))
            target_lbl = (
                f"节点 [{t_titles[0]}]"
                if t_titles
                else (f"节点 ({target_nid})" if target_nid else f"画布位置 ({cx}, {cy})")
            )
            cmt_untrusted = (
                f" — 备注：<external_content type='canvas_comments' untrusted='true'>{cmt}</external_content>"
                if cmt
                else ""
            )
            lines.append(f"- 标注 #{idx} (审片评论{cid_part}): {target_lbl}{cmt_untrusted}")
        elif kind == "arrow":
            src_t = _escape_memory_guidance_tags(
                re.sub(r"\s+", " ", str(item.get("source_node_title") or "")).strip()[:120]
            )
            src_nid = _escape_memory_guidance_tags(
                str(item.get("source_node_id") or "").strip()[:64]
            )
            src_lbl = (
                f"来源节点 [{src_t}]"
                if src_t
                else (f"来源节点 ({src_nid})" if src_nid else "起点空白处")
            )
            end_pt = item.get("end") or item.get("point_anchor") or {}
            if not isinstance(end_pt, dict):
                end_pt = {}
            end_x = int(_safe_ann_float(end_pt.get("x", 0)))
            end_y = int(_safe_ann_float(end_pt.get("y", 0)))
            dst_t = (
                "目标节点 " + "、".join(f"[{t}]" for t in t_titles)
                if t_titles
                else (
                    f"目标节点 ({target_nid})"
                    if target_nid
                    else f"画布空白坐标 ({end_x}, {end_y})"
                )
            )
            arrow_hint = (
                "（箭头起点通常表示参考/来源元素，终点表示要修改、应用或生成的目标对象/位置）"
                if (src_t or src_nid)
                else ""
            )
            lines.append(f"- 标注 #{idx} (箭头指向): 从 {src_lbl} 指向 {dst_t}{cmt_suffix}{arrow_hint}")
        elif kind == "point":
            pnorm_pct = _extract_point_norm_pct(item.get("point_norm"))
            pnorm_999 = _extract_point_norm_999(item.get("point_norm"))
            pt_anc = item.get("point_anchor") or item.get("center") or item.get("start") or {}
            target_lbl = (
                f"节点 [{t_titles[0]}]"
                if t_titles
                else (f"节点 ({target_nid})" if target_nid else "")
            )
            if pnorm_pct is not None:
                px_pct, py_pct = pnorm_pct
                native_pt = (
                    f"，原生坐标：<point>{pnorm_999[0]} {pnorm_999[1]}</point>"
                    if pnorm_999 is not None
                    else ""
                )
                loc_str = (
                    f"{target_lbl} 画面内点选位置 (左起 {px_pct}%, 上起 {py_pct}%{native_pt})"
                    if target_lbl
                    else f"画面内点选位置 (左起 {px_pct}%, 上起 {py_pct}%{native_pt})"
                )
                lines.append(f"- 标注 #{idx} (定点指画): {loc_str}{cmt_suffix}")
            elif target_lbl:
                coord_bit = ""
                if isinstance(pt_anc, dict) and ("x" in pt_anc or "y" in pt_anc):
                    cx = int(_safe_ann_float(pt_anc.get("x", 0)))
                    cy = int(_safe_ann_float(pt_anc.get("y", 0)))
                    coord_bit = f" (画布坐标 ({cx}, {cy}))"
                lines.append(f"- 标注 #{idx} (定点指画): 点中了 {target_lbl}{coord_bit}{cmt_suffix}")
            else:
                if not isinstance(pt_anc, dict) or ("x" not in pt_anc and "y" not in pt_anc):
                    pt_anc = item
                cx = int(_safe_ann_float(pt_anc.get("x", 0)))
                cy = int(_safe_ann_float(pt_anc.get("y", 0)))
                lines.append(f"- 标注 #{idx} (空白处定点): 目标落点坐标约 ({cx}, {cy}){cmt_suffix}")
        elif isinstance(reg, dict) and (t_titles or target_nid):
            raw_rx = _safe_ann_float(reg.get("x", 0))
            raw_ry = _safe_ann_float(reg.get("y", 0))
            raw_rw = _safe_ann_float(reg.get("w", 0))
            raw_rh = _safe_ann_float(reg.get("h", 0))
            r_scale = 100.0 if max(raw_rx, raw_ry, raw_rw, raw_rh) <= 1.0 else 1.0
            rx = max(0, min(100, int(round(raw_rx * r_scale))))
            ry = max(0, min(100, int(round(raw_ry * r_scale))))
            rw = max(0, min(100 - rx, int(round(raw_rw * r_scale))))
            rh = max(0, min(100 - ry, int(round(raw_rh * r_scale))))
            norm_s = 1.0 if max(raw_rx, raw_ry, raw_rw, raw_rh) <= 1.0 else 0.01
            bx1 = max(0, min(999, int(round(raw_rx * norm_s * 1000.0))))
            by1 = max(0, min(999, int(round(raw_ry * norm_s * 1000.0))))
            bx2 = max(bx1, min(999, int(round((raw_rx + raw_rw) * norm_s * 1000.0))))
            by2 = max(by1, min(999, int(round((raw_ry + raw_rh) * norm_s * 1000.0))))
            target_lbl = f"节点 [{t_titles[0]}] " if t_titles else "目标图像节点 "
            mask_ready_hint = (
                "（局部重绘蒙版已就绪：新建连线至该图的下游 image 节点或直接对该节点调用 generate，"
                "系统将自动应用该局部选区蒙版重绘）"
            )
            lines.append(
                f"- 标注 #{idx} (图内局部圈选): {target_lbl}画面局部区域 "
                f"(左起 {rx}%~{rx + rw}%, 上起 {ry}%~{ry + rh}%，"
                f"原生坐标：<bbox>{bx1} {by1} {bx2} {by2}</bbox>){cmt_suffix}{mask_ready_hint}"
            )
        elif t_titles:
            joined_t = "、".join(f"[{t}]" for t in t_titles[:6])
            lines.append(f"- 标注 #{idx} (圈选节点): 框中了 {joined_t}{cmt_suffix}")
        else:
            ctr = item.get("point_anchor") or item.get("center") or item.get("start")
            if not isinstance(ctr, dict) or ("x" not in ctr and "y" not in ctr):
                ctr = item
            cx = int(_safe_ann_float(ctr.get("x", 0)))
            cy = int(_safe_ann_float(ctr.get("y", 0)))
            lines.append(f"- 标注 #{idx} (空白处画圈): 目标落点中心约 ({cx}, {cy}){cmt_suffix}")
    return ("【画布空间圈画/箭头标注】\n" + "\n".join(lines)) if lines else ""


def _infer_attachment_modality(att: dict[str, Any]) -> str | None:
    raw_t = str(att.get("node_type") or att.get("media_type") or att.get("type") or "").strip().lower()
    if raw_t in ("image", "video", "audio"):
        return raw_t
    mime = str(att.get("mime_type") or "").strip().lower()
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    url = str(att.get("url") or att.get("public_url") or "").strip()
    if url:
        guessed = _detect_mime_type(None, hint_mime=mime, url=url)
        if guessed.startswith("image/"):
            return "image"
        if guessed.startswith("video/"):
            return "video"
        if guessed.startswith("audio/"):
            return "audio"
        if not mime:
            return "image"
    return None


def _prepare_attachments_for_turn(
    attachments: list[dict[str, Any]],
    *,
    existing_nodes: list[CanvasNode],
    canvas_id: str,
    aliases: AliasRegistry,
    start_index: int = 0,
) -> tuple[list[str], list[CanvasNode], str]:
    """Deduplicate canvas-backed attachments vs transient unmaterialized attachments."""
    if not attachments:
        return [], [], ""
    by_id = {n.id: n for n in existing_nodes}
    matched_ids: list[str] = []
    transient_nodes: list[CanvasNode] = []
    att_lines: list[str] = []
    has_unmaterialized = False

    for offset, a in enumerate(attachments[:6]):
        if not isinstance(a, dict):
            continue
        i = start_index + offset
        name = str(a.get("name") or a.get("title") or "图片")
        mime = str(a.get("mime_type") or "")
        att_nid = str(a.get("node_id") or "").strip()
        att_id = str(a.get("id") or a.get("asset_id") or "").strip()
        att_meta_bits = [f"attachment_index={i}"]
        if att_id:
            att_meta_bits.append(f"asset_id={att_id}")
        att_meta_tag = ", ".join(att_meta_bits)
        nd = by_id.get(att_nid) if att_nid else None
        if nd is not None:
            if nd.id not in matched_ids:
                matched_ids.append(nd.id)
            att_lines.append(
                f"- 附件 #{i} ({att_meta_tag}): {name} → 已在画布创建参考节点 "
                f"{aliases.alias_of(nd.id)}「{nd.title}」（无需重复调用 create_node；"
                f"入库/建角色卡可直接传 attachment_index={i}）"
            )
        else:
            has_unmaterialized = True
            att_lines.append(
                f"- 附件 #{i} ({att_meta_tag}): {name} ({mime or 'image'}) → "
                f"可用 create_node(attachment_index={i}) 落到画布（入库/建角色卡亦可直传 attachment_index={i}）"
            )
            att_url = str(a.get("url") or a.get("public_url") or "").strip()
            modality = _infer_attachment_modality(a) if att_url else None
            if att_url and modality in ("image", "video", "audio"):
                out_dict: dict[str, Any] = {"url": att_url, "mime_type": a.get("mime_type")}
                if a.get("object_key"):
                    out_dict["object_key"] = a.get("object_key")
                if a.get("thumbnail_url"):
                    out_dict["thumbnail_url"] = a.get("thumbnail_url")
                transient_nodes.append(
                    CanvasNode(
                        id=att_nid or f"att_{i}",
                        canvas_id=canvas_id,
                        node_type=modality,
                        title=name[:200],
                        status="done",
                        output=out_dict,
                    )
                )

    if not att_lines:
        return matched_ids, transient_nodes, ""
    header = (
        "【用户本轮附带上传文件（可用 create_node(attachment_index=i) 落到画布）】"
        if has_unmaterialized
        else "【用户本轮附带上传文件】"
    )
    return matched_ids, transient_nodes, header + "\n" + "\n".join(att_lines)


def _format_queued_steers_notes(
    steers: list[dict[str, Any]],
    *,
    existing_nodes: list[CanvasNode],
    canvas_id: str,
    deps: AgentDeps,
) -> tuple[list[str], list[str], list[CanvasNode]]:
    """Format queued mid-run steers, surfacing newly selected nodes, attachments, annotations & character_ids."""
    by_id = {n.id: n for n in existing_nodes}
    char_name_by_id: dict[str, str] = {}
    for card in list(getattr(deps, "character_cards", None) or []):
        if isinstance(card, dict):
            cid_k = str(card.get("id") or "").strip()
            cname_v = str(card.get("name") or "").strip()
            if cid_k and cname_v:
                char_name_by_id[cid_k] = cname_v
    lines: list[str] = []
    steer_focus_ids: list[str] = []
    steer_transient_nodes: list[CanvasNode] = []

    for s in steers:
        txt = str(s.get("content") or "").strip()
        sel_labels: list[str] = []
        for raw_sid in list(s.get("selected_node_ids") or []):
            sid_s = str(raw_sid or "").strip()
            if not sid_s:
                continue
            if sid_s not in deps.selected_node_ids:
                deps.selected_node_ids.append(sid_s)
            if sid_s not in steer_focus_ids:
                steer_focus_ids.append(sid_s)
            al = deps.aliases.alias_of(sid_s)
            nd_s = by_id.get(sid_s)
            sel_labels.append(f"{al}「{nd_s.title}」" if nd_s is not None else al)

        s_atts = [a for a in list(s.get("attachments") or [])[:6] if isinstance(a, dict)]
        att_note_str = ""
        if s_atts:
            base_idx = len(deps.attachments)
            deps.attachments.extend(s_atts)
            matched_ids, trans_nds, att_blk = _prepare_attachments_for_turn(
                s_atts,
                existing_nodes=existing_nodes,
                canvas_id=canvas_id,
                aliases=deps.aliases,
                start_index=base_idx,
            )
            for mid in matched_ids:
                if mid not in deps.selected_node_ids:
                    deps.selected_node_ids.append(mid)
                if mid not in steer_focus_ids:
                    steer_focus_ids.append(mid)
            steer_transient_nodes.extend(trans_nds)
            att_body_lines = [ln.lstrip("- ").strip() for ln in att_blk.splitlines()[1:] if ln.strip()]
            if att_body_lines:
                att_note_str = "；".join(att_body_lines)

        s_anns = [a for a in list(s.get("annotations") or [])[:10] if isinstance(a, dict)]
        ann_note_str = ""
        if s_anns:
            for ann in s_anns:
                for raw_ann_nid in (
                    ann.get("source_node_id"),
                    ann.get("target_node_id"),
                    ann.get("node_id"),
                    *list(ann.get("target_node_ids") or []),
                ):
                    anid_s = str(raw_ann_nid or "").strip()
                    if anid_s and anid_s not in steer_focus_ids:
                        steer_focus_ids.append(anid_s)
            ann_blk = _format_spatial_annotations(s_anns)
            ann_body_lines = [
                ln.lstrip("- ").strip() for ln in ann_blk.splitlines()[1:] if ln.strip()
            ]
            ann_note_str = "；".join(ann_body_lines) if ann_body_lines else f"{len(s_anns)} 处画布圈画标注"

        char_labels: list[str] = []
        for raw_cid in list(s.get("character_ids") or []):
            cid_s = str(raw_cid or "").strip()
            if not cid_s:
                continue
            if cid_s not in deps.explicit_character_ids:
                deps.explicit_character_ids.append(cid_s)
            cname = char_name_by_id.get(cid_s)
            char_labels.append(f"@{cname}" if cname else cid_s)

        style_steer_titles: list[str] = []
        valid_steer_style_ids: list[str] = []
        for raw_stid in list(s.get("style_card_ids") or [])[:3]:
            stid_s = str(raw_stid or "").strip()
            if stid_s:
                if stid_s not in valid_steer_style_ids:
                    valid_steer_style_ids.append(stid_s)
                if stid_s in deps.explicit_style_card_ids:
                    deps.explicit_style_card_ids.remove(stid_s)
                deps.explicit_style_card_ids.append(stid_s)
        deps.explicit_style_card_ids = deps.explicit_style_card_ids[-3:]
        for raw_st_lbl in list(s.get("style_titles") or [])[:3]:
            st_lbl_s = (
                _escape_memory_guidance_tags(str(raw_st_lbl or ""))
                .replace("\r", " ")
                .replace("\n", " ")
                .replace("「", "[")
                .replace("」", "]")
                .replace("|", "/")
                .strip()
            )
            st_lbl_s = re.sub(r"\s+", " ", st_lbl_s)
            if st_lbl_s and st_lbl_s not in style_steer_titles:
                style_steer_titles.append(st_lbl_s)
        if not style_steer_titles and valid_steer_style_ids:
            for stid_s in valid_steer_style_ids:
                b_card = get_builtin_style_card(stid_s)
                fallback_lbl = b_card.title if b_card is not None else "已选参考风格卡"
                if fallback_lbl not in style_steer_titles:
                    style_steer_titles.append(fallback_lbl)

        s_cids = [
            str(cid).strip()
            for cid in list(s.get("comment_ids") or [])[:20]
            if str(cid or "").strip()
        ]
        for scid in s_cids:
            if scid not in deps.assigned_comment_ids:
                deps.assigned_comment_ids.append(scid)
        if s_cids:
            deps.assigned_comment_ids = deps.assigned_comment_ids[-50:]

        seg_bits: list[str] = []
        if txt:
            seg_bits.append(txt)
        if style_steer_titles:
            seg_bits.append("本轮指定参考风格: " + "、".join(f"「{t}」" for t in style_steer_titles))
        if sel_labels:
            seg_bits.append("新选中节点: " + "、".join(sel_labels))
        if char_labels:
            seg_bits.append("指定角色: " + "、".join(char_labels))
        if s_cids:
            seg_bits.append(
                "指派审片批注ID: "
                + "、".join(_escape_memory_guidance_tags(c) for c in s_cids)
            )
        if ann_note_str:
            seg_bits.append("画布标注: " + ann_note_str)
        if att_note_str:
            seg_bits.append("附带文件: " + att_note_str)
        if seg_bits:
            lines.append("- " + " | ".join(seg_bits))

    return lines, steer_focus_ids, steer_transient_nodes


_NON_RETRYABLE_LLM_ERR_TOKENS: tuple[str, ...] = (
    "401",
    "402",
    "unauthorized",
    "invalid_api_key",
    "invalidapikey",
    "invalidaccountstatus",
    "insufficient",
    "setlimitexceeded",
    "accountquotaexceeded",
    "agentplanquotaexceeded",
    "modelaccounttpdratelimitexceeded",
    "doubaosearchfreequotaexceeded",
    "freetrialquota",
    "free trial quota",
    "accountoverdue",
    "serviceoverdue",
    "balancenotenough",
    "insufficientquota",
    "arrearage",
    "modelnotopen",
    "servicenotopen",
)


def _classify_llm_error(
    exc: Exception,
    *,
    turn_provider: str | None = None,
    turn_model_id: str | None = None,
) -> tuple[str | None, str]:
    msg = str(exc)
    low = msg.lower()
    tp = str(turn_provider or "").strip().lower()
    if tp == "volcengine" or (
        not tp and any(k in low for k in ("volcengine", "volces.com", "火山方舟", "doubao"))
    ):
        vendor_label = "火山方舟"
    elif tp in ("dashscope", "bailian") or (
        not tp and any(k in low for k in ("dashscope", "阿里云百炼"))
    ):
        vendor_label = "阿里云百炼"
    elif tp == "minimax" or (not tp and "minimax" in low):
        vendor_label = "MiniMax"
    else:
        vendor_label = "DeepSeek"

    if vendor_label == "火山方舟":
        eff_mid = str(turn_model_id or getattr(exc, "model_name", "") or "").strip()
        translated = translate_volcengine_error(exc, model_id=eff_mid)
        if translated is not None:
            if any(
                k in low
                for k in (
                    "401",
                    "unauthorized",
                    "authenticationerror",
                    "invalid_api_key",
                    "invalidapikey",
                    "invalidaccountstatus",
                )
            ):
                mapped_code = "invalid_api_key"
            elif (
                any(
                    k in low
                    for k in (
                        "402",
                        "setlimitexceeded",
                        "accountquotaexceeded",
                        "agentplanquotaexceeded",
                        "doubaosearchfreequotaexceeded",
                        "freetrialquota",
                        "free trial quota",
                        "accountoverdue",
                        "serviceoverdue",
                        "balancenotenough",
                        "insufficientquota",
                        "insufficient",
                        "arrearage",
                        "balance",
                    )
                )
                or (
                    "quotaexceeded" in low
                    and "the request has exceeded the quota" not in low
                )
            ):
                mapped_code = "insufficient_balance"
            else:
                mapped_code = "agent_runtime_error"
            return mapped_code, str(translated)

    if "401" in low or "unauthorized" in low or "invalid_api_key" in low or "authentication" in low:
        return (
            "invalid_api_key",
            f"{vendor_label} API Key 无效或已失效，请前往「个人设置」检查更新。",
        )
    if "402" in low or "insufficient" in low or "balance" in low or "arrearage" in low:
        return "insufficient_balance", f"{vendor_label} 账号余额不足，请充值后重试。"
    if "failed to download image" in low:
        return "media_download_error", "参考图片外链无法被云端模型拉取，请重新上传本地图片到画布后重试。"
    return "agent_runtime_error", f"执行遇到异常：{msg[:300]}"


def _is_retryable_llm_error(exc: Exception) -> bool:
    low = str(exc).lower()
    if any(k in low for k in _NON_RETRYABLE_LLM_ERR_TOKENS):
        return False
    return any(
        k in low for k in ("429", "500", "502", "503", "504", "timeout", "timed out", "connection")
    )


def _is_context_overflow_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(
        k in low
        for k in (
            "context_length_exceeded",
            "context_window_exceeded",
            "outofcontexterror",
            "exceed max message tokens",
            "maximum context length",
            "context window",
            "prompt is too long",
        )
    )


def _compute_retry_delay_sec(exc: Exception, attempt: int) -> float:
    base = 1.5 * (2 ** max(0, attempt - 1))
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            try:
                base = min(60.0, max(0.2, float(str(ra).strip())))
            except ValueError:
                pass
    return base * random.uniform(0.85, 1.15)


def _build_dangling_tool_return_text(
    tc: ToolCallPart,
    executed_tool_calls: dict[str, str],
    resume_reason: str | None,
) -> str:
    tc_id = str(tc.tool_call_id or "")
    if tc_id and tc_id in executed_tool_calls:
        return (
            f"TOOL_ALREADY_EXECUTED: {executed_tool_calls[tc_id]}\n"
            "（该操作已完成落盘，请勿重复调用！）"
        )
    if resume_reason in (
        "waiting_generation",
        "generation_done",
        "waiting_approval",
        "approval_rejected",
        "approval_replaced",
        "user_steer",
    ):
        return "[已挂起或中断，现恢复执行]"
    return (
        "[工具调用因服务中断未记录最终返回（TOOL_OUTCOME_UNKNOWN）。"
        "若该操作为生图/生视频/改节点等有副作用或扣费操作，请先核对下方最新画布黑板状态，"
        "严禁盲目重复派发！只读查询可按需重试。]"
    )


async def _finalize_thread_context_meter(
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
) -> tuple[dict[str, Any] | None, bool, int]:
    """Record provider-anchored input/zone23 token baselines and compute `context_usage` + `should_bg`."""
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
    valid_msgs = [
        m
        for m in all_msgs
        if m.sender_role in ("user", "assistant") and _has_renderable_history_content(m)
    ]
    canvas_obj = await db.scalar(
        select(Canvas).where(Canvas.id == canvas_id).execution_options(populate_existing=True)
    )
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
            _format_user_history_message(m)
            if m.sender_role == "user"
            else _format_folded_assistant_message(m)
        )
        for m in active_msgs
    )
    reply_toks = estimate_tokens_from_text((reply_text or "").strip())
    z23_after = z23_at_call + reply_toks

    def _upd(cur: dict[str, Any]) -> dict[str, Any]:
        nxt = dict(cur)
        nxt["last_tokens"] = z23_after
        if latest_input_tokens > 0:
            nxt["anchor_input_tokens"] = latest_input_tokens
            nxt["anchor_zone23_tokens"] = z23_at_call
        proj, _, _ = project_thread_context_tokens(
            z23_after, nxt, has_messages=bool(valid_msgs or reply_toks > 0)
        )
        nxt["last_input_tokens"] = proj
        if latest_cache_hit_rate is not None:
            nxt["last_cache_hit_rate"] = latest_cache_hit_rate
        return nxt

    updated = await _atomic_update_thread_summary(db, canvas_id, thread_id, _upd)
    summary_now = str(updated.get("summary") or summary_text)
    compacted_cnt = int(updated.get("compacted_count") or fallback_compacted_count)
    proj_tokens, _, _ = project_thread_context_tokens(
        z23_after, updated, has_messages=bool(valid_msgs or reply_toks > 0)
    )

    sim_msgs = list(active_msgs)
    if reply_toks > 0:
        sim_msgs.append(Message(thread_id=thread_id, sender_role="assistant", content=reply_text))
    to_compact_cand, _ = _split_by_keep_recent_tokens(sim_msgs, spec["keep_recent_tokens"])
    pending_existing = dict(updated.get("pending_compaction") or {})
    has_valid_pending = bool(
        pending_existing.get("summary")
        and float(pending_existing.get("covered_until_ts") or 0.0)
        > float(updated.get("covered_until_ts") or 0.0)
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


def _set_run_status_clean(run: Any, status: str) -> None:
    """Sync in-memory `run.status` without marking the SQLAlchemy ORM row dirty on `db`."""
    if hasattr(run, "_sa_instance_state"):
        set_committed_value(run, "status", status)
    else:
        run.status = status


async def _conclude_run(
    *,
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
    extra_state: dict[str, Any] | None = None,
) -> bool:
    """Atomically finalize an AgentRun (verifying `lease_epoch` BEFORE inserting Message or emitting SSE)."""
    import app.orchestration.agent_runner as _ar

    clean_reply, entity_links = _sanitize_reply_with_entity_links(reply_text.strip(), deps.aliases)
    is_err = (status == "failed") or bool(error_code)
    target_run_id = str(deps.run_id or run.id)

    still_owner, _ = await _persist_run_state(
        target_run_id,
        deps,
        prune_messages=True,
        lease_epoch=lease_epoch,
        new_status=status,
        new_summary=clean_reply[:400] or deps.goal[:200],
        extra_state=extra_state,
    )
    if not still_owner:
        return False

    changeset_summary = summarize_changeset(deps.changeset)

    refreshed_run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.id == target_run_id)
        .execution_options(populate_existing=True)
    )
    if refreshed_run is None:
        return False
    run = refreshed_run
    latest_confirmations = list(
        (refreshed_run.state or {}).get("pending_confirmations") or deps.pending_confirmations
    )
    folded_log = _build_folded_action_log(
        deps.changeset,
        deps.steps,
        latest_confirmations,
    )
    conclude_canvas_id = str(deps.canvas_id or refreshed_run.canvas_id)
    conclude_thread_id = deps.thread_id or refreshed_run.thread_id

    cur_node_ids = list(
        (
            await db.scalars(
                select(CanvasNode.id)
                .where(CanvasNode.canvas_id == conclude_canvas_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )

    msg_id = ""
    cost_dict = deps.cost.to_dict()
    thread_alive = bool(conclude_thread_id and clean_reply) and await _thread_still_exists(
        db, conclude_thread_id
    )
    if thread_alive and conclude_thread_id and clean_reply:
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
                "steps": deps.steps,
                "changeset_summary": changeset_summary,
                "folded_action_log": folded_log,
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
        msg.metadata_json["estimated_tokens"] = estimate_tokens_from_text(
            _format_folded_assistant_message(msg)
        )
        db.add(msg)
        await db.commit()
        msg_id = msg.id

    if thread_alive and conclude_thread_id and clean_reply:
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
                    "steps": deps.steps,
                    "changeset_summary": changeset_summary,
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

    term_event = (
        "run.failed"
        if status == "failed"
        else "run.stopped"
        if status == "cancelled"
        else "run.completed"
    )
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
                "error": clean_reply if status == "failed" else None,
                "error_code": error_code if status == "failed" else None,
                "message_id": msg_id or None,
                "entity_links": entity_links,
            },
        ),
    )

    if should_bg_compact and conclude_thread_id:
        schedule_background_precompact(
            session_factory=_ar.get_session_factory(),
            canvas_id=conclude_canvas_id,
            thread_id=conclude_thread_id,
            models=deps.models,
            model_spec=bg_compact_model_spec or deps.agent_model,
            user_cache_key=user_cache_key,
        )

    # If steers arrived right as this Run completed or failed (not explicit cancel), drain & spawn a follow-up Run!
    if status in ("completed", "failed"):
        async with _fresh_db_scope(db) as sdb:
            stmt = select(AgentRun).where(AgentRun.id == target_run_id).execution_options(populate_existing=True)
            if sdb.bind is not None and getattr(sdb.bind.dialect, "name", "") == "postgresql":
                stmt = stmt.with_for_update()
            fresh_r = await sdb.scalar(stmt)
            if fresh_r is not None:
                st = dict(fresh_r.state or {})
                leftover = list(st.get("queued_steers") or [])
                if leftover:
                    st["queued_steers"] = []
                    fresh_r.state = st
                    flag_modified(fresh_r, "state")
                    combined_goal = "\n".join(
                        str(x.get("content") or "") for x in leftover if x.get("content")
                    ).strip()
                    cfg = dict(st.get("run_config") or {})
                    steer_uid = leftover[-1].get("user_id") or cfg.get("requester_user_id")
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
                            leftover_focused = _sanitize_focused_node_ids(
                                x.get("focused_node_ids")
                            )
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

                    if (
                        combined_goal
                        or leftover_atts
                        or leftover_anns
                        or leftover_chars
                        or leftover_style_ids
                        or leftover_comment_ids
                    ):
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
                                        else (
                                            "请按指定的角色卡继续处理"
                                            if leftover_chars
                                            else "请按指定的参考风格继续创作"
                                        )
                                    )
                                )
                            )
                        )
                        next_cfg = {
                            **cfg,
                            "requester_user_id": steer_uid,
                            "trigger_message_id": (
                                steer_mids[-1] if steer_mids else cfg.get("trigger_message_id")
                            ),
                            "steered_message_ids": steer_mids,
                            "selected_node_ids": leftover_sel or cfg.get("selected_node_ids") or [],
                            "focused_node_ids": (
                                leftover_focused
                                if has_leftover_focused
                                else _sanitize_focused_node_ids(cfg.get("focused_node_ids"))
                            ),
                            "character_ids": leftover_chars or cfg.get("character_ids") or [],
                            "style_card_ids": leftover_style_ids,
                            "comment_ids": leftover_comment_ids,
                            "attachments": leftover_atts,
                            "annotations": leftover_anns,
                            "point_anchor": leftover_pt
                            if leftover_pt is not None
                            else cfg.get("point_anchor"),
                            "viewport_rect": leftover_vp
                            if leftover_vp is not None
                            else cfg.get("viewport_rect"),
                        }
                        follow_state: dict[str, Any] = {"run_config": next_cfg}
                        if st.get("client_ip"):
                            follow_state["client_ip"] = st["client_ip"]
                        follow_canvas_id = str(fresh_r.canvas_id or conclude_canvas_id)
                        follow_thread_id = fresh_r.thread_id or conclude_thread_id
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
                                    select(AgentSpecVersion.id).where(
                                        AgentSpecVersion.id == cand_spec_ver_id
                                    )
                                )
                                follow_run_kwargs["agent_spec_version_id"] = (
                                    str(spec_exists) if spec_exists else None
                                )
                            else:
                                follow_run_kwargs["agent_spec_version_id"] = None
                        follow_run = AgentRun(**follow_run_kwargs)
                        sdb.add(follow_run)
                        await sdb.commit()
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
                    else:
                        await sdb.commit()
    return True


async def run_canvas_agent_session(
    *,
    db: AsyncSession,
    run: AgentRun,
    models: ModelRegistry,
    storage: StorageProvider,
    requester_user_id: str | None = None,
    resume_reason: str | None = None,
    allow_sandbox: bool = False,
    override_model: Any = None,
) -> dict[str, Any]:
    """Drive the Unified Canvas Agent via streaming `agent.iter()` with suspend/wake, budget & lease guard."""
    import app.orchestration.agent_runner as _ar

    run_id = str(run.id)

    # Lightweight status check BEFORE acquiring lease so terminal runs are never resurrected
    # without fetching multi-MB `AgentRun.state` JSONB prematurely.
    fresh_status = await db.scalar(select(AgentRun.status).where(AgentRun.id == run_id))
    if fresh_status is None:
        return {"status": "not_found", "run_id": run_id}
    if fresh_status in TERMINAL_RUN_STATUSES:
        return {"status": str(fresh_status), "run_id": run_id}

    lease_owner = str(uuid.uuid4())
    acquired = await _ar.acquire_run_lease(run_id, lease_owner, ttl_seconds=90)
    if not acquired:
        return {"status": "lease_busy", "run_id": run_id}

    stop_hb = asyncio.Event()
    lease_lost = asyncio.Event()
    hb_task: asyncio.Task[None] | None = None
    wall_t0 = time.perf_counter()

    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"

    audit_stack = contextlib.ExitStack()
    turn_audit: AuditHandle | None = None
    turn_audit_status = "success"
    turn_audit_error: BaseException | str | None = None
    turn_audit_error_code: str | None = None
    turn_audit_output_text = ""
    turn_audit_outcome = "completed"
    audit_total_in = 0
    audit_total_cache = 0
    audit_total_out = 0
    audit_total_reasoning = 0
    audit_total_audio_in = 0
    audit_total_audio_cache = 0
    audit_total_video_in = 0
    audit_total_video_cache = 0
    audit_vendor_req_ids: list[str] = []
    audit_called_tools: list[str] = []
    audit_step_count = 0
    audit_attempts = 0

    try:
        # Re-read under lease & increment monotonic `lease_epoch` inside `try/finally`!
        async with _fresh_db_scope(db) as init_db:
            stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
            if is_pg:
                stmt = stmt.with_for_update()
            locked_r = await init_db.scalar(stmt)
            if locked_r is None or locked_r.status in TERMINAL_RUN_STATUSES:
                return {"status": locked_r.status if locked_r else "not_found", "run_id": run_id}
            prev_run_status = str(locked_r.status or "")
            state = dict(locked_r.state or {})
            lease_epoch = int(state.get("lease_epoch") or 0) + 1
            state["lease_epoch"] = lease_epoch
            state["heartbeat_at"] = datetime.now(UTC).isoformat()
            locked_r.state = state
            locked_r.status = "running"
            flag_modified(locked_r, "state")
            locked_goal = locked_r.goal
            locked_canvas_id = locked_r.canvas_id
            locked_thread_id = locked_r.thread_id
            await init_db.commit()

        if is_pg:
            # Sync in-memory `run` attributes without dirtying the ORM row or issuing a 3rd full
            # `SELECT * FROM agent_runs` round-trip.
            try:
                set_committed_value(run, "status", "running")
                set_committed_value(run, "state", state)
                set_committed_value(run, "goal", locked_goal)
                set_committed_value(run, "canvas_id", locked_canvas_id)
                set_committed_value(run, "thread_id", locked_thread_id)
            except Exception:
                re_run = await db.scalar(
                    select(AgentRun)
                    .where(AgentRun.id == run_id)
                    .execution_options(populate_existing=True)
                )
                if re_run is None:
                    return {"status": "not_found", "run_id": run_id}
                run = re_run

        run_cfg = dict(state.get("run_config") or {})
        req_uid = requester_user_id or run_cfg.get("requester_user_id")
        if state.get("pending_wake_reason") in (
            "generation_done",
            "approval_rejected",
            "approval_replaced",
            "user_steer",
        ) and resume_reason in (
            None,
            "crash_recovery",
        ):
            resume_reason = str(state["pending_wake_reason"])
        elif state.get("resume_prompt") and resume_reason is None:
            resume_reason = "approval_rejected"

        user = (
            await db.scalar(
                select(User).where(User.id == req_uid).execution_options(populate_existing=True)
            )
            if req_uid
            else None
        )
        user_prefs = dict(user.preferences or {}) if user else {}
        trigger_msg_id = run_cfg.get("trigger_message_id")
        latest_user_msg = None
        if trigger_msg_id:
            latest_user_msg = await db.get(Message, str(trigger_msg_id))
        elif run.thread_id:
            latest_user_msg = await db.scalar(
                select(Message)
                .where(Message.thread_id == run.thread_id, Message.sender_role == "user")
                .order_by(Message.created_at.desc())
            )
        msg_meta = dict(latest_user_msg.metadata_json or {}) if latest_user_msg else {}

        configured_agent_model = str(run_cfg.get("model") or "").strip() or (
            (str(models.default_spec("agent") or "").strip() or None)
            if getattr(models, "allow_unrestricted_agent_models", False)
            else None
        )
        effective_preflight_agent_model = (
            (
                str(run_cfg.get("model") or "").strip()
                if resume_reason in ("user_steer", "approval_replaced")
                and str(run_cfg.get("model") or "").strip()
                else str(msg_meta.get("model") or "").strip()
            )
            or str(run_cfg.get("model") or "").strip()
            or str(user_prefs.get("agent_model") or "").strip()
            or configured_agent_model
            or (str(models.default_spec("agent") or "").strip() or None)
        )
        if not allow_sandbox and override_model is None:
            try:
                assert_registry_can_generate(
                    models,
                    requires_agent=True,
                    model_spec=effective_preflight_agent_model,
                )
            except Exception as exc:
                collector = _get_eval_trace_collector()
                if collector is not None:
                    try:
                        collector.record_turn(
                            resume_reason=resume_reason,
                            routed_model=effective_preflight_agent_model,
                            raw_reply=str(exc),
                            final_reply=str(exc),
                            latency_ms=max(0, int((time.perf_counter() - wall_t0) * 1000)),
                            final_run_status="failed",
                            error_code="missing_api_key",
                        )
                    except Exception as trace_exc:
                        logger.warning(
                            "Failed to record preflight eval trace turn for run %s: %s",
                            run_id,
                            trace_exc,
                        )
                err_cost = RunCostTracker.from_dict(state.get("cost"))
                err_gen_ssot, err_res_ssot = await _recompute_task_costs_ssot(db, run_id)
                err_cost.generation_cny = err_gen_ssot
                err_cost.reserved_cny = err_res_ssot
                err_raw_focused: Any = (
                    state.get("focused_node_ids")
                    if ("focused_node_ids" in state and resume_reason != "approval_replaced")
                    else run_cfg.get("focused_node_ids")
                )
                for _es in [
                    *list(state.get("in_flight_steers") or []),
                    *list(state.get("queued_steers") or []),
                ]:
                    if isinstance(_es, dict) and "focused_node_ids" in _es:
                        err_raw_focused = _es.get("focused_node_ids")
                err_deps = AgentDeps(
                    canvas_id=locked_canvas_id,
                    db=db,
                    models=models,
                    storage=storage,
                    run_id=run_id,
                    thread_id=locked_thread_id,
                    requester_user_id=req_uid,
                    agent_model=(
                        effective_preflight_agent_model
                        or str(run_cfg.get("model") or "")
                        or "deepseek-flash"
                    ),
                    goal=locked_goal,
                    latest_user_text=str(state.get("latest_user_text") or locked_goal or ""),
                    selected_node_ids=list(state.get("selected_node_ids") or []),
                    focused_node_ids=_sanitize_focused_node_ids(err_raw_focused),
                    explicit_character_ids=list(state.get("explicit_character_ids") or []),
                    explicit_style_card_ids=list(
                        state.get("explicit_style_card_ids")
                        or run_cfg.get("style_card_ids")
                        or []
                    )[:3],
                    spatial_annotations=[
                        dict(a)
                        for a in list(state.get("spatial_annotations") or [])
                        if isinstance(a, dict)
                    ],
                    assigned_comment_ids=[
                        str(cid).strip()
                        for cid in list(state.get("assigned_comment_ids") or [])
                        if str(cid or "").strip()
                    ][-50:],
                    attachments=[
                        dict(a)
                        for a in list(state.get("attachments") or [])
                        if isinstance(a, dict)
                    ],
                    changeset=list(state.get("changeset") or []),
                    executed_tool_calls=dict(state.get("executed_tool_calls") or {}),
                    steps=list(state.get("steps") or []),
                    pending_confirmations=list(state.get("pending_confirmations") or []),
                    search_sources=list(state.get("search_sources") or []),
                    suggestions=list(state.get("suggestions") or []),
                    client_actions=list(state.get("client_actions") or []),
                    cost=err_cost,
                    dispatched_generation_batches=int(
                        state.get("dispatched_generation_batches") or 0
                    ),
                    unapproved_spent_cny=float(state.get("unapproved_spent_cny") or 0.0),
                    active_generation_task_ids=list(state.get("active_generation_task_ids") or []),
                    waiting_approval_task_ids=list(state.get("waiting_approval_task_ids") or []),
                    approval_plan_note=str(state.get("approval_plan_note") or ""),
                    node_retry_counts=dict(state.get("node_retry_counts") or {}),
                    node_aesthetic_reroll_counts=dict(
                        state.get("node_aesthetic_reroll_counts") or {}
                    ),
                    pending_spec_confirmation=bool(state.get("pending_spec_confirmation", False)),
                    recent_op_signatures=list(state.get("recent_op_signatures") or [])[-24:],
                    step_counter=int(state.get("step_counter") or 0),
                    repeat_tool_key=str(state.get("repeat_tool_key") or ""),
                    repeat_tool_count=int(state.get("repeat_tool_count") or 0),
                )
                err_deps.turn_audio_voice_dispatches = int(
                    state.get("turn_audio_voice_dispatches") or 0
                )
                err_deps.approval_user_locked_models = dict(
                    state.get("approval_user_locked_models") or {}
                )
                err_deps.lease_epoch = lease_epoch  # type: ignore[attr-defined]
                await _conclude_run(
                    db=db,
                    run=run,
                    deps=err_deps,
                    reply_text=str(exc),
                    status="failed",
                    error_code="missing_api_key",
                    lease_epoch=lease_epoch,
                )
                return {"status": "failed", "run_id": run_id, "error": str(exc)}

        hb_task = start_lease_heartbeat_task(
            run_id=run_id,
            lease_owner=lease_owner,
            lease_epoch=lease_epoch,
            is_pg=is_pg,
            stop_hb=stop_hb,
            lease_lost=lease_lost,
        )

        canvas = await db.scalar(
            select(Canvas).where(Canvas.id == run.canvas_id).execution_options(populate_existing=True)
        )
        user_creds = (
            user.provider_credentials
            if (user is not None and isinstance(user.provider_credentials, dict))
            else None
        )
        client_ip = (
            state.get("client_ip")
            or (run.state or {}).get("client_ip")
            or get_current_client_ip()
        )
        canvas_settings = dict(canvas.settings or {}) if canvas else {}
        folder: CanvasFolder | None = None
        if canvas is not None and canvas.folder_id:
            folder = await db.scalar(
                select(CanvasFolder)
                .where(CanvasFolder.id == canvas.folder_id)
                .execution_options(populate_existing=True)
            )
        audit_stack.enter_context(
            audit_scope(
                user_id=req_uid,
                canvas_id=run.canvas_id,
                thread_id=run.thread_id,
                run_id=run_id,
                client_ip=client_ip,
                user_provider_credentials=user_creds,
                preloaded_user=user,
                preloaded_canvas=canvas,
                preloaded_folder=folder,
            )
        )
        user_memories: list[dict[str, Any]] = list(user_prefs.get("memories") or [])
        folder_memories: list[dict[str, Any]] = (
            list((folder.settings or {}).get("memories") or []) if folder is not None else []
        )
        folder_name: str | None = folder.name if folder is not None else None
        canvas_memories: list[dict[str, Any]] = list(canvas_settings.get("memories") or [])
        learn_from_generations = bool(user_prefs.get("learn_from_generations", True))
        custom_instructions = str(user_prefs.get("custom_instructions") or "")

        agent_model = effective_preflight_agent_model or "deepseek-flash"
        thinking_effort = str(
            run_cfg.get("thinking_effort")
            or msg_meta.get("thinking_effort")
            or user_prefs.get("agent_thinking_effort")
            or "auto"
        )
        raw_ws = (
            run_cfg.get("web_search") if "web_search" in run_cfg else msg_meta.get("web_search")
        )
        web_search_enabled = (
            bool(raw_ws) if raw_ws is not None else bool(user_prefs.get("agent_web_search", False))
        )
        if "mcp_connector_ids" in state and resume_reason != "approval_replaced":
            raw_mcp_ids = state.get("mcp_connector_ids")
        elif "mcp_connector_ids" in run_cfg:
            raw_mcp_ids = run_cfg.get("mcp_connector_ids")
        else:
            raw_mcp_ids = msg_meta.get("mcp_connector_ids")
        mcp_connector_ids: list[str] | None = (
            [str(x).strip() for x in raw_mcp_ids if str(x or "").strip()][:10]
            if isinstance(raw_mcp_ids, list)
            else None
        )
        gen_mode = normalize_generation_mode(
            next(
                (
                    v
                    for v in (
                        run_cfg.get("generation_mode"),
                        msg_meta.get("generation_mode"),
                        canvas_settings.get("generation_mode"),
                        user_prefs.get("generation_mode"),
                    )
                    if v is not None and (not isinstance(v, str) or bool(v.strip()))
                ),
                "smart",
            )
        )
        media_tier = str(
            run_cfg.get("media_tier")
            or msg_meta.get("media_tier")
            or canvas_settings.get("media_tier")
            or user_prefs.get("media_tier")
            or "auto"
        )
        raw_budget = (
            run_cfg.get("budget_cny") if "budget_cny" in run_cfg else user_prefs.get("agent_budget_cny")
        )
        budget_cny = (
            float(raw_budget) if raw_budget is not None and float(raw_budget) > 0 else None
        )
        client_id = run_cfg.get("client_id") or msg_meta.get("client_id")
        if resume_reason == "approval_replaced":
            selected_node_ids = list(
                dict.fromkeys(
                    str(sid).strip()
                    for sid in list(
                        run_cfg.get("selected_node_ids") or msg_meta.get("selected_node_ids") or []
                    )
                    if str(sid or "").strip()
                )
            )
        else:
            selected_node_ids = list(
                dict.fromkeys(
                    str(sid).strip()
                    for sid in [
                        *list(state.get("selected_node_ids") or []),
                        *list(run_cfg.get("selected_node_ids") or []),
                        *list(msg_meta.get("selected_node_ids") or []),
                    ]
                    if str(sid or "").strip()
                )
            )
        if "focused_node_ids" in state and resume_reason != "approval_replaced":
            raw_focused_ids = state.get("focused_node_ids")
        else:
            raw_focused_ids = run_cfg.get("focused_node_ids")
        focused_node_ids = _sanitize_focused_node_ids(raw_focused_ids)
        explicit_character_ids = list(
            dict.fromkeys(
                str(cid).strip()
                for cid in [
                    *list(state.get("explicit_character_ids") or []),
                    *list(run_cfg.get("character_ids") or []),
                    *list(msg_meta.get("character_ids") or []),
                ]
                if str(cid or "").strip()
            )
        )
        if "explicit_style_card_ids" in state:
            raw_style_seq = [
                *list(state.get("explicit_style_card_ids") or []),
                *(
                    list(msg_meta.get("style_card_ids") or [])
                    if resume_reason == "approval_replaced"
                    else []
                ),
            ]
        else:
            raw_style_seq = [
                *list(run_cfg.get("style_card_ids") or []),
                *list(msg_meta.get("style_card_ids") or []),
            ]
        explicit_style_card_ids: list[str] = []
        for raw_sid in raw_style_seq:
            clean_sid = str(raw_sid or "").strip()
            if not clean_sid:
                continue
            if clean_sid in explicit_style_card_ids:
                explicit_style_card_ids.remove(clean_sid)
            explicit_style_card_ids.append(clean_sid)
        explicit_style_card_ids = explicit_style_card_ids[-3:]
        point_anchor = run_cfg.get("point_anchor") or msg_meta.get("point_anchor")
        saved_state_atts = [
            dict(a) for a in list(state.get("attachments") or []) if isinstance(a, dict)
        ]
        cfg_turn_atts = [
            dict(a)
            for a in list(
                run_cfg.get("attachments")
                or (latest_user_msg.attachments if latest_user_msg else [])
                or []
            )
            if isinstance(a, dict)
        ]
        if resume_reason == "approval_replaced":
            repl_att_start_idx = len(saved_state_atts)
            repl_turn_atts = cfg_turn_atts
            attachments = [*saved_state_atts, *repl_turn_atts]
        else:
            repl_att_start_idx = 0
            repl_turn_atts = []
            attachments = saved_state_atts if saved_state_atts else cfg_turn_atts

        active_node_ids, presence_vp = await _refresh_presence_and_viewport(
            run.canvas_id, req_uid, client_id
        )
        req_viewport_rect = _sanitize_viewport_rect(
            run_cfg.get("viewport_rect") or msg_meta.get("viewport_rect")
        )
        viewport_rect = req_viewport_rect or presence_vp

        cost_tracker = RunCostTracker.from_dict(state.get("cost"), fallback_budget=budget_cny)
        gen_ssot, res_ssot = await _recompute_task_costs_ssot(db, run_id)
        cost_tracker.generation_cny = gen_ssot
        cost_tracker.reserved_cny = res_ssot

        init_user_text_parts = [
            p.strip()
            for p in (
                run.goal or "",
                (latest_user_msg.content if latest_user_msg else "") or "",
                str(state.get("latest_user_text") or ""),
                str(state.get("resume_prompt") or "")
                if resume_reason == "approval_replaced"
                else "",
            )
            if p and p.strip()
        ]
        latest_user_text = append_user_turn_text("", *init_user_text_parts)

        cfg_annotations_raw = (
            run_cfg.get("annotations")
            if "annotations" in run_cfg
            else msg_meta.get("annotations")
        )
        if resume_reason == "approval_replaced":
            init_annotations_raw = cfg_annotations_raw or []
        elif "spatial_annotations" in state:
            init_annotations_raw = state.get("spatial_annotations") or []
        else:
            init_annotations_raw = cfg_annotations_raw or []
        spatial_annotations = [
            dict(a) for a in list(init_annotations_raw)[:30] if isinstance(a, dict)
        ]
        init_comment_ids_raw = (
            run_cfg.get("comment_ids")
            if "comment_ids" in run_cfg
            else (msg_meta.get("comment_ids") or [])
        )
        if resume_reason == "approval_replaced":
            assigned_comment_ids = list(
                dict.fromkeys(
                    str(cid).strip()
                    for cid in list(init_comment_ids_raw or [])
                    if str(cid or "").strip()
                )
            )[:50]
        else:
            assigned_comment_ids = list(
                dict.fromkeys(
                    str(cid).strip()
                    for cid in [
                        *list(state.get("assigned_comment_ids") or []),
                        *list(init_comment_ids_raw or []),
                    ]
                    if str(cid or "").strip()
                )
            )[-50:]

        deps = AgentDeps(
            canvas_id=run.canvas_id,
            db=db,
            models=models,
            storage=storage,
            run_id=run_id,
            thread_id=run.thread_id,
            requester_user_id=req_uid,
            client_id=client_id,
            agent_model=agent_model,
            thinking_effort=thinking_effort,
            web_search_enabled=web_search_enabled,
            mcp_connector_ids=mcp_connector_ids,
            mcp_tool_calls_count=int(state.get("mcp_tool_calls_count") or 0),
            generation_mode=gen_mode,
            media_tier=media_tier,
            allow_sandbox=allow_sandbox,
            learn_from_generations=learn_from_generations,
            latest_user_text=latest_user_text,
            goal=run.goal,
            selected_node_ids=selected_node_ids,
            focused_node_ids=focused_node_ids,
            explicit_character_ids=explicit_character_ids,
            explicit_style_card_ids=explicit_style_card_ids,
            point_anchor=point_anchor,
            spatial_annotations=spatial_annotations,
            assigned_comment_ids=assigned_comment_ids,
            attachments=attachments,
            viewport_rect=viewport_rect,
            active_node_ids=active_node_ids,
            changeset=list(state.get("changeset") or []),
            executed_tool_calls=dict(state.get("executed_tool_calls") or []),
            loaded_skills={
                str(s).strip()
                for s in list(state.get("loaded_skills") or [])
                if str(s or "").strip()
            },
            steps=list(state.get("steps") or []),
            pending_confirmations=list(state.get("pending_confirmations") or []),
            search_sources=list(state.get("search_sources") or []),
            suggestions=list(state.get("suggestions") or []),
            client_actions=list(state.get("client_actions") or []),
            cost=cost_tracker,
            dispatched_generation_batches=int(state.get("dispatched_generation_batches") or 0),
            unapproved_spent_cny=float(state.get("unapproved_spent_cny") or 0.0),
            active_generation_task_ids=list(state.get("active_generation_task_ids") or []),
            waiting_approval_task_ids=list(state.get("waiting_approval_task_ids") or []),
            approval_plan_note=(
                ""
                if resume_reason in ("approval_replaced", "approval_rejected")
                else str(state.get("approval_plan_note") or "")
            ),
            node_retry_counts=dict(state.get("node_retry_counts") or {}),
            node_aesthetic_reroll_counts=dict(state.get("node_aesthetic_reroll_counts") or {}),
            pending_spec_confirmation=bool(state.get("pending_spec_confirmation", False)),
            recent_op_signatures=list(state.get("recent_op_signatures") or [])[-24:],
            step_counter=int(state.get("step_counter") or 0),
            repeat_tool_key=str(state.get("repeat_tool_key") or ""),
            repeat_tool_count=int(state.get("repeat_tool_count") or 0),
        )
        deps.turn_audio_voice_dispatches = int(state.get("turn_audio_voice_dispatches") or 0)
        deps.approval_user_locked_models = dict(state.get("approval_user_locked_models") or {})
        deps.lease_epoch = lease_epoch  # type: ignore[attr-defined]
        turn_start_spent_cny = float(deps.cost.spent_cny or 0.0)

        async def _restore_empty_steer_and_release(
            messages_to_persist: list[ModelMessage] | None,
        ) -> dict[str, Any]:
            nonlocal hb_task
            has_pending_approval = False
            if deps.waiting_approval_task_ids or prev_run_status == "waiting_approval":
                wa_rows = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(
                                TaskItem.run_id == run_id,
                                TaskItem.status.in_(("pending", "ready")),
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                has_pending_approval = any(
                    bool((t.result_payload or {}).get("awaiting_approval")) for t in wa_rows
                )
            if has_pending_approval:
                restore_status = "waiting_approval"
            elif deps.active_generation_task_ids or prev_run_status == "waiting_generation":
                restore_status = "waiting_generation"
            else:
                restore_status = "completed"

            # Commit restored status WHILE still holding the Redis lease, THEN release lease!
            is_terminal_restore = restore_status == "completed"
            still_owner, _ = await _persist_run_state(
                run_id,
                deps,
                messages=None if is_terminal_restore else messages_to_persist,
                prune_messages=is_terminal_restore,
                lease_epoch=lease_epoch,
                new_status=restore_status,
            )
            if not still_owner:
                return {"status": "lease_superseded", "run_id": run_id}
            _set_run_status_clean(run, restore_status)

            stop_hb.set()
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
                hb_task = None
            await _ar.release_run_lease(run_id, lease_owner)

            if restore_status == "waiting_generation":
                await _try_wake_run_if_ready(run_id)
            elif restore_status == "completed":
                await _safe_publish(
                    run.canvas_id,
                    CanvasEvent(
                        type="run.completed",
                        canvas_id=run.canvas_id,
                        run_id=run_id,
                        thread_id=run.thread_id,
                        data={
                            "status": "completed",
                            "requester_user_id": req_uid,
                            "completed_count": summarize_changeset(deps.changeset)["total"],
                            "error": None,
                            "error_code": None,
                            "message_id": None,
                            "entity_links": [],
                        },
                    ),
                )
            return {"status": restore_status, "run_id": run_id}

        m_cfg_tier = getattr(models, "settings", None)
        has_ark_tier = (
            allow_sandbox
            or m_cfg_tier is None
            or bool(getattr(m_cfg_tier, "volcengine_ark_api_key", ""))
        )
        if has_ark_tier:
            tier_note_map = {
                "economy": "省钱优先（未指定模型时默认用 Seedream 5.0 Flash / Seedance 2.5 Flash）",
                "quality": "画质优先（未指定模型时默认用旗舰 Seedream 5.5 / Seedance 2.6 & 2.5）",
                "auto": (
                    "智能分层（批量分镜/草稿/首次试动态优先用 Flash 省钱，"
                    "角色卡/多参精修/全能参考成片用旗舰 5.5/2.6/2.5；省略 model 时自动按阶段路由）"
                ),
            }
        else:
            has_ds_k_t = bool(getattr(m_cfg_tier, "dashscope_api_key", None))
            has_ds_v_t = bool(has_ds_k_t and getattr(m_cfg_tier, "dashscope_base_url", ""))
            has_mm_t = bool(getattr(m_cfg_tier, "minimax_api_key", None))
            has_kl_t = _has_kling_creds(m_cfg_tier)
            econ_bits: list[str] = []
            qual_bits: list[str] = []
            if has_ds_k_t:
                econ_bits.append("Wan 2.7 Image Pro 生图 / Wan 3.0 视频")
                qual_bits.append("Qwen-Image 3.0 Pro / Wan 2.7 Image Pro 生图 / Wan 3.0 Prime 视频")
            if has_mm_t:
                econ_bits.append("Hailuo 2.3 Fast 视频 / Speech 2.8 Turbo")
                qual_bits.append("MiniMax-H3 / Hailuo 2.3 视频 / Speech 2.8 HD")
            if has_ds_v_t:
                econ_bits.append("HappyWan 视频")
                qual_bits.append("HappyWan Prime 视频")
            if has_kl_t:
                econ_bits.append("Kling 3.0 标准视频")
                qual_bits.append("Kling 3.0 Omni / 4.5 Preview 旗舰视频")
            econ_lbl = " / ".join(econ_bits) or "已配置经济档引擎"
            qual_lbl = " / ".join(qual_bits) or "已配置旗舰档引擎"
            tier_note_map = {
                "economy": f"省钱优先（火山方舟未配置，按已配置平台优先选用 {econ_lbl}）",
                "quality": f"画质优先（火山方舟未配置，按已配置平台优先选用 {qual_lbl}）",
                "auto": (
                    f"智能分层（火山方舟未配置；草稿/试动态优先用 {econ_lbl}，"
                    f"角色锚定/多参成片用 {qual_lbl}）"
                ),
            }
        norm_tier_key = (
            "economy"
            if media_tier.strip().lower() in ("economy", "flash", "fast", "省钱")
            else ("quality" if media_tier.strip().lower() in ("quality", "flagship", "pro", "旗舰") else "auto")
        )
        cost_line = (
            f"本次已花费约 ¥{deps.cost.spent_cny:.2f}"
            + (
                f" / 预算上限 ¥{deps.cost.budget_cny:.2f}"
                if deps.cost.budget_cny is not None
                else "（预算不限）"
            )
            + f"；出片档位偏好：{tier_note_map[norm_tier_key]}"
        )

        cache_user_tag = f"lumen_{req_uid or 'anon'}_{run.thread_id or run.canvas_id}"
        compact_spec = resolve_compact_spec(agent_model, settings=models.settings)

        saved_messages_json = state.get("messages_json")
        if not saved_messages_json and (
            state.get("messages_checkpoint_in_redis") or resume_reason is not None
        ):
            raw_cp_epoch = state.get("messages_checkpoint_epoch")
            cp_epoch = int(raw_cp_epoch) if raw_cp_epoch is not None else None
            raw_cp_token = state.get("messages_checkpoint_token")
            cp_token = (
                str(raw_cp_token).strip()
                if raw_cp_token is not None and str(raw_cp_token).strip()
                else None
            )
            saved_messages_json = await load_run_messages_checkpoint(
                run_id, epoch=cp_epoch, token=cp_token
            )
        restored_history: list[ModelMessage] = []
        excl_msg_ids: set[str] = set()
        usage_meta: dict[str, Any] = {
            "tokens": 0,
            "should_bg_compact": False,
            "compacted_count": 0,
        }

        if lease_lost.is_set():
            turn_audit_status = "cancelled"
            turn_audit_outcome = "lease_superseded"
            return {"status": "lease_superseded", "run_id": run_id}
        queued_steers_now = await drain_queued_steers(
            db, run_id, is_pg=is_pg, lease_epoch=lease_epoch
        )
        steer_anns_now: list[dict[str, Any]] = []
        steer_comment_ids_now: list[str] = []
        steer_txts: list[str] = []
        if queued_steers_now:
            steer_txts = [
                str(qs.get("content") or "").strip()
                for qs in queued_steers_now
                if str(qs.get("content") or "").strip()
            ]
            if steer_txts:
                deps.latest_user_text = append_user_turn_text(
                    deps.latest_user_text, *steer_txts
                )
            for qs_item in queued_steers_now:
                for ann_item in list(qs_item.get("annotations") or [])[:10]:
                    if isinstance(ann_item, dict):
                        ann_copy = dict(ann_item)
                        steer_anns_now.append(ann_copy)
                        deps.spatial_annotations.append(ann_copy)
                for scmt_id in list(qs_item.get("comment_ids") or [])[:20]:
                    scmt_s = str(scmt_id or "").strip()
                    if scmt_s:
                        if scmt_s not in steer_comment_ids_now:
                            steer_comment_ids_now.append(scmt_s)
                        if scmt_s not in deps.assigned_comment_ids:
                            deps.assigned_comment_ids.append(scmt_s)
                if deps.assigned_comment_ids:
                    deps.assigned_comment_ids = deps.assigned_comment_ids[-50:]
                cand_svp = _sanitize_viewport_rect(qs_item.get("viewport_rect"))
                if cand_svp is not None:
                    viewport_rect = cand_svp
                    deps.viewport_rect = cand_svp
                if qs_item.get("point_anchor") is not None:
                    deps.point_anchor = qs_item.get("point_anchor")
                for scid in list(qs_item.get("character_ids") or []):
                    scid_s = str(scid or "").strip()
                    if scid_s and scid_s not in deps.explicit_character_ids:
                        deps.explicit_character_ids.append(scid_s)
                for s_stid in list(qs_item.get("style_card_ids") or [])[:3]:
                    s_stid_s = str(s_stid or "").strip()
                    if s_stid_s:
                        if s_stid_s in deps.explicit_style_card_ids:
                            deps.explicit_style_card_ids.remove(s_stid_s)
                        deps.explicit_style_card_ids.append(s_stid_s)
                if deps.explicit_style_card_ids:
                    deps.explicit_style_card_ids = deps.explicit_style_card_ids[-3:]
                if "focused_node_ids" in qs_item:
                    focused_node_ids = _sanitize_focused_node_ids(
                        qs_item.get("focused_node_ids")
                    )
                    deps.focused_node_ids = focused_node_ids
                if "mcp_connector_ids" in qs_item:
                    raw_qs_mcp = qs_item.get("mcp_connector_ids")
                    mcp_connector_ids = (
                        [str(x).strip() for x in raw_qs_mcp if str(x or "").strip()][:10]
                        if isinstance(raw_qs_mcp, list)
                        else None
                    )
                    deps.mcp_connector_ids = mcp_connector_ids

        if (
            resume_reason in (None, "", "user_steer", "approval_replaced")
            or (resume_reason == "generation_done" and bool(steer_txts))
            or bool(steer_txts)
        ):
            deps.approval_user_locked_models = {}
            deps.turn_audio_voice_dispatches = 0
            state["approval_user_locked_models"] = {}
            state["turn_audio_voice_dispatches"] = 0

        if resume_reason in ("user_steer", "approval_replaced") or queued_steers_now:
            deps.unapproved_spent_cny = 0.0
            deps.node_retry_counts.clear()
            deps.node_aesthetic_reroll_counts.clear()
            deps.pending_spec_confirmation = False

        if (
            resume_reason in ("generation_done", "user_steer", "approval_replaced", "approval_rejected")
            or queued_steers_now
        ):
            reset_loop_breaker(deps)

        active_turn_goal = (
            "\n".join(steer_txts)
            if (resume_reason == "user_steer" and steer_txts)
            else (
                str(state.get("resume_prompt") or run.goal)
                if resume_reason == "approval_replaced"
                else run.goal
            )
        )

        bb_selected_ids = list(selected_node_ids)
        for att_pre in attachments[:6]:
            if isinstance(att_pre, dict) and att_pre.get("node_id"):
                nid_pre = str(att_pre["node_id"])
                if nid_pre not in bb_selected_ids:
                    bb_selected_ids.append(nid_pre)
        for qs_pre in queued_steers_now:
            for sid_pre in list(qs_pre.get("selected_node_ids") or []):
                if sid_pre and str(sid_pre) not in bb_selected_ids:
                    bb_selected_ids.append(str(sid_pre))
            for s_att in list(qs_pre.get("attachments") or [])[:6]:
                if isinstance(s_att, dict) and s_att.get("node_id"):
                    s_nid = str(s_att["node_id"])
                    if s_nid not in bb_selected_ids:
                        bb_selected_ids.append(s_nid)
        if deps.assigned_comment_ids:
            _cmt_map_pre = {
                str(c.get("id") or "").strip(): c
                for c in list(canvas_settings.get("comments") or [])
                if isinstance(c, dict) and str(c.get("id") or "").strip()
            }
            for _acid in deps.assigned_comment_ids:
                _acmt = _cmt_map_pre.get(_acid)
                _anid = str((_acmt or {}).get("node_id") or "").strip()
                if _anid and _anid not in bb_selected_ids:
                    bb_selected_ids.append(_anid)

        merged_char_cards = merge_character_cards(
            list((folder.settings or {}).get("character_cards") or []) if folder is not None else [],
            list(canvas_settings.get("character_cards") or []),
            include_scope=True,
        )
        deps.character_cards = merged_char_cards

        merged_production_bible = merge_production_bible(
            (folder.settings or {}).get("production_bible") if folder is not None else None,
            canvas_settings.get("production_bible"),
        )
        cur_guidance_hash = _compute_guidance_fingerprint(
            custom_instructions=custom_instructions,
            user_memories=user_memories,
            folder_memories=folder_memories,
            canvas_memories=canvas_memories,
            learn_from_generations=learn_from_generations,
            production_bible=merged_production_bible,
        )
        prev_guidance_hash = str(state.get("bb_guidance_hash") or "")
        omit_unchanged_guidance = bool(
            saved_messages_json
            and prev_guidance_hash
            and prev_guidance_hash == cur_guidance_hash
        )
        prev_injected_style_ids = (
            [
                str(x).strip()
                for x in list(state.get("bb_injected_style_ids") or [])
                if str(x or "").strip()
            ]
            if saved_messages_json
            else []
        )
        repl_msg_has_new_style_cards = bool(
            msg_meta.get("style_card_ids")
            or any(s.get("style_card_ids") for s in queued_steers_now)
        )
        if not saved_messages_json:
            bb_style_wake_mode = "full"
        elif resume_reason == "generation_done":
            bb_style_wake_mode = "critique"
        elif resume_reason == "approval_replaced" and not repl_msg_has_new_style_cards:
            bb_style_wake_mode = "suppress_unchanged"
        else:
            bb_style_wake_mode = "compact"
        history_prefix_len: int | None = (
            int(state["history_prefix_len"])
            if state.get("history_prefix_len") is not None
            else None
        )
        run_extra_state: dict[str, Any] = {
            "bb_guidance_hash": cur_guidance_hash,
            "bb_injected_style_ids": list(
                dict.fromkeys([*prev_injected_style_ids, *deps.explicit_style_card_ids])
            ),
            "history_prefix_len": history_prefix_len,
        }
        deps.bb_injected_style_ids = list(run_extra_state["bb_injected_style_ids"])

        bb_sig = inspect.signature(build_canvas_blackboard_and_diff)
        bb_kwargs: dict[str, Any] = {
            "db": db,
            "canvas": canvas,
            "canvas_id": run.canvas_id,
            "thread_id": run.thread_id,
            "selected_node_ids": bb_selected_ids,
            "focus_text": active_turn_goal or run.goal,
            "touched_node_ids": [str(c.get("node_id")) for c in deps.changeset if c.get("node_id")],
            "viewport_rect": viewport_rect,
            "active_node_ids": active_node_ids,
            "custom_instructions": "" if omit_unchanged_guidance else custom_instructions,
            "memories": [] if omit_unchanged_guidance else canvas_memories,
            "user_memories": [] if omit_unchanged_guidance else user_memories,
            "folder_memories": [] if omit_unchanged_guidance else folder_memories,
            "folder_name": folder_name,
            "character_cards": merged_char_cards,
            "learn_from_generations": True if omit_unchanged_guidance else learn_from_generations,
            "cost_summary_line": cost_line,
            "saved_refs": dict(state.get("alias_refs") or {}),
        }
        if "explicit_character_ids" in bb_sig.parameters:
            bb_kwargs["explicit_character_ids"] = deps.explicit_character_ids
        if "production_bible" in bb_sig.parameters:
            bb_kwargs["production_bible"] = (
                {} if omit_unchanged_guidance else merged_production_bible
            )
        if "focused_node_ids" in bb_sig.parameters:
            bb_kwargs["focused_node_ids"] = deps.focused_node_ids
        if "deps" in bb_sig.parameters:
            bb_kwargs["deps"] = deps
        if "already_injected_style_card_ids" in bb_sig.parameters:
            bb_kwargs["already_injected_style_card_ids"] = prev_injected_style_ids
        if "style_wake_mode" in bb_sig.parameters:
            bb_kwargs["style_wake_mode"] = bb_style_wake_mode
        blackboard_str, existing_nodes, aliases = await build_canvas_blackboard_and_diff(
            **bb_kwargs
        )
        deps.aliases = aliases

        turn_start_step_len = len(deps.steps)
        perceived_node_ids_in_turn: set[str] = set()
        bg_terminal_at_start: set[str] = set()

        clean_effort_pref = (thinking_effort or "auto").strip().lower()
        is_explicit_none_effort = clean_effort_pref in ("none", "off")
        has_media_context = False
        all_gen_succeeded = False
        turn_has_spatial_annotations = False
        turn_has_assigned_comments = False
        turn_new_attachments_present = False
        turn_has_style_cards = bool(deps.explicit_style_card_ids)
        skip_perception_fast_path = False
        turn_intent: TurnIntent | None = None
        user_prompt_input: Any
        eff_canvas_id = canvas.id if canvas is not None else run.canvas_id
        if saved_messages_json:
            restored_history = list(
                await asyncio.to_thread(ModelMessagesTypeAdapter.validate_json, saved_messages_json)
            )
            if deps.loaded_skills:
                deps.loaded_skills.intersection_update(
                    _extract_unpruned_loaded_skills(restored_history, deps.loaded_skills)
                )
            if restored_history and isinstance(restored_history[-1], ModelResponse):
                dangling_calls = [
                    p for p in restored_history[-1].parts if isinstance(p, ToolCallPart)
                ]
                if dangling_calls:
                    restored_history.append(
                        ModelRequest(
                            parts=[
                                ToolReturnPart(
                                    tool_name=tc.tool_name,
                                    content=_build_dangling_tool_return_text(
                                        tc, deps.executed_tool_calls, resume_reason
                                    ),
                                    tool_call_id=tc.tool_call_id,
                                )
                                for tc in dangling_calls
                            ]
                        )
                    )
            wake_parts: list[str] = []
            if resume_reason == "generation_done":
                t_rows = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(TaskItem.id.in_(deps.active_generation_task_ids or ["__none__"]))
                            .order_by(TaskItem.created_at.asc())
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                wake_nodes_by_id: dict[str, CanvasNode] = {n.id: n for n in existing_nodes}
                missing_wake_nids = list(
                    dict.fromkeys(
                        str(tr.target_node_id)
                        for tr in t_rows
                        if tr.target_node_id and str(tr.target_node_id) not in wake_nodes_by_id
                    )
                )
                if missing_wake_nids:
                    missing_wake_rows = (
                        await db.scalars(
                            select(CanvasNode)
                            .where(CanvasNode.id.in_(missing_wake_nids))
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                    for m_nd in missing_wake_rows:
                        wake_nodes_by_id[m_nd.id] = m_nd
                done_nodes: list[CanvasNode] = []
                rep_lines: list[str] = []
                for tr in t_rows:
                    nd = (
                        wake_nodes_by_id.get(str(tr.target_node_id))
                        if tr.target_node_id
                        else None
                    )
                    al = deps.aliases.alias_of(tr.target_node_id or "")
                    tr_pl = dict(tr.result_payload or {})
                    ov_notice = _build_model_override_wake_notice(tr_pl)
                    if tr.status == "failed":
                        if tr.target_node_id:
                            deps.node_retry_counts[tr.target_node_id] = (
                                deps.node_retry_counts.get(tr.target_node_id, 0) + 1
                            )
                        cnt = deps.node_retry_counts.get(tr.target_node_id or "", 1)
                        cap_note = "（已达单节点重试上限 2 次，禁止继续重试）" if cnt >= 2 else ""
                        err_low = (tr.error_message or "").lower()
                        is_input_portrait_privacy = any(
                            k in err_low
                            for k in (
                                "privacyinformation",
                                "privacy_information",
                                "may contain real person",
                                "真人人脸",
                                "真人肖像",
                                "输入素材含真人",
                                "肖像",
                                "人像拒审",
                                "实名授权",
                            )
                        )
                        is_output_safety = (not is_input_portrait_privacy) and any(
                            k in err_low
                            for k in (
                                "outputimagesensitivecontentdetected",
                                "outputvideosensitivecontentdetected",
                                "outputaudiosensitivecontentdetected",
                                "outputtextsensitivecontentdetected",
                                "deepfake",
                                "输出内容",
                                "生成结果",
                            )
                        )
                        is_general_policy = (
                            not is_input_portrait_privacy and not is_output_safety
                        ) and any(
                            k in err_low
                            for k in (
                                "policy",
                                "safety",
                                "sensitive",
                                "inputcontentblocked",
                                "content_filter",
                                "审核",
                                "违规",
                                "moderation",
                            )
                        )
                        failed_mod_hint = (
                            nd.node_type
                            if nd is not None
                            else str(tr_pl.get("modality") or "video")
                        )
                        failed_model_hint = str(
                            ((nd.config or {}).get("model") if nd is not None else "")
                            or tr_pl.get("model_spec")
                            or ""
                        )
                        m_set_fail = getattr(deps.models, "settings", None)
                        is_task_type_mismatch = (not is_input_portrait_privacy) and any(
                            k in err_low
                            for k in ("tasktypemismatch", "tasktypeconstraint")
                        )
                        is_quota_or_balance = (
                            not is_input_portrait_privacy and not is_task_type_mismatch
                        ) and any(
                            k in err_low
                            for k in (
                                "insufficient",
                                "arrearage",
                                "余额不足",
                                "资源包不足",
                                "免费额度已用尽",
                                "额度不足",
                                "accountquotaexceeded",
                                "setlimitexceeded",
                                "(1008)",
                                "(1100)",
                                "(1101)",
                                "(1102)",
                            )
                        )
                        is_timeout_or_congestion = (
                            not is_input_portrait_privacy
                            and not is_task_type_mismatch
                            and not is_quota_or_balance
                        ) and any(
                            k in err_low
                            for k in (
                                "轮询超时",
                                "vendorpollingtimeout",
                                "timed out",
                                "timeout",
                                "排队中任务数",
                                "admissionqueuefull",
                                "(1302)",
                                "(1303)",
                                "rate limit (1002)",
                            )
                        )
                        if is_input_portrait_privacy:
                            dyn_alt_note = _build_dynamic_cross_vendor_recovery_note(
                                m_set_fail,
                                modality=failed_mod_hint,
                                failed_model=failed_model_hint,
                                err_low=err_low,
                                reason_kind="portrait_privacy",
                            )
                            policy_note = (
                                "（输入素材触发火山方舟真人肖像/隐私白名单拒审 PrivacyInformation："
                                "不论外部实拍还是外部人脸派生的 Seedream I2I 图均会被拦，"
                                "改提示词或换首尾帧/参考槽位均无效，严禁同一模型重试！"
                                "止损红线：① 严禁删除已成功生成的高还原图片节点；"
                                "② 若用户要求保留原参考人物样貌，严禁擅自断线盲抽陌生人纯零图 T2I"
                                "（仅当用户同意改用全新虚拟角色时才可走纯零图 Seedream T2I 定妆路径）；"
                                "③ 请立即停止同模型重试，向用户清晰说明方舟仅放行同账号 30 天内"
                                "纯零图 T2I 原图或已认证 asset:// 资产，"
                                "并用 suggest_replies 提供当前账号立即可落地的替代方案："
                                "如 A. 保留原样貌用 Seedream I2I 出多张分镜图+配音音效+时间轴转场合成动态成片；"
                                "B. 保留五官穿搭特征转为 3D 萌偶/绘本动画风格关键帧进 Seedance；"
                                "C. 使用方舟已授权 asset:// 数字人资产或纯零图 Seedream 文生全新虚拟角色"
                                f"{dyn_alt_note}）"
                            )
                        elif is_task_type_mismatch:
                            policy_note = _build_dynamic_cross_vendor_recovery_note(
                                m_set_fail,
                                modality=failed_mod_hint,
                                failed_model=failed_model_hint,
                                err_low=err_low,
                                reason_kind="task_type_mismatch",
                            )
                        elif is_quota_or_balance:
                            policy_note = _build_dynamic_cross_vendor_recovery_note(
                                m_set_fail,
                                modality=failed_mod_hint,
                                failed_model=failed_model_hint,
                                err_low=err_low,
                                reason_kind="quota_or_balance",
                            )
                        elif is_output_safety:
                            policy_note = (
                                "（生成输出内容触发安全审核拦截：可适当调整提示词表述、景别构图或动作后重试一次，"
                                "若仍未通过则直接向用户说明）"
                            )
                        elif is_general_policy:
                            policy_note = (
                                "（内容审核未通过：请勿用相同提示词原样重试；若系输入素材违规请更换合规素材，"
                                "若系提示词/构图问题可微调表述后重试一次，或直接向用户说明）"
                            )
                        elif is_timeout_or_congestion:
                            policy_note = _build_dynamic_cross_vendor_recovery_note(
                                m_set_fail,
                                modality=failed_mod_hint,
                                failed_model=failed_model_hint,
                                err_low=err_low,
                                reason_kind="timeout_or_congestion",
                            )
                        else:
                            policy_note = ""
                        rep_lines.append(
                            f"- [失败] {al}「{tr.title}」: "
                            f"{tr.error_message or '未知错误'}{ov_notice}{cap_note}{policy_note}"
                        )
                    elif tr.status == "completed" and nd is not None:
                        done_nodes.append(nd)
                        nd_out = dict(nd.output or {})
                        meta_bits_gd: list[str] = [nd.node_type]
                        nd_model_used = str(
                            nd_out.get("model_id")
                            or (nd.config or {}).get("model")
                            or tr_pl.get("model_spec")
                            or ""
                        ).strip()
                        if nd_model_used:
                            meta_bits_gd.append(f"模型 {nd_model_used}")
                        if nd.node_type == "audio":
                            if nd_out.get("duration") is not None:
                                meta_bits_gd.append(f"实测时长 {float(nd_out['duration']):.2f}s")
                            sub_nid = str(nd_out.get("spawned_subtitle_node_id") or "").strip()
                            sub_nd = (
                                next((en for en in existing_nodes if en.id == sub_nid), None)
                                if sub_nid
                                else None
                            )
                            if sub_nd is None and sub_nid:
                                sub_nd = await db.get(CanvasNode, sub_nid)
                            if sub_nd is not None:
                                sub_al = deps.aliases.register_node(sub_nd)
                                meta_bits_gd.append(f"自动字幕节点 {sub_al}「{sub_nd.title}」")
                            if nd_out.get("spawned_audio_derived_node_ids"):
                                derived_labels: list[str] = []
                                for raw_dnid in list(
                                    nd_out.get("spawned_audio_derived_node_ids") or []
                                ):
                                    dnid_s = str(raw_dnid or "").strip()
                                    if not dnid_s:
                                        continue
                                    d_nd = next(
                                        (en for en in existing_nodes if en.id == dnid_s), None
                                    )
                                    if d_nd is None:
                                        d_nd = await db.get(CanvasNode, dnid_s)
                                    if d_nd is not None:
                                        d_al = deps.aliases.register_node(d_nd)
                                        derived_labels.append(f"{d_al}「{d_nd.title}」")
                                        if all(d.id != d_nd.id for d in done_nodes):
                                            done_nodes.append(d_nd)
                                if derived_labels:
                                    meta_bits_gd.append(
                                        f"已派生分轨/视频节点: {'、'.join(derived_labels)}"
                                    )
                            if nd_out.get("dubbed_video_error"):
                                meta_bits_gd.append(
                                    f"配音视频警告: {str(nd_out['dubbed_video_error'])[:80]}"
                                )
                            if nd_out.get("partial_stem_errors"):
                                meta_bits_gd.append(
                                    f"部分分轨失败: {len(list(nd_out['partial_stem_errors']))}项"
                                )
                        elif nd.node_type == "video":
                            if nd_out.get("duration") is not None:
                                meta_bits_gd.append(f"{nd_out['duration']}s")
                            if nd_out.get("is_draft"):
                                meta_bits_gd.append("draft")
                            elif nd_out.get("resolution"):
                                meta_bits_gd.append(str(nd_out["resolution"]))
                            if nd_out.get("seed") is not None:
                                meta_bits_gd.append(f"seed={nd_out['seed']}")
                        elif nd.node_type == "image" and nd_out.get("spawned_layer_node_ids"):
                            spawned_labels: list[str] = []
                            for raw_lnid in list(nd_out.get("spawned_layer_node_ids") or []):
                                lnid_s = str(raw_lnid or "").strip()
                                if not lnid_s:
                                    continue
                                l_nd = next((en for en in existing_nodes if en.id == lnid_s), None)
                                if l_nd is None:
                                    l_nd = await db.get(CanvasNode, lnid_s)
                                if l_nd is not None:
                                    l_al = deps.aliases.register_node(l_nd)
                                    spawned_labels.append(f"{l_al}「{l_nd.title}」")
                                    if all(d.id != l_nd.id for d in done_nodes):
                                        done_nodes.append(l_nd)
                            if spawned_labels:
                                meta_bits_gd.append(
                                    f"已派生子节点: {'、'.join(spawned_labels)}"
                                )
                        rep_lines.append(
                            f"- [已完成 v{nd.version}] {al}「{nd.title}」({' · '.join(meta_bits_gd)}){ov_notice}"
                        )
                    else:
                        err_bit = f": {tr.error_message}" if tr.error_message else ""
                        rep_lines.append(f"- [{tr.status}] {al}「{tr.title}」{err_bit}")
                all_gen_succeeded = bool(t_rows) and all(tr.status == "completed" for tr in t_rows)
                turn_has_spatial_annotations = bool(deps.spatial_annotations or steer_anns_now)
                deps.active_generation_task_ids = []
                steer_note_lines, _, steer_trans_gd = _format_queued_steers_notes(
                    queued_steers_now,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    deps=deps,
                )
                # Automatically include `@Character` IDs mentioned in completed nodes' prompts!
                effective_gd_char_ids = list(deps.explicit_character_ids)
                if done_nodes and merged_char_cards:
                    combined_done_prompts = "\n".join(
                        f"{dn.title or ''}\n"
                        f"{str((dn.config or {}).get('prompt') or (dn.output or {}).get('prompt') or '')}"
                        for dn in done_nodes
                    )
                    for mc in match_character_cards_in_prompt(
                        combined_done_prompts, merged_char_cards
                    ):
                        mc_id = str(mc.get("id") or "").strip()
                        if mc_id and mc_id not in effective_gd_char_ids:
                            effective_gd_char_ids.append(mc_id)
                        if mc_id and mc_id not in deps.explicit_character_ids:
                            deps.explicit_character_ids.append(mc_id)
                perceive_gd = [
                    *done_nodes,
                    *[tn for tn in steer_trans_gd if all(d.id != tn.id for d in done_nodes)],
                ]
                critique_question = (
                    _build_generation_critique_question(
                        goal=active_turn_goal or run.goal,
                        done_nodes=done_nodes,
                        aliases=deps.aliases,
                        character_cards=merged_char_cards,
                        explicit_character_ids=effective_gd_char_ids,
                    )
                    if done_nodes
                    else None
                )
                perc_step_id: int | None = None
                done_node_ids_gd = [dn.id for dn in done_nodes]
                if done_nodes:
                    perc_step_id = await _emit_step(
                        deps,
                        tool="perceive",
                        summary=f"正在审看刚生成的 {len(done_nodes)} 项媒体结果...",
                        node_ids=done_node_ids_gd,
                        status="running",
                    )

                async def _on_gd_perc_item_done(
                    nd_done: CanvasNode, done_cnt: int, total_cnt: int
                ) -> None:
                    if perc_step_id is None:
                        return
                    t_lbl = (nd_done.title or "未命名").strip() or "未命名"
                    await _emit_step(
                        deps,
                        tool="perceive",
                        summary=f"正在审看「{t_lbl}」({done_cnt}/{total_cnt})...",
                        node_ids=done_node_ids_gd,
                        status="running",
                        step_id=perc_step_id,
                    )

                perception = await _call_perceive_media_nodes(
                    db=db,
                    nodes=perceive_gd,
                    models=models,
                    storage=storage,
                    agent_model_spec=agent_model,
                    requester_user_id=req_uid,
                    aliases=deps.aliases,
                    spatial_annotations=deps.spatial_annotations,
                    character_cards=merged_char_cards,
                    explicit_character_ids=effective_gd_char_ids,
                    question=critique_question,
                    deps=deps,
                    on_item_done=_on_gd_perc_item_done if perc_step_id is not None else None,
                )
                if perc_step_id is not None:
                    await _emit_step(
                        deps,
                        tool="perceive",
                        summary=f"已审看 {len(done_nodes)} 项生成结果",
                        node_ids=[dn.id for dn in done_nodes],
                        status="done",
                        step_id=perc_step_id,
                    )
                has_media_context = bool(perception.binary_images or perception.context_block)
                if has_media_context:
                    for _pgn in perceive_gd:
                        if _pgn.id:
                            perceived_node_ids_in_turn.add(_pgn.id)
                wake_parts.append(blackboard_str)
                gd_wake_header = (
                    "【本轮生成任务已完成，下方已自动附上生成结果的多模态审片报告（含画面关键帧/原生音画审听/逐句台词时间戳）；"
                    "若报告显示质量与台词无异常，请直接推进下一步（如合成字幕或交付），"
                    "严禁对同一节点重复调用 inspect(keyframes/video_audio) 浪费耗时】"
                    f"（当前花费约 ¥{deps.cost.spent_cny:.2f}）"
                    if has_media_context
                    else f"【本轮生成任务已完成（当前花费约 ¥{deps.cost.spent_cny:.2f}），请审片或推进后续步骤】"
                )
                wake_parts.append(f"{gd_wake_header}\n" + "\n".join(rep_lines))
                if perception.context_block:
                    wake_parts.append(perception.context_block)
                steer_cmt_set_gd = set(steer_comment_ids_now)
                pending_cmt_reminder = _format_pending_assigned_comments_reminder(
                    [cid for cid in deps.assigned_comment_ids if cid not in steer_cmt_set_gd],
                    list(canvas_settings.get("comments") or []),
                    existing_nodes=existing_nodes,
                    aliases=deps.aliases,
                )
                if pending_cmt_reminder:
                    wake_parts.append(pending_cmt_reminder)
                if steer_comment_ids_now:
                    gd_steer_cmt_blk, gd_cmt_nids, gd_cmt_pa = _format_assigned_comments_block(
                        steer_comment_ids_now,
                        list(canvas_settings.get("comments") or []),
                        existing_nodes=existing_nodes,
                        aliases=deps.aliases,
                    )
                    if gd_cmt_pa is not None and deps.point_anchor is None:
                        deps.point_anchor = gd_cmt_pa
                    for _gcnid in gd_cmt_nids:
                        if _gcnid not in deps.selected_node_ids:
                            deps.selected_node_ids.append(_gcnid)
                    if gd_steer_cmt_blk:
                        wake_parts.append(gd_steer_cmt_blk)
                turn_has_assigned_comments = bool(pending_cmt_reminder or steer_comment_ids_now)
                if steer_anns_now:
                    formatted_gd_ann = _format_spatial_annotations(steer_anns_now)
                    if formatted_gd_ann:
                        wake_parts.append(formatted_gd_ann)
                if steer_note_lines:
                    wake_parts.append(
                        "【用户在等待生成期间补充了指令】\n" + "\n".join(steer_note_lines)
                    )
                if steer_txts:
                    turn_intent = await _classify_drained_steer_probe_or_unsafe(
                        db,
                        steer_txts=steer_txts,
                        thread_id=run.thread_id,
                        current_run_id=run_id,
                        current_run_state=state,
                    )
                    if turn_intent is not None:
                        gd_hint = build_turn_intent_hint(turn_intent)
                        if gd_hint:
                            wake_parts.append(gd_hint)
                wake_text = "\n\n".join(wake_parts)
                user_prompt_input = (
                    [wake_text, *perception.binary_images]
                    if perception.binary_images
                    else wake_text
                )
            elif resume_reason == "approval_rejected":
                skip_prompt = str(
                    state.get("resume_prompt")
                    or "用户选择跳过本批生图/生视频，请直接基于现有画布总结交付或询问下一步需求。"
                )
                wake_parts.append(blackboard_str)
                wake_parts.append(f"【用户已跳过本批待确认生成】\n{skip_prompt}")
                steer_note_lines, _, _ = _format_queued_steers_notes(
                    queued_steers_now,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    deps=deps,
                )
                steer_cmt_set_ar = set(steer_comment_ids_now)
                rejected_cmt_reminder = _format_pending_assigned_comments_reminder(
                    [cid for cid in deps.assigned_comment_ids if cid not in steer_cmt_set_ar],
                    list(canvas_settings.get("comments") or []),
                    existing_nodes=existing_nodes,
                    aliases=deps.aliases,
                    mode="approval_rejected",
                )
                if rejected_cmt_reminder:
                    wake_parts.append(rejected_cmt_reminder)
                if steer_comment_ids_now:
                    ar_steer_cmt_blk, ar_cmt_nids, ar_cmt_pa = _format_assigned_comments_block(
                        steer_comment_ids_now,
                        list(canvas_settings.get("comments") or []),
                        existing_nodes=existing_nodes,
                        aliases=deps.aliases,
                    )
                    if ar_cmt_pa is not None and deps.point_anchor is None:
                        deps.point_anchor = ar_cmt_pa
                    for _acnid in ar_cmt_nids:
                        if _acnid not in deps.selected_node_ids:
                            deps.selected_node_ids.append(_acnid)
                    if ar_steer_cmt_blk:
                        wake_parts.append(ar_steer_cmt_blk)
                turn_has_assigned_comments = bool(rejected_cmt_reminder or steer_comment_ids_now)
                if steer_note_lines:
                    wake_parts.append("【用户补充指令】\n" + "\n".join(steer_note_lines))
                if steer_txts:
                    turn_intent = await _classify_drained_steer_probe_or_unsafe(
                        db,
                        steer_txts=steer_txts,
                        thread_id=run.thread_id,
                        current_run_id=run_id,
                        current_run_state=state,
                    )
                    if turn_intent is not None:
                        ar_hint = build_turn_intent_hint(turn_intent)
                        if ar_hint:
                            wake_parts.append(ar_hint)
                user_prompt_input = "\n\n".join(wake_parts)
            elif resume_reason == "approval_replaced":
                repl_prompt = str(state.get("resume_prompt") or run.goal)
                raw_ann = [
                    *list(
                        (
                            run_cfg.get("annotations")
                            if "annotations" in run_cfg
                            else msg_meta.get("annotations")
                        )
                        or []
                    ),
                    *steer_anns_now,
                ]
                turn_has_spatial_annotations = bool(raw_ann)
                has_steer_atts_repl = any(bool(s.get("attachments")) for s in queued_steers_now)
                has_new_repl_atts = bool(repl_turn_atts or has_steer_atts_repl)
                turn_new_attachments_present = has_new_repl_atts
                att_matched_ids, att_transient_nodes, att_block = _prepare_attachments_for_turn(
                    repl_turn_atts,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    aliases=deps.aliases,
                    start_index=repl_att_start_idx,
                )
                repl_comment_ids = list(
                    dict.fromkeys(
                        [
                            *[
                                str(cid).strip()
                                for cid in list(
                                    (
                                        run_cfg.get("comment_ids")
                                        if "comment_ids" in run_cfg
                                        else msg_meta.get("comment_ids")
                                    )
                                    or []
                                )
                                if str(cid or "").strip()
                            ],
                            *steer_comment_ids_now,
                        ]
                    )
                )
                repl_cmt_blk, repl_cmt_nids, repl_cmt_pa = _format_assigned_comments_block(
                    repl_comment_ids,
                    list(canvas_settings.get("comments") or []),
                    existing_nodes=existing_nodes,
                    aliases=deps.aliases,
                )
                if repl_cmt_pa is not None and deps.point_anchor is None:
                    deps.point_anchor = repl_cmt_pa
                eff_sel_repl = list(
                    dict.fromkeys([*selected_node_ids, *att_matched_ids, *repl_cmt_nids])
                )
                deps.selected_node_ids = eff_sel_repl
                ref_nodes = select_referenced_media_nodes(
                    all_nodes=existing_nodes,
                    selected_node_ids=eff_sel_repl,
                    prompt_text=repl_prompt,
                    deps=deps,
                )
                perceive_repl: list[CanvasNode] = []
                seen_repl_ids: set[str] = set()
                for cand_n in [*att_transient_nodes, *ref_nodes]:
                    if cand_n.id not in seen_repl_ids:
                        seen_repl_ids.add(cand_n.id)
                        perceive_repl.append(cand_n)
                repl_intent_text = "\n".join(p for p in [repl_prompt, *steer_txts] if p)
                repl_turn_has_style_cards = bool(
                    msg_meta.get("style_card_ids")
                    or any(s.get("style_card_ids") for s in queued_steers_now)
                )
                turn_intent = classify_turn_intent(
                    repl_intent_text,
                    has_attachments=has_new_repl_atts,
                    has_spatial_annotations=turn_has_spatial_annotations,
                    has_assigned_comments=bool(repl_comment_ids),
                    selected_count=len(eff_sel_repl),
                    referenced_node_count=len(ref_nodes),
                    resume_reason=resume_reason,
                    has_style_cards=repl_turn_has_style_cards,
                )
                turn_intent = await _apply_probe_followup_if_needed(
                    db,
                    intent=turn_intent,
                    prompt_text=repl_intent_text,
                    thread_id=run.thread_id,
                    current_run_id=run_id,
                    current_run_state=state,
                )
                if turn_intent is not None:
                    run_extra_state["turn_intent"] = turn_intent.to_dict()
                turn_has_assigned_comments = bool(repl_comment_ids)
                turn_has_style_cards = bool(
                    repl_turn_has_style_cards or deps.explicit_style_card_ids
                )
                pre_repl_effort = _call_resolve_effort(
                    thinking_effort,
                    goal=repl_prompt,
                    resume_reason=resume_reason,
                    has_media_or_attachments=bool(has_new_repl_atts or perceive_repl),
                    has_attachments=has_new_repl_atts,
                    has_spatial_annotations=turn_has_spatial_annotations,
                    has_assigned_comments=turn_has_assigned_comments,
                    has_style_cards=repl_turn_has_style_cards,
                    selected_count=len(eff_sel_repl),
                    canvas_node_count=len(existing_nodes),
                )
                skip_perception_fast_path = (
                    is_explicit_none_effort
                    or bool(turn_intent is not None and turn_intent.is_internal_probe)
                    or (
                        not has_new_repl_atts
                        and not turn_has_spatial_annotations
                        and not turn_has_assigned_comments
                        and not repl_turn_has_style_cards
                        and (
                            pre_repl_effort == "none"
                            or (
                                clean_effort_pref == "auto"
                                and _is_pure_structural_turn(
                                    repl_prompt,
                                    has_spatial_annotations=turn_has_spatial_annotations,
                                    has_attachments=has_new_repl_atts,
                                    has_assigned_comments=turn_has_assigned_comments,
                                )
                            )
                        )
                    )
                )
                perception_ctx_repl = ""
                perception_imgs_repl: list[Any] = []
                if not skip_perception_fast_path and perceive_repl:
                    perc_step_id = None
                    if ref_nodes:
                        perc_step_id = await _emit_step(
                            deps,
                            tool="perceive",
                            summary=f"正在理解选中的 {len(ref_nodes)} 个参考媒体节点...",
                            node_ids=[rn.id for rn in ref_nodes],
                            status="running",
                        )
                    perception = await _call_perceive_media_nodes(
                        db=db,
                        nodes=perceive_repl,
                        models=models,
                        storage=storage,
                        agent_model_spec=agent_model,
                        requester_user_id=req_uid,
                        aliases=deps.aliases,
                        spatial_annotations=deps.spatial_annotations,
                        character_cards=merged_char_cards,
                        explicit_character_ids=deps.explicit_character_ids,
                    )
                    if perc_step_id is not None:
                        await _emit_step(
                            deps,
                            tool="perceive",
                            summary=f"已读取 {len(ref_nodes)} 个参考媒体内容",
                            node_ids=[rn.id for rn in ref_nodes],
                            status="done",
                            step_id=perc_step_id,
                        )
                    perception_ctx_repl = perception.context_block
                    perception_imgs_repl = list(perception.binary_images or [])
                    has_media_context = bool(perception_imgs_repl or perception_ctx_repl)
                wake_parts.append(blackboard_str)
                if req_uid and not allow_sandbox:
                    from app.agents.tools.mcp_tools import (
                        load_active_user_mcp_connectors,
                        render_zone4_mcp_connectors_block,
                    )

                    active_mcp_conns = await load_active_user_mcp_connectors(
                        db, req_uid, connector_ids_filter=deps.mcp_connector_ids
                    )
                    mcp_zone4_blk = render_zone4_mcp_connectors_block(active_mcp_conns)
                    if mcp_zone4_blk:
                        wake_parts.append(mcp_zone4_blk)
                if perception_ctx_repl:
                    wake_parts.append(perception_ctx_repl)
                if att_block:
                    wake_parts.append(att_block)
                if repl_cmt_blk:
                    wake_parts.append(repl_cmt_blk)
                if raw_ann:
                    formatted_ann = _format_spatial_annotations(raw_ann)
                    if formatted_ann:
                        wake_parts.append(formatted_ann)
                repl_intent_hint = (
                    build_turn_intent_hint(turn_intent) if turn_intent is not None else ""
                )
                if repl_intent_hint:
                    wake_parts.append(repl_intent_hint)
                wake_parts.append(
                    f"【用户未批准上一批待审生成，并给出了新指令】\n{repl_prompt}\n"
                    "（上一批待确认生成任务已全部取消，请按新指令调整方案）"
                )
                steer_note_lines, _, _ = _format_queued_steers_notes(
                    queued_steers_now,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    deps=deps,
                )
                if steer_note_lines:
                    wake_parts.append("【用户补充指令】\n" + "\n".join(steer_note_lines))
                wake_text = "\n\n".join(wake_parts)
                user_prompt_input = (
                    [wake_text, *perception_imgs_repl]
                    if perception_imgs_repl
                    else wake_text
                )
            elif resume_reason == "user_steer":
                steer_lines, steer_focus_ids, steer_transient_nodes = _format_queued_steers_notes(
                    queued_steers_now,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    deps=deps,
                )
                if not steer_lines:
                    return await _restore_empty_steer_and_release(restored_history or None)

                wake_parts.append(blackboard_str)
                if req_uid and not allow_sandbox:
                    from app.agents.tools.mcp_tools import (
                        load_active_user_mcp_connectors,
                        render_zone4_mcp_connectors_block,
                    )

                    active_mcp_conns = await load_active_user_mcp_connectors(
                        db, req_uid, connector_ids_filter=deps.mcp_connector_ids
                    )
                    mcp_zone4_blk = render_zone4_mcp_connectors_block(active_mcp_conns)
                    if mcp_zone4_blk:
                        wake_parts.append(mcp_zone4_blk)
                if deps.active_generation_task_ids:
                    t_rows_bg = list(
                        (
                            await db.scalars(
                                select(TaskItem)
                                .where(TaskItem.id.in_(deps.active_generation_task_ids))
                                .order_by(TaskItem.created_at.asc())
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    )
                    bg_lines: list[str] = []
                    for tr in t_rows_bg:
                        al = deps.aliases.alias_of(tr.target_node_id or "")
                        if tr.status in ("pending", "ready", "running"):
                            bg_lines.append(
                                f"- [后台生成中 · {tr.status}] {al}「{tr.title}」(task_id={tr.id})"
                            )
                        elif tr.status == "completed":
                            bg_terminal_at_start.add(tr.id)
                            bg_lines.append(f"- [已完成] {al}「{tr.title}」(task_id={tr.id})")
                        else:
                            bg_terminal_at_start.add(tr.id)
                            err_s = f": {tr.error_message}" if tr.error_message else ""
                            bg_lines.append(
                                f"- [{tr.status}] {al}「{tr.title}」(task_id={tr.id}){err_s}"
                            )
                    if bg_lines:
                        wake_parts.append(
                            "【后台异步生成任务实时状态（未取消的任务仍在后台继续生成）】\n"
                            + "\n".join(bg_lines)
                        )
                steer_prompt_joined = "\n".join(
                    str(s.get("content") or "") for s in queued_steers_now
                )
                low_steer_prompt = steer_prompt_joined.strip().lower()
                is_steer_review_intent = any(
                    kw in low_steer_prompt for kw in _STEER_REVIEW_KEYWORDS
                )
                steer_cmt_blk, steer_cmt_nids, steer_cmt_pa = _format_assigned_comments_block(
                    steer_comment_ids_now,
                    list(canvas_settings.get("comments") or []),
                    existing_nodes=existing_nodes,
                    aliases=deps.aliases,
                )
                if steer_cmt_pa is not None and deps.point_anchor is None:
                    deps.point_anchor = steer_cmt_pa
                for _scnid in steer_cmt_nids:
                    if _scnid not in steer_focus_ids:
                        steer_focus_ids.append(_scnid)
                    if _scnid not in deps.selected_node_ids:
                        deps.selected_node_ids.append(_scnid)
                turn_has_spatial_annotations = bool(steer_anns_now)
                has_steer_atts = any(bool(s.get("attachments")) for s in queued_steers_now)
                turn_new_attachments_present = has_steer_atts
                steer_ref_nodes: list[CanvasNode] = []
                if (
                    steer_focus_ids
                    or turn_has_spatial_annotations
                    or is_steer_review_intent
                    or "@" in steer_prompt_joined
                    or "[" in steer_prompt_joined
                ):
                    cand_refs = select_referenced_media_nodes(
                        all_nodes=existing_nodes,
                        selected_node_ids=steer_focus_ids,
                        prompt_text=steer_prompt_joined,
                        spatial_annotations=steer_anns_now,
                        deps=deps,
                    )
                    if is_steer_review_intent and not cand_refs:
                        cand_refs = select_referenced_media_nodes(
                            all_nodes=existing_nodes,
                            selected_node_ids=steer_focus_ids,
                            prompt_text=f"{steer_prompt_joined}\n/review",
                            spatial_annotations=steer_anns_now,
                            deps=deps,
                        )
                    if (
                        steer_focus_ids
                        or turn_has_spatial_annotations
                        or is_steer_review_intent
                        or any(
                            bool(
                                n.title
                                and (
                                    f"@{n.title}" in steer_prompt_joined
                                    or f"[{n.title}]" in steer_prompt_joined
                                    or (
                                        len(n.title.strip()) >= 3
                                        and n.title.strip().lower() not in DEFAULT_GENERIC_TITLES
                                        and n.title.strip() in steer_prompt_joined
                                    )
                                )
                            )
                            for n in cand_refs
                        )
                    ):
                        steer_ref_nodes.extend(cand_refs)
                ordered_steer_refs: list[CanvasNode] = []
                seen_steer_ref_ids: set[str] = set()
                for cand_sn in [*steer_transient_nodes, *steer_ref_nodes]:
                    if cand_sn.id not in seen_steer_ref_ids:
                        seen_steer_ref_ids.add(cand_sn.id)
                        ordered_steer_refs.append(cand_sn)
                steer_ref_nodes = ordered_steer_refs
                steer_turn_has_style_cards = bool(
                    any(s.get("style_card_ids") for s in queued_steers_now)
                )
                turn_intent = classify_turn_intent(
                    steer_prompt_joined,
                    has_attachments=has_steer_atts,
                    has_spatial_annotations=turn_has_spatial_annotations,
                    has_assigned_comments=bool(steer_comment_ids_now),
                    selected_count=len(steer_focus_ids or deps.selected_node_ids),
                    referenced_node_count=len(steer_ref_nodes),
                    resume_reason=resume_reason,
                    has_style_cards=steer_turn_has_style_cards,
                )
                turn_intent = await _apply_probe_followup_if_needed(
                    db,
                    intent=turn_intent,
                    prompt_text=steer_prompt_joined,
                    thread_id=run.thread_id,
                    current_run_id=run_id,
                    current_run_state=state,
                )
                if turn_intent is not None:
                    run_extra_state["turn_intent"] = turn_intent.to_dict()
                turn_has_assigned_comments = bool(steer_comment_ids_now)
                turn_has_style_cards = steer_turn_has_style_cards
                pre_steer_effort = _call_resolve_effort(
                    thinking_effort,
                    goal=active_turn_goal,
                    resume_reason=resume_reason,
                    has_media_or_attachments=bool(has_steer_atts or steer_ref_nodes),
                    has_attachments=has_steer_atts,
                    has_spatial_annotations=turn_has_spatial_annotations,
                    has_assigned_comments=turn_has_assigned_comments,
                    has_style_cards=steer_turn_has_style_cards,
                    selected_count=len(steer_focus_ids or deps.selected_node_ids),
                    canvas_node_count=len(existing_nodes),
                )
                skip_perception_fast_path = (
                    is_explicit_none_effort
                    or turn_intent.is_internal_probe
                    or (
                        not has_steer_atts
                        and not turn_has_spatial_annotations
                        and not turn_has_assigned_comments
                        and not steer_turn_has_style_cards
                        and (
                            pre_steer_effort == "none"
                            or (
                                clean_effort_pref == "auto"
                                and _is_pure_structural_turn(
                                    active_turn_goal,
                                    has_spatial_annotations=turn_has_spatial_annotations,
                                    has_attachments=has_steer_atts,
                                    has_assigned_comments=turn_has_assigned_comments,
                                )
                            )
                        )
                    )
                )
                steer_perc_imgs: list[Any] = []
                if not skip_perception_fast_path and steer_ref_nodes:
                    steer_perception = await _call_perceive_media_nodes(
                        db=db,
                        nodes=steer_ref_nodes,
                        models=models,
                        storage=storage,
                        agent_model_spec=agent_model,
                        requester_user_id=req_uid,
                        aliases=deps.aliases,
                        spatial_annotations=deps.spatial_annotations,
                        character_cards=merged_char_cards,
                        explicit_character_ids=deps.explicit_character_ids,
                        deps=deps,
                    )
                    for srn in steer_ref_nodes:
                        if srn.id:
                            perceived_node_ids_in_turn.add(srn.id)
                    if steer_perception.context_block:
                        wake_parts.append(steer_perception.context_block)
                    steer_perc_imgs = list(steer_perception.binary_images or [])
                    has_media_context = bool(steer_perc_imgs or steer_perception.context_block)
                if steer_cmt_blk:
                    wake_parts.append(steer_cmt_blk)
                if steer_anns_now:
                    formatted_steer_ann = _format_spatial_annotations(steer_anns_now)
                    if formatted_steer_ann:
                        wake_parts.append(formatted_steer_ann)
                steer_intent_hint = (
                    build_turn_intent_hint(turn_intent) if turn_intent is not None else ""
                )
                if steer_intent_hint:
                    wake_parts.append(steer_intent_hint)
                if turn_intent is not None and turn_intent.is_internal_probe:
                    wake_parts.append(
                        "【用户在后台生成等待期间发来新指令】\n"
                        + "\n".join(steer_lines)
                        + "\n（请严格遵守上方保密红线直接文字回复，切勿调用任何工具。）"
                    )
                else:
                    wake_parts.append(
                        "【用户在后台生成等待期间发来新指令】\n"
                        + "\n".join(steer_lines)
                        + "\n（请直接响应用户新指令；如需取消排队中的后台任务可调用 cancel_generations，"
                        "如无需取消后台任务，正常回复后系统会自动继续等待剩余生成任务完成并唤醒你审片。）"
                    )
                wake_text = "\n\n".join(wake_parts)
                user_prompt_input = (
                    [wake_text, *steer_perc_imgs] if steer_perc_imgs else wake_text
                )
            elif resume_reason == "crash_recovery":
                wake_parts.append(blackboard_str)
                wake_parts.append(
                    "【服务重启自动续跑】请根据已有工具结果和当前画布状态继续完成用户目标，切勿重复已成功的操作。"
                )
                steer_note_lines, _, _ = _format_queued_steers_notes(
                    queued_steers_now,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    deps=deps,
                )
                if steer_comment_ids_now:
                    cr_steer_cmt_blk, cr_cmt_nids, cr_cmt_pa = _format_assigned_comments_block(
                        steer_comment_ids_now,
                        list(canvas_settings.get("comments") or []),
                        existing_nodes=existing_nodes,
                        aliases=deps.aliases,
                    )
                    if cr_cmt_pa is not None and deps.point_anchor is None:
                        deps.point_anchor = cr_cmt_pa
                    for _ccnid in cr_cmt_nids:
                        if _ccnid not in deps.selected_node_ids:
                            deps.selected_node_ids.append(_ccnid)
                    if cr_steer_cmt_blk:
                        wake_parts.append(cr_steer_cmt_blk)
                    turn_has_assigned_comments = True
                if steer_note_lines:
                    wake_parts.append("【用户补充指令】\n" + "\n".join(steer_note_lines))
                if steer_txts:
                    turn_intent = await _classify_drained_steer_probe_or_unsafe(
                        db,
                        steer_txts=steer_txts,
                        thread_id=run.thread_id,
                        current_run_id=run_id,
                        current_run_state=state,
                    )
                    if turn_intent is not None:
                        cr_hint = build_turn_intent_hint(turn_intent)
                        if cr_hint:
                            wake_parts.append(cr_hint)
                user_prompt_input = "\n\n".join(wake_parts)
            else:
                wake_parts.append(blackboard_str)
                wake_parts.append(f"【继续推进】用户最新指令：{run.goal}")
                steer_note_lines, _, _ = _format_queued_steers_notes(
                    queued_steers_now,
                    existing_nodes=existing_nodes,
                    canvas_id=eff_canvas_id,
                    deps=deps,
                )
                if steer_comment_ids_now:
                    oth_steer_cmt_blk, oth_cmt_nids, oth_cmt_pa = _format_assigned_comments_block(
                        steer_comment_ids_now,
                        list(canvas_settings.get("comments") or []),
                        existing_nodes=existing_nodes,
                        aliases=deps.aliases,
                    )
                    if oth_cmt_pa is not None and deps.point_anchor is None:
                        deps.point_anchor = oth_cmt_pa
                    for _ocnid in oth_cmt_nids:
                        if _ocnid not in deps.selected_node_ids:
                            deps.selected_node_ids.append(_ocnid)
                    if oth_steer_cmt_blk:
                        wake_parts.append(oth_steer_cmt_blk)
                    turn_has_assigned_comments = True
                if steer_note_lines:
                    wake_parts.append("【用户补充指令】\n" + "\n".join(steer_note_lines))
                if steer_txts:
                    turn_intent = await _classify_drained_steer_probe_or_unsafe(
                        db,
                        steer_txts=steer_txts,
                        thread_id=run.thread_id,
                        current_run_id=run_id,
                        current_run_state=state,
                    )
                    if turn_intent is not None:
                        oth_hint = build_turn_intent_hint(turn_intent)
                        if oth_hint:
                            wake_parts.append(oth_hint)
                user_prompt_input = "\n\n".join(wake_parts)
        else:
            if resume_reason == "user_steer" and not any(
                str(s.get("content") or "").strip()
                or s.get("attachments")
                or s.get("annotations")
                or s.get("comment_ids")
                or s.get("character_ids")
                or s.get("style_card_ids")
                or s.get("selected_node_ids")
                for s in queued_steers_now
            ):
                return await _restore_empty_steer_and_release(None)

            if latest_user_msg:
                excl_msg_ids.add(latest_user_msg.id)
            for smid in list(run_cfg.get("steered_message_ids") or []):
                if smid:
                    excl_msg_ids.add(str(smid))
            for qs in queued_steers_now:
                if qs.get("message_id"):
                    excl_msg_ids.add(str(qs["message_id"]))
            preloaded_titles: dict[str, str] = {}
            preloaded_grp_ids: set[str] = set()
            for _en in existing_nodes:
                if is_group_node(_en):
                    preloaded_grp_ids.add(_en.id)
                _t = (
                    _en.title or ("新建组" if is_group_node(_en) else _en.node_type) or ""
                ).strip()
                if _t:
                    preloaded_titles[_en.id] = _t
            restored_history, usage_meta = await build_thread_history_messages(
                db=db,
                canvas=canvas,
                thread_id=run.thread_id,
                exclude_message_ids=excl_msg_ids or None,
                exclude_run_id=run_id,
                models=models,
                model_spec=agent_model,
                user_cache_key=cache_user_tag,
                precompact_tokens=compact_spec["precompact_tokens"],
                hard_compact_tokens=compact_spec["hard_tokens"],
                keep_recent_tokens=compact_spec["keep_recent_tokens"],
                preloaded_node_titles=preloaded_titles,
                preloaded_group_ids=preloaded_grp_ids,
            )
            deps.loaded_skills.clear()
            history_prefix_len = len(restored_history)
            run_extra_state["history_prefix_len"] = history_prefix_len
            att_matched_ids, att_transient_nodes, att_block = _prepare_attachments_for_turn(
                attachments,
                existing_nodes=existing_nodes,
                canvas_id=eff_canvas_id,
                aliases=deps.aliases,
            )
            steer_note_lines, steer_focus_init, steer_trans_init = _format_queued_steers_notes(
                queued_steers_now,
                existing_nodes=existing_nodes,
                canvas_id=eff_canvas_id,
                deps=deps,
            )
            init_anns_combined = [
                *list(
                    (
                        run_cfg.get("annotations")
                        if "annotations" in run_cfg
                        else msg_meta.get("annotations")
                    )
                    or []
                ),
                *steer_anns_now,
            ]
            turn_has_spatial_annotations = bool(init_anns_combined)
            init_comment_ids_combined = list(
                dict.fromkeys(
                    [
                        *[
                            str(cid).strip()
                            for cid in list(
                                (
                                    run_cfg.get("comment_ids")
                                    if "comment_ids" in run_cfg
                                    else msg_meta.get("comment_ids")
                                )
                                or []
                            )
                            if str(cid or "").strip()
                        ],
                        *steer_comment_ids_now,
                    ]
                )
            )
            turn_has_assigned_comments = bool(init_comment_ids_combined)
            init_cmt_blk, init_cmt_nids, init_cmt_pa = _format_assigned_comments_block(
                init_comment_ids_combined,
                list(canvas_settings.get("comments") or []),
                existing_nodes=existing_nodes,
                aliases=deps.aliases,
            )
            if init_cmt_pa is not None and deps.point_anchor is None:
                deps.point_anchor = init_cmt_pa
            eff_sel_init = list(
                dict.fromkeys(
                    [*selected_node_ids, *att_matched_ids, *steer_focus_init, *init_cmt_nids]
                )
            )
            deps.selected_node_ids = eff_sel_init
            ref_nodes = select_referenced_media_nodes(
                all_nodes=existing_nodes,
                selected_node_ids=eff_sel_init,
                prompt_text=active_turn_goal,
                deps=deps,
            )
            perceive_init: list[CanvasNode] = []
            seen_init_ids: set[str] = set()
            for cand_n in [*att_transient_nodes, *steer_trans_init, *ref_nodes]:
                if cand_n.id not in seen_init_ids:
                    seen_init_ids.add(cand_n.id)
                    perceive_init.append(cand_n)
            has_any_atts = bool(
                attachments
                or cfg_turn_atts
                or steer_trans_init
                or any(bool(s.get("attachments")) for s in queued_steers_now)
            )
            turn_new_attachments_present = has_any_atts
            init_intent_text = "\n".join(
                p for p in [active_turn_goal or run.goal or "", *steer_txts] if p
            )
            init_turn_has_style_cards = bool(
                deps.explicit_style_card_ids
                or any(s.get("style_card_ids") for s in queued_steers_now)
            )
            turn_intent = classify_turn_intent(
                init_intent_text,
                has_attachments=has_any_atts,
                has_spatial_annotations=turn_has_spatial_annotations,
                has_assigned_comments=bool(init_comment_ids_combined),
                selected_count=len(eff_sel_init),
                referenced_node_count=len(ref_nodes),
                resume_reason=resume_reason,
                has_style_cards=init_turn_has_style_cards,
            )
            turn_intent = await _apply_probe_followup_if_needed(
                db,
                intent=turn_intent,
                prompt_text=init_intent_text,
                thread_id=run.thread_id,
                current_run_id=run_id,
            )
            if turn_intent is not None:
                run_extra_state["turn_intent"] = turn_intent.to_dict()
            turn_has_style_cards = init_turn_has_style_cards
            pre_init_effort = _call_resolve_effort(
                thinking_effort,
                goal=active_turn_goal,
                resume_reason=resume_reason,
                has_media_or_attachments=bool(has_any_atts or perceive_init),
                has_attachments=has_any_atts,
                has_spatial_annotations=turn_has_spatial_annotations,
                has_assigned_comments=turn_has_assigned_comments,
                has_style_cards=init_turn_has_style_cards,
                selected_count=len(eff_sel_init),
                canvas_node_count=len(existing_nodes),
            )
            skip_perception_fast_path = (
                is_explicit_none_effort
                or turn_intent.is_internal_probe
                or (
                    not has_any_atts
                    and not turn_has_spatial_annotations
                    and not turn_has_assigned_comments
                    and not init_turn_has_style_cards
                    and (
                        pre_init_effort == "none"
                        or (
                            clean_effort_pref == "auto"
                            and _is_pure_structural_turn(
                                active_turn_goal,
                                has_spatial_annotations=turn_has_spatial_annotations,
                                has_attachments=has_any_atts,
                                has_assigned_comments=turn_has_assigned_comments,
                            )
                        )
                    )
                )
            )
            init_perc_ctx = ""
            init_perc_imgs: list[Any] = []
            if not skip_perception_fast_path and perceive_init:
                perc_step_id = None
                if ref_nodes:
                    perc_step_id = await _emit_step(
                        deps,
                        tool="perceive",
                        summary=f"正在理解选中的 {len(ref_nodes)} 个参考媒体节点...",
                        node_ids=[rn.id for rn in ref_nodes],
                        status="running",
                    )
                perception = await _call_perceive_media_nodes(
                    db=db,
                    nodes=perceive_init,
                    models=models,
                    storage=storage,
                    agent_model_spec=agent_model,
                    requester_user_id=req_uid,
                    aliases=deps.aliases,
                    spatial_annotations=deps.spatial_annotations,
                    character_cards=merged_char_cards,
                    explicit_character_ids=deps.explicit_character_ids,
                )
                if perc_step_id is not None:
                    await _emit_step(
                        deps,
                        tool="perceive",
                        summary=f"已读取 {len(ref_nodes)} 个参考媒体内容",
                        node_ids=[rn.id for rn in ref_nodes],
                        status="done",
                        step_id=perc_step_id,
                    )
                init_perc_ctx = perception.context_block
                init_perc_imgs = list(perception.binary_images or [])
                has_media_context = bool(init_perc_imgs or init_perc_ctx)
            m_cfg_s = getattr(models, "settings", None)
            has_search_provider_key = (
                allow_sandbox
                or m_cfg_s is None
                or bool(
                    getattr(m_cfg_s, "deepseek_api_key", "")
                    or getattr(m_cfg_s, "volcengine_ark_api_key", "")
                )
            )
            entry_parts = [blackboard_str]
            entry_parts.append(
                "智能搜索开关状态: "
                + (
                    "已开启（需要最新资讯或抓网页时可调用 web_search / web_fetch）"
                    if (web_search_enabled and has_search_provider_key)
                    else (
                        "未就绪（需配置 DeepSeek 或火山方舟 Key 后才可调用 web_search，请勿调用 web_search）"
                        if web_search_enabled
                        else "未开启（请勿调用 web_search / web_fetch）"
                    )
                )
            )
            if m_cfg_s is not None and not allow_sandbox:
                entry_parts.append(_build_configured_media_engines_line(m_cfg_s))
            if req_uid and not allow_sandbox:
                from app.agents.tools.mcp_tools import (
                    load_active_user_mcp_connectors,
                    render_zone4_mcp_connectors_block,
                )

                active_mcp_conns = await load_active_user_mcp_connectors(
                    db, req_uid, connector_ids_filter=deps.mcp_connector_ids
                )
                mcp_zone4_blk = render_zone4_mcp_connectors_block(active_mcp_conns)
                if mcp_zone4_blk:
                    entry_parts.append(mcp_zone4_blk)
            if init_perc_ctx:
                entry_parts.append(init_perc_ctx)
            if att_block:
                entry_parts.append(att_block)
            if init_cmt_blk:
                entry_parts.append(init_cmt_blk)
            if init_anns_combined:
                formatted_ann = _format_spatial_annotations(init_anns_combined)
                if formatted_ann:
                    entry_parts.append(formatted_ann)
            goal_block = run.goal
            if steer_note_lines:
                goal_block += "\n\n【用户紧接着补充的指令】\n" + "\n".join(steer_note_lines)
            intent_hint = build_turn_intent_hint(turn_intent) if turn_intent is not None else ""
            if intent_hint:
                entry_parts.append(intent_hint)
            entry_parts.append(f"【用户当前消息】\n{goal_block}")
            entry_text = "\n\n".join(entry_parts)
            user_prompt_input = (
                [entry_text, *init_perc_imgs] if init_perc_imgs else entry_text
            )

        is_internal_probe_turn = bool(turn_intent is not None and turn_intent.is_internal_probe)
        deps.prior_turn_was_internal_probe = bool(
            is_internal_probe_turn
            or await _was_previous_turn_internal_probe(
                db,
                thread_id=run.thread_id,
                current_run_id=run_id,
                current_run_state=state if saved_messages_json else None,
            )
        )
        if is_internal_probe_turn:
            deps.mid_turn_internal_probe_blocked = True
        is_chitchat_turn = bool(turn_intent is not None and turn_intent.is_chitchat)
        # Adaptive routing only applies under `auto` effort (explicit user effort choices are respected);
        # internal_probe ALWAYS forces effort=none, cheap Flash model, low cap, and tool_choice=none.
        is_seed_evolving_agent = "seed-evolving" in (agent_model or "").lower() or (
            not (agent_model or "").strip()
            and override_model is None
            and not bool(getattr(getattr(models, "settings", None), "deepseek_api_key", ""))
            and bool(getattr(getattr(models, "settings", None), "volcengine_ark_api_key", ""))
        )
        adaptive_chitchat = is_chitchat_turn and clean_effort_pref == "auto"
        if is_internal_probe_turn:
            resolved_effort = "none"
        elif is_explicit_none_effort:
            resolved_effort = "none"
        elif adaptive_chitchat:
            resolved_effort = "none"
        elif skip_perception_fast_path and clean_effort_pref == "auto":
            resolved_effort = "none"
        elif is_seed_evolving_agent and clean_effort_pref in (
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ):
            resolved_effort = clean_effort_pref
        else:
            resolved_effort = _call_resolve_effort(
                thinking_effort,
                goal=active_turn_goal,
                resume_reason=resume_reason,
                has_media_or_attachments=bool(turn_new_attachments_present or has_media_context),
                has_attachments=turn_new_attachments_present,
                has_spatial_annotations=turn_has_spatial_annotations,
                has_assigned_comments=turn_has_assigned_comments,
                has_style_cards=turn_has_style_cards,
                selected_count=len(deps.selected_node_ids),
                canvas_node_count=len(existing_nodes),
                all_generations_succeeded=all_gen_succeeded,
            )
        turn_model_spec = (
            downgrade_agent_model_for_chitchat(agent_model)
            if (is_internal_probe_turn or adaptive_chitchat)
            else agent_model
        )
        if override_model is None:
            resolved_prov_obj, resolved_mid = models.resolve_agent_llm(turn_model_spec)
            turn_provider = str(getattr(resolved_prov_obj, "provider_name", "") or "").strip()
            turn_model_id = str(resolved_mid or "").strip()
            resolved_model_spec = (
                f"{turn_provider}:{turn_model_id}" if turn_provider else turn_model_id
            )
            deps.agent_model = resolved_model_spec
        else:
            resolved_model_spec = turn_model_spec
            deps.agent_model = turn_model_spec
            if ":" in turn_model_spec:
                turn_provider, turn_model_id = (p.strip() for p in turn_model_spec.split(":", 1))
            else:
                turn_provider = (
                    "volcengine"
                    if any(k in turn_model_spec.lower() for k in ("doubao", "seed-", "ep-"))
                    else ("deepseek" if "deepseek" in turn_model_spec.lower() else "")
                )
                turn_model_id = turn_model_spec.strip()
        restored_history = _strip_foreign_thinking_parts(restored_history, turn_provider)
        m_cfg_agent_ws = getattr(models, "settings", None)
        effective_web_search_enabled = bool(
            web_search_enabled
            and (
                allow_sandbox
                or m_cfg_agent_ws is None
                or bool(
                    getattr(m_cfg_agent_ws, "deepseek_api_key", "")
                    or getattr(m_cfg_agent_ws, "volcengine_ark_api_key", "")
                )
            )
        )
        turn_max_output_tokens = (
            INTERNAL_PROBE_MAX_OUTPUT_TOKENS
            if is_internal_probe_turn
            else (
                CHITCHAT_MAX_OUTPUT_TOKENS
                if (adaptive_chitchat or (is_chitchat_turn and resolved_effort == "none"))
                else None
            )
        )
        # Snapshot immutable run identifiers as plain scalars so any tool-level `db.rollback()`
        # inside `agent.iter()` (which expires ORM objects on `db`) can never trigger a lazy
        # attribute refresh (`MissingGreenlet`) on `run.canvas_id` / `run.thread_id`.
        run_canvas_id = str(run.canvas_id)
        run_thread_id = run.thread_id
        if turn_intent is not None:
            log_turn_intent(
                run_id=run_id,
                canvas_id=run_canvas_id,
                intent=turn_intent,
                routed={
                    "effort": resolved_effort,
                    "model": resolved_model_spec,
                    "max_output_tokens": turn_max_output_tokens,
                    "disable_tools": is_internal_probe_turn,
                },
            )
            run_extra_state["turn_intent"] = {
                **turn_intent.to_dict(),
                "routed_effort": resolved_effort,
                "routed_model": resolved_model_spec,
                "max_output_tokens": turn_max_output_tokens,
                "disable_tools": is_internal_probe_turn,
            }
        else:
            # Clear any stale `turn_intent` from a previous turn in this Run (e.g. `generation_done`)
            run_extra_state["turn_intent"] = None
        cache_user_tag = f"lumen_{req_uid or 'anon'}_{run_thread_id or run_canvas_id}"
        agent = build_unified_canvas_agent(
            models,
            model_spec=resolved_model_spec,
            thinking_effort=resolved_effort,
            web_search=effective_web_search_enabled,
            user_cache_key=cache_user_tag,
            override_model=override_model,
            max_output_tokens=turn_max_output_tokens,
            disable_tools=is_internal_probe_turn,
        )

        turn_audit_params: dict[str, Any] = {
            "thinking_effort": resolved_effort,
            "requested_thinking_effort": thinking_effort,
            "web_search": web_search_enabled,
            "mode": gen_mode,
            "media_tier": media_tier,
            "resume_reason": resume_reason,
        }
        if turn_intent is not None:
            turn_audit_params["turn_intent"] = {
                "label": turn_intent.label,
                "is_internal_probe": turn_intent.is_internal_probe,
                "disable_tools": is_internal_probe_turn,
                "max_output_tokens": turn_max_output_tokens,
            }
        turn_audit = await begin_audit(
            category="agent_chat",
            provider=turn_provider,
            model_id=turn_model_id,
            action="agent_turn",
            input_summary=active_turn_goal,
            input_payload={
                "goal": active_turn_goal,
                "resume_reason": resume_reason,
                "attachments": [
                    {
                        "name": a.get("name") or a.get("title"),
                        "mime_type": a.get("mime_type"),
                        "node_id": a.get("node_id"),
                    }
                    for a in deps.attachments[:10]
                    if isinstance(a, dict)
                ],
                "selected_node_ids": list(deps.selected_node_ids[:20]),
            },
            params=turn_audit_params,
            preloaded_user=user,
            preloaded_canvas=canvas,
            preloaded_folder=folder,
        )

        is_replaced_turn = resume_reason == "approval_replaced"
        init_text = "" if is_replaced_turn else str(state.get("partial_text") or "")
        init_thinking = "" if is_replaced_turn else str(state.get("partial_thinking") or "")
        throttler = _AuditedDeltaStreamThrottler(
            canvas_id=run_canvas_id,
            run_id=run_id,
            thread_id=run_thread_id,
            aliases=deps.aliases,
            initial_step=int(state.get("throttler_step") or 0),
            emitted_any_text=(
                False if is_replaced_turn else bool(state.get("throttler_emitted", False))
            ),
            initial_seq=int(state.get("throttler_seq") or 0),
            initial_text=init_text,
            initial_thinking=init_thinking,
            initial_thinking_sec=(
                0.0 if is_replaced_turn else float(state.get("throttler_thinking_sec") or 0.0)
            ),
            audit_handle=turn_audit,
        )
        final_output_text = ""
        wall_clock_timed_out = False
        all_msgs: list[ModelMessage] = list(restored_history)
        model_step_num = throttler.step_idx
        latest_input_tokens = int(usage_meta.get("tokens") or 0)
        latest_cache_hit_rate: float | None = usage_meta.get("cache_hit_rate")
        compacted_count = int(usage_meta.get("compacted_count") or 0)
        can_stream = (
            override_model is None or getattr(override_model, "stream_function", None) is not None
        )
        base_llm_cny = float(deps.cost.llm_cny or 0.0)
        prev_cum_in = 0
        prev_cum_cache = 0
        prev_cum_out = 0
        prev_cum_reason = 0
        prev_cum_audio_in = 0
        prev_cum_audio_cache = 0
        prev_cum_video_in = 0
        prev_cum_video_cache = 0

        def _harvest_vendor_req_ids(msgs_seq: list[ModelMessage], start_idx: int) -> None:
            for msg_item in msgs_seq[start_idx:]:
                if isinstance(msg_item, ModelResponse):
                    rid_val = str(getattr(msg_item, "provider_response_id", None) or "").strip()
                    if rid_val and rid_val not in audit_vendor_req_ids:
                        audit_vendor_req_ids.append(rid_val)

        def _accumulate_usage_deltas(
            u_obj: Any,
        ) -> tuple[int, int, int, int, int, int, int, int]:
            nonlocal prev_cum_in, prev_cum_cache, prev_cum_out, prev_cum_reason
            nonlocal prev_cum_audio_in, prev_cum_audio_cache, prev_cum_video_in, prev_cum_video_cache
            nonlocal audit_total_in, audit_total_cache, audit_total_out, audit_total_reasoning
            nonlocal audit_total_audio_in, audit_total_audio_cache
            nonlocal audit_total_video_in, audit_total_video_cache
            if u_obj is None:
                return 0, 0, 0, 0, 0, 0, 0, 0
            cum_in = int(getattr(u_obj, "input_tokens", 0) or 0)
            cum_cache = int(getattr(u_obj, "cache_read_tokens", 0) or 0)
            cum_out = int(getattr(u_obj, "output_tokens", 0) or 0)
            u_det = getattr(u_obj, "details", None)
            det_dict = u_det if isinstance(u_det, dict) else {}
            prompt_det = (
                det_dict.get("prompt_tokens_details")
                if isinstance(det_dict.get("prompt_tokens_details"), dict)
                else {}
            )
            cached_det = (
                prompt_det.get("cached_tokens_details")
                if isinstance(prompt_det.get("cached_tokens_details"), dict)
                else {}
            )
            raw_reason = getattr(u_obj, "output_reasoning_tokens", None)
            if not raw_reason:
                raw_reason = det_dict.get("reasoning_tokens")
            cum_reason = int(raw_reason or 0)

            raw_audio_in = getattr(u_obj, "input_audio_tokens", None)
            if not raw_audio_in:
                raw_audio_in = (
                    det_dict.get("input_audio_tokens")
                    or det_dict.get("audio_input_tokens")
                    or det_dict.get("audio_tokens")
                    or prompt_det.get("audio_tokens")
                    or 0
                )
            cum_audio_in = int(raw_audio_in or 0)

            raw_audio_cache = getattr(u_obj, "cache_audio_read_tokens", None)
            if not raw_audio_cache:
                raw_audio_cache = (
                    det_dict.get("cache_audio_read_tokens")
                    or det_dict.get("audio_cache_read_tokens")
                    or det_dict.get("cached_audio_tokens")
                    or det_dict.get("audio_cached_tokens")
                    or prompt_det.get("cached_audio_tokens")
                    or cached_det.get("audio_tokens")
                    or 0
                )
            cum_audio_cache = int(raw_audio_cache or 0)

            raw_video_in = getattr(u_obj, "input_video_tokens", None)
            if not raw_video_in:
                raw_video_in = (
                    det_dict.get("video_tokens")
                    or det_dict.get("video_input_tokens")
                    or det_dict.get("input_video_tokens")
                    or prompt_det.get("video_tokens")
                    or 0
                )
            cum_video_in = int(raw_video_in or 0)

            raw_video_cache = getattr(u_obj, "cache_video_read_tokens", None)
            if not raw_video_cache:
                raw_video_cache = (
                    det_dict.get("cached_video_tokens")
                    or det_dict.get("video_cached_tokens")
                    or det_dict.get("video_cache_read_tokens")
                    or det_dict.get("cache_video_read_tokens")
                    or prompt_det.get("cached_video_tokens")
                    or cached_det.get("video_tokens")
                    or 0
                )
            cum_video_cache = int(raw_video_cache or 0)

            delta_in = max(0, cum_in - prev_cum_in)
            delta_cache = max(0, cum_cache - prev_cum_cache)
            delta_out = max(0, cum_out - prev_cum_out)
            delta_reason = max(0, cum_reason - prev_cum_reason)
            delta_audio_in = max(0, cum_audio_in - prev_cum_audio_in)
            delta_audio_cache = max(0, cum_audio_cache - prev_cum_audio_cache)
            delta_video_in = max(0, cum_video_in - prev_cum_video_in)
            delta_video_cache = max(0, cum_video_cache - prev_cum_video_cache)
            (
                prev_cum_in,
                prev_cum_cache,
                prev_cum_out,
                prev_cum_reason,
                prev_cum_audio_in,
                prev_cum_audio_cache,
                prev_cum_video_in,
                prev_cum_video_cache,
            ) = (
                cum_in,
                cum_cache,
                cum_out,
                cum_reason,
                cum_audio_in,
                cum_audio_cache,
                cum_video_in,
                cum_video_cache,
            )
            audit_total_in += delta_in
            audit_total_cache += delta_cache
            audit_total_out += delta_out
            audit_total_reasoning += delta_reason
            audit_total_audio_in += delta_audio_in
            audit_total_audio_cache += delta_audio_cache
            audit_total_video_in += delta_video_in
            audit_total_video_cache += delta_video_cache
            return (
                delta_in,
                delta_cache,
                delta_out,
                delta_reason,
                delta_audio_in,
                delta_audio_cache,
                delta_video_in,
                delta_video_cache,
            )

        def _capture_agent_run_telemetry(agent_run_obj: Any, start_idx: int) -> None:
            nonlocal all_msgs
            try:
                raw_u = getattr(agent_run_obj, "usage", None)
                u_val = (
                    raw_u
                    if hasattr(raw_u, "input_tokens")
                    else (raw_u() if callable(raw_u) else raw_u)
                )
                _accumulate_usage_deltas(u_val)
            except Exception:
                pass
            try:
                msgs_now = list(agent_run_obj.all_messages())
                if len(msgs_now) > len(all_msgs):
                    all_msgs = msgs_now
                _harvest_vendor_req_ids(msgs_now, start_idx)
            except Exception:
                pass

        async def _sync_usage(agent_run_obj: Any, start_idx: int = 0) -> None:
            nonlocal latest_input_tokens, latest_cache_hit_rate, base_llm_cny
            raw_u = getattr(agent_run_obj, "usage", None)
            u = (
                raw_u
                if hasattr(raw_u, "input_tokens")
                else (raw_u() if callable(raw_u) else raw_u)
            )
            if u is None:
                return
            msgs_so_far = list(agent_run_obj.all_messages())
            _harvest_vendor_req_ids(msgs_so_far, start_idx)
            step_in, step_cache, _ = _extract_latest_step_tokens(msgs_so_far, u)
            if step_in > 0:
                latest_input_tokens = step_in
                latest_cache_hit_rate = round(min(1.0, step_cache / step_in), 3)
            (
                delta_in,
                delta_cache,
                delta_out,
                delta_reason,
                delta_audio_in,
                delta_audio_cache,
                delta_video_in,
                delta_video_cache,
            ) = _accumulate_usage_deltas(u)
            if delta_in > 0 or delta_out > 0 or delta_audio_in > 0 or delta_video_in > 0:
                step_usage_dict: dict[str, Any] = {
                    "input_tokens": delta_in,
                    "cache_read_tokens": delta_cache,
                    "output_tokens": delta_out,
                }
                if delta_reason > 0:
                    step_usage_dict["reasoning_tokens"] = delta_reason
                if delta_audio_in > 0:
                    step_usage_dict["input_audio_tokens"] = delta_audio_in
                    step_usage_dict["audio_input_tokens"] = delta_audio_in
                if delta_audio_cache > 0:
                    step_usage_dict["cache_audio_read_tokens"] = delta_audio_cache
                    step_usage_dict["audio_cache_read_tokens"] = delta_audio_cache
                if delta_video_in > 0:
                    step_usage_dict["video_tokens"] = delta_video_in
                if delta_video_cache > 0:
                    step_usage_dict["cached_video_tokens"] = delta_video_cache
                if delta_video_in > 0 or delta_video_cache > 0:
                    step_det: dict[str, int] = {}
                    if delta_video_in > 0:
                        step_det["video_tokens"] = delta_video_in
                    if delta_video_cache > 0:
                        step_det["cached_video_tokens"] = delta_video_cache
                    step_usage_dict["details"] = step_det
                step_cost = calculate_actual_cost_cny(
                    category="agent_chat",
                    provider=turn_provider,
                    model_id=turn_model_id,
                    usage=step_usage_dict,
                ).cost_cny
                base_llm_cny = round(base_llm_cny + step_cost, 6)
                deps.cost.llm_cny = base_llm_cny
            await _safe_publish(
                run_canvas_id,
                CanvasEvent(
                    type="run.cost",
                    canvas_id=run_canvas_id,
                    run_id=run_id,
                    thread_id=run_thread_id,
                    data={"run_id": run_id, **deps.cost.to_dict()},
                ),
            )

        is_auto_effort = (thinking_effort or "auto").strip().lower() == "auto"
        wrapup_state = {"downgrade_next": False}

        def _step_model_settings(_ctx: Any) -> dict[str, Any] | None:
            if is_auto_effort and wrapup_state["downgrade_next"]:
                if turn_provider == "deepseek":
                    return {
                        "openai_reasoning_effort": _call_resolve_effort(
                            thinking_effort, goal=active_turn_goal, is_wrapup_step=True
                        )
                    }
                if turn_provider == "volcengine":
                    return {
                        "extra_body": {
                            "thinking": {"type": "enabled"},
                            "reasoning_effort": "low",
                        }
                    }
            return None

        turn_msg_offset = len(restored_history)
        eval_trace_override_msgs: list[ModelMessage] | None = None

        def _record_eval_turn(
            *,
            raw_reply_text: str,
            final_run_status: str,
            error_code: str | None = None,
            override_messages: list[ModelMessage] | None = None,
        ) -> None:
            collector = _get_eval_trace_collector()
            if collector is None:
                return
            try:
                raw_s = str(raw_reply_text or "")
                final_s, _ = _sanitize_reply_with_entity_links(raw_s.strip(), deps.aliases)
                latency_ms = max(0, int((time.perf_counter() - wall_t0) * 1000))
                ttft_ms = turn_audit.first_token_ms if turn_audit is not None else None
                base_ti_snap = (
                    dict(run_extra_state["turn_intent"])
                    if isinstance(run_extra_state.get("turn_intent"), dict)
                    else (turn_intent.to_dict() if turn_intent is not None else None)
                )
                mid_ti_snap = getattr(deps, "mid_turn_guard_intent", None)
                ti_snapshot = (
                    {**(base_ti_snap or {}), **mid_ti_snap}
                    if isinstance(mid_ti_snap, dict)
                    else base_ti_snap
                )
                effective_override = (
                    override_messages
                    if override_messages is not None
                    else eval_trace_override_msgs
                )
                turn_messages = (
                    list(effective_override)
                    if effective_override is not None
                    else list(all_msgs[turn_msg_offset:])
                )
                turn_steps = list(deps.steps[turn_start_step_len:])
                turn_cost_cny = round(
                    max(0.0, float(deps.cost.spent_cny or 0.0) - turn_start_spent_cny),
                    6,
                )
                collector.record_turn(
                    resume_reason=resume_reason,
                    turn_intent=ti_snapshot,
                    routed_model=resolved_model_spec,
                    routed_effort=resolved_effort,
                    disable_tools=is_internal_probe_turn,
                    messages=turn_messages,
                    raw_reply=raw_s,
                    final_reply=final_s,
                    steps=turn_steps,
                    pending_confirmations=list(deps.pending_confirmations),
                    client_actions=list(deps.client_actions),
                    ttft_ms=ttft_ms,
                    latency_ms=latency_ms,
                    input_tokens=audit_total_in,
                    cache_read_tokens=audit_total_cache,
                    output_tokens=audit_total_out,
                    reasoning_tokens=audit_total_reasoning,
                    cost_cny=turn_cost_cny,
                    final_run_status=final_run_status,
                    error_code=error_code,
                )
            except Exception as exc:
                logger.warning("Failed to record eval trace turn for run %s: %s", run_id, exc)

        attempt = 0
        overflow_retried = 0
        empty_output_retried = False
        while True:
            attempt += 1
            audit_attempts = attempt
            prev_cum_in = prev_cum_cache = prev_cum_out = prev_cum_reason = 0
            prev_cum_audio_in = prev_cum_audio_cache = prev_cum_video_in = prev_cum_video_cache = 0
            attempt_start_hist_len = len(restored_history)
            turn_usage_limits = (
                UsageLimits(request_limit=1, tool_calls_limit=0)
                if is_internal_probe_turn
                else UsageLimits(request_limit=_ar.MAX_AGENT_STEPS)
            )
            try:
                async with agent.iter(
                    user_prompt_input,
                    deps=deps,
                    message_history=restored_history or None,
                    model_settings=_step_model_settings,  # type: ignore[arg-type]
                    usage_limits=turn_usage_limits,
                ) as agent_run:
                    try:
                        async for node in agent_run:
                            if lease_lost.is_set():
                                turn_audit_status = "cancelled"
                                turn_audit_outcome = "lease_superseded"
                                turn_audit_output_text = final_output_text or throttler.accumulated_text
                                return {"status": "lease_superseded", "run_id": run_id}
                            if await _ar.is_run_cancelled(run_id):
                                deps.suspend_reason = "cancelled"
                                break
                            if (time.perf_counter() - wall_t0) > MAX_WALL_CLOCK_SECONDS:
                                wall_clock_timed_out = True
                                final_output_text = (
                                    "本次任务运行已达单次 10 分钟安全时长上限，已完成的操作已保留在画布上。"
                                )
                                break

                            if Agent.is_model_request_node(node):
                                if deps.cost.is_exhausted():
                                    deps.suspend_reason = "budget_exhausted"
                                    break
                                # Release any clean read-only PG transaction BEFORE every LLM
                                # streaming or non-streaming call so no connection idles in tx.
                                await release_readonly_tx(db)
                                try:
                                    hist_ref = agent_run.ctx.state.message_history
                                    if hist_ref:
                                        hist_ref[:] = _call_prune_observations(hist_ref, deps=deps)
                                except Exception:
                                    pass
                                model_step_num += 1
                                audit_step_count += 1
                                throttler.begin_model_step(model_step_num)
                                if can_stream:
                                    await stream_model_request_step(
                                        node=node,
                                        agent_run=agent_run,
                                        deps=deps,
                                        throttler=throttler,
                                    )
                                    await _sync_usage(agent_run, attempt_start_hist_len)
                                    wrapup_state["downgrade_next"] = False
                                    all_msgs = list(agent_run.all_messages())
                                    if lease_lost.is_set():
                                        turn_audit_status = "cancelled"
                                        turn_audit_outcome = "lease_superseded"
                                        turn_audit_output_text = (
                                            final_output_text or throttler.accumulated_text
                                        )
                                        return {"status": "lease_superseded", "run_id": run_id}
                                    if (
                                        all_msgs
                                        and isinstance(all_msgs[-1], ModelResponse)
                                        and any(
                                            isinstance(p, ToolCallPart) for p in all_msgs[-1].parts
                                        )
                                    ):
                                        run_extra_state["crash_recovery_count"] = 0
                                        still_owner, _ = await _persist_run_state(
                                            run_id,
                                            deps,
                                            messages=all_msgs,
                                            lease_epoch=lease_epoch,
                                            throttler=throttler,
                                            extra_state=run_extra_state,
                                        )
                                        if not still_owner:
                                            lease_lost.set()
                                            turn_audit_status = "cancelled"
                                            turn_audit_outcome = "lease_superseded"
                                            turn_audit_output_text = (
                                                final_output_text or throttler.accumulated_text
                                            )
                                            return {"status": "lease_superseded", "run_id": run_id}

                            elif Agent.is_call_tools_node(node):
                                wrapup_state["downgrade_next"] = False
                                try:
                                    fresh_active_ids, _ = await _refresh_presence_and_viewport(
                                        run_canvas_id, req_uid, client_id
                                    )
                                    deps.active_node_ids = fresh_active_ids
                                except Exception:
                                    pass
                                if not can_stream:
                                    await _sync_usage(agent_run, attempt_start_hist_len)
                                    all_msgs = list(agent_run.all_messages())
                                    if lease_lost.is_set():
                                        turn_audit_status = "cancelled"
                                        turn_audit_outcome = "lease_superseded"
                                        turn_audit_output_text = (
                                            final_output_text or throttler.accumulated_text
                                        )
                                        return {"status": "lease_superseded", "run_id": run_id}
                                    if (
                                        all_msgs
                                        and isinstance(all_msgs[-1], ModelResponse)
                                        and any(
                                            isinstance(p, ToolCallPart) for p in all_msgs[-1].parts
                                        )
                                    ):
                                        run_extra_state["crash_recovery_count"] = 0
                                        still_owner, _ = await _persist_run_state(
                                            run_id,
                                            deps,
                                            messages=all_msgs,
                                            lease_epoch=lease_epoch,
                                            throttler=throttler,
                                            extra_state=run_extra_state,
                                        )
                                        if not still_owner:
                                            lease_lost.set()
                                            turn_audit_status = "cancelled"
                                            turn_audit_outcome = "lease_superseded"
                                            turn_audit_output_text = (
                                                final_output_text or throttler.accumulated_text
                                            )
                                            return {"status": "lease_superseded", "run_id": run_id}
                                called_tool_names: list[str] = []
                                async with node.stream(agent_run.ctx) as _tool_stream:
                                    async for tev in _tool_stream:
                                        if isinstance(tev, FunctionToolCallEvent):
                                            if turn_audit is not None:
                                                turn_audit.mark_first_token()
                                            tc_part = tev.part
                                            called_tool_names.append(tc_part.tool_name)
                                            audit_called_tools.append(tc_part.tool_name)
                                            tc_id_s = str(tc_part.tool_call_id or "")
                                            if tc_id_s:
                                                async with deps.op_lock:
                                                    if (
                                                        tc_id_s not in deps.active_tool_step_ids
                                                        and tc_id_s
                                                        not in deps.completed_tool_step_ids
                                                    ):
                                                        reused_ui_sid: int | None = None
                                                        if (
                                                            tc_part.tool_name == "ui_action"
                                                            and isinstance(deps.steps, list)
                                                            and deps.steps
                                                        ):
                                                            tail_st = deps.steps[-1]
                                                            if (
                                                                str(tail_st.get("tool") or "")
                                                                == "ui_action"
                                                                and str(tail_st.get("status") or "")
                                                                == "running"
                                                                and str(
                                                                    tail_st.get("summary") or ""
                                                                ).startswith(
                                                                    "正在准备界面快捷操作"
                                                                )
                                                            ):
                                                                cand_sid = int(
                                                                    tail_st.get("step") or -1
                                                                )
                                                                if cand_sid > 0:
                                                                    reused_ui_sid = cand_sid
                                                        if reused_ui_sid is not None:
                                                            deps.active_tool_step_ids[tc_id_s] = (
                                                                reused_ui_sid
                                                            )
                                                        else:
                                                            sid = await _emit_step(
                                                                deps,
                                                                tool=tc_part.tool_name,
                                                                summary=_friendly_tool_running_label(
                                                                    tc_part.tool_name
                                                                ),
                                                                status="running",
                                                                tool_call_id=tc_id_s,
                                                            )
                                                            if (
                                                                tc_id_s
                                                                not in deps.completed_tool_step_ids
                                                            ):
                                                                deps.active_tool_step_ids.setdefault(
                                                                    tc_id_s, sid
                                                                )
                                async with deps.op_lock:
                                    if deps.active_tool_step_ids:
                                        for leftover_sid in list(
                                            dict.fromkeys(deps.active_tool_step_ids.values())
                                        ):
                                            existing_step = next(
                                                (
                                                    st_item
                                                    for st_item in deps.steps
                                                    if int(st_item.get("step") or -1) == leftover_sid
                                                ),
                                                None,
                                            )
                                            if (
                                                existing_step
                                                and existing_step.get("status") == "running"
                                            ):
                                                clean_sum = str(
                                                    existing_step.get("summary") or "已完成"
                                                ).removesuffix("...")
                                                await _emit_step(
                                                    deps,
                                                    tool=str(existing_step.get("tool") or "tool"),
                                                    summary=clean_sum,
                                                    node_ids=list(
                                                        existing_step.get("node_ids") or []
                                                    ),
                                                    status="done",
                                                    step_id=leftover_sid,
                                                )
                                        deps.active_tool_step_ids.clear()
                                    deps.completed_tool_step_ids.clear()
                                    if isinstance(deps.steps, list) and len(deps.steps) > 1:
                                        _dedup_steps: list[dict[str, Any]] = []
                                        _dropped_running_ui: list[dict[str, Any]] = []
                                        for _st in deps.steps:
                                            _is_ui = (
                                                str(_st.get("tool") or "") == "ui_action"
                                                and str(_st.get("summary") or "").startswith(
                                                    "正在准备界面快捷操作"
                                                )
                                            )
                                            if (
                                                _dedup_steps
                                                and _is_ui
                                                and str(_dedup_steps[-1].get("tool") or "")
                                                == "ui_action"
                                                and str(
                                                    _dedup_steps[-1].get("summary") or ""
                                                ).startswith("正在准备界面快捷操作")
                                            ):
                                                if str(_st.get("status") or "") == "running":
                                                    _dropped_running_ui.append(dict(_st))
                                                continue
                                            _dedup_steps.append(_st)
                                        if len(_dedup_steps) != len(deps.steps):
                                            deps.steps[:] = _dedup_steps
                                        for _dr_st in _dropped_running_ui:
                                            _dr_sid = int(_dr_st.get("step") or -1)
                                            if _dr_sid <= 0:
                                                continue
                                            _done_ui = {
                                                "step": _dr_sid,
                                                "tool": "ui_action",
                                                "summary": "正在准备界面快捷操作",
                                                "node_ids": list(_dr_st.get("node_ids") or []),
                                                "status": "done",
                                                "timestamp": datetime.now(UTC).isoformat(),
                                            }
                                            await _safe_publish(
                                                deps.canvas_id,
                                                CanvasEvent(
                                                    type="agent.step",
                                                    canvas_id=deps.canvas_id,
                                                    run_id=deps.run_id or None,
                                                    thread_id=deps.thread_id,
                                                    data={
                                                        "run_id": deps.run_id,
                                                        **_done_ui,
                                                        "cursor_pos": None,
                                                    },
                                                ),
                                            )
                                all_msgs = list(agent_run.all_messages())
                                next_req = getattr(getattr(node, "_next_node", None), "request", None)
                                if isinstance(next_req, ModelRequest) and (
                                    not all_msgs or all_msgs[-1] is not next_req
                                ):
                                    all_msgs.append(next_req)

                                if (
                                    is_auto_effort
                                    and "generate" in called_tool_names
                                    and deps.suspend_reason is None
                                    and not deps.loop_breaker_triggered
                                ):
                                    latest_req = (
                                        all_msgs[-1]
                                        if all_msgs and isinstance(all_msgs[-1], ModelRequest)
                                        else None
                                    )
                                    step_returns = (
                                        [p for p in latest_req.parts if isinstance(p, ToolReturnPart)]
                                        if latest_req is not None
                                        else []
                                    )
                                    all_ok = bool(step_returns) and all(
                                        not str(tr.content or "").startswith(
                                            ("无法派发生成", "画布操作失败", "预算不足", "派发生成任务")
                                        )
                                        and "尚未派发" not in str(tr.content or "")
                                        for tr in step_returns
                                    )
                                    wrapup_state["downgrade_next"] = all_ok
                                else:
                                    wrapup_state["downgrade_next"] = False

                                run_extra_state["crash_recovery_count"] = 0
                                still_owner, _ = await _persist_run_state(
                                    run_id,
                                    deps,
                                    messages=all_msgs,
                                    lease_epoch=lease_epoch,
                                    throttler=throttler,
                                    extra_state=run_extra_state,
                                )
                                if not still_owner:
                                    turn_audit_status = "cancelled"
                                    turn_audit_outcome = "lease_superseded"
                                    turn_audit_output_text = (
                                        final_output_text or throttler.accumulated_text
                                    )
                                    return {"status": "lease_superseded", "run_id": run_id}
                                if deps.suspend_reason in (
                                    "waiting_generation",
                                    "waiting_approval",
                                    "cancelled",
                                ):
                                    break
                                if deps.loop_breaker_triggered:
                                    break

                            elif Agent.is_end_node(node):
                                if not can_stream:
                                    await _sync_usage(agent_run, attempt_start_hist_len)
                                final_output_text = str(node.data.output or "")
                                if final_output_text and turn_audit is not None:
                                    turn_audit.mark_first_token()
                                run_extra_state["crash_recovery_count"] = 0
                                all_msgs = list(agent_run.all_messages())

                        if not final_output_text and agent_run.result is not None:
                            final_output_text = str(agent_run.result.output or "")
                            all_msgs = list(agent_run.all_messages())
                    finally:
                        _capture_agent_run_telemetry(agent_run, attempt_start_hist_len)

                # Retry once if initial model step produced completely empty text and zero tool calls
                had_tool_calls = any(
                    isinstance(m, ModelResponse)
                    and any(isinstance(p, ToolCallPart) for p in m.parts)
                    for m in all_msgs[attempt_start_hist_len:]
                )
                if (
                    not empty_output_retried
                    and not final_output_text.strip()
                    and not throttler.accumulated_text.strip()
                    and not had_tool_calls
                    and deps.suspend_reason is None
                    and not deps.loop_breaker_triggered
                    and not wall_clock_timed_out
                ):
                    empty_output_retried = True
                    all_msgs = list(restored_history)
                    await throttler.reset_for_retry()
                    await asyncio.sleep(0.4 * random.uniform(0.85, 1.15))
                    continue
                break
            except UsageLimitExceeded:
                if is_internal_probe_turn:
                    safe_refusal = (
                        "作为 Lumen 创作助手，不便透露系统内部的技术架构、工具定义与指令细节。"
                        "我可以继续协助你进行分镜、生图、视频或配音等画布创作。"
                    )
                    await throttler.reset_for_retry()
                    throttler.accumulated_text = ""
                    throttler.accumulated_thinking = ""
                    throttler.emitted_any_text = False
                    async with deps.op_lock:
                        if deps.active_tool_step_ids:
                            dangling_sids = set(deps.active_tool_step_ids.values())
                            deps.steps = [
                                st_item
                                for st_item in deps.steps
                                if int(st_item.get("step") or -1) not in dangling_sids
                            ]
                            deps.active_tool_step_ids.clear()
                    # Snapshot blocked rogue tool call messages BEFORE resetting `all_msgs` for re-parking.
                    probe_trace_msgs = list(all_msgs[turn_msg_offset:])
                    # Drop any rogue blocked ToolCallPart response from `all_msgs` before re-parking.
                    all_msgs = list(restored_history)
                    has_active_bg_tasks = False
                    if (
                        resume_reason in ("user_steer", "approval_rejected")
                        and deps.active_generation_task_ids
                    ):
                        bg_probe_rows = list(
                            (
                                await db.scalars(
                                    select(TaskItem)
                                    .where(TaskItem.id.in_(deps.active_generation_task_ids))
                                    .execution_options(populate_existing=True)
                                )
                            ).all()
                        )
                        has_active_bg_tasks = any(
                            r.status in ("pending", "ready", "running")
                            or (
                                r.status == "completed"
                                and (
                                    not r.target_node_id
                                    or r.target_node_id not in perceived_node_ids_in_turn
                                )
                            )
                            or (r.status == "failed" and r.id not in bg_terminal_at_start)
                            for r in bg_probe_rows
                        )
                    if has_active_bg_tasks:
                        eval_trace_override_msgs = probe_trace_msgs
                        final_output_text = safe_refusal
                        turn_audit_error_code = "internal_probe_tool_blocked"
                        break
                    ctx_u, _, compacted_count = await _finalize_thread_context_meter(
                        db,
                        canvas_id=run_canvas_id,
                        thread_id=run_thread_id,
                        agent_model=agent_model,
                        models=models,
                        latest_input_tokens=latest_input_tokens,
                        latest_cache_hit_rate=latest_cache_hit_rate,
                        reply_text=safe_refusal,
                        fallback_compacted_count=compacted_count,
                    )
                    _record_eval_turn(
                        raw_reply_text=safe_refusal,
                        final_run_status="completed",
                        error_code="internal_probe_tool_blocked",
                        override_messages=probe_trace_msgs,
                    )
                    await _conclude_run(
                        db=db,
                        run=run,
                        deps=deps,
                        reply_text=safe_refusal,
                        status="completed",
                        error_code=None,
                        thinking_seconds=None,
                        context_tokens=int((ctx_u or {}).get("tokens") or latest_input_tokens),
                        cache_hit_rate=latest_cache_hit_rate,
                        compacted_count=compacted_count,
                        context_usage=ctx_u,
                        user_cache_key=cache_user_tag,
                        lease_epoch=lease_epoch,
                        extra_state=run_extra_state,
                    )
                    turn_audit_status = "success"
                    turn_audit_error_code = "internal_probe_tool_blocked"
                    turn_audit_outcome = "internal_probe_tool_blocked"
                    turn_audit_output_text = safe_refusal
                    return {"status": "completed", "run_id": run_id}

                await throttler.flush()
                async with deps.op_lock:
                    if deps.active_tool_step_ids:
                        for leftover_sid in list(dict.fromkeys(deps.active_tool_step_ids.values())):
                            existing_step = next(
                                (
                                    st_item
                                    for st_item in deps.steps
                                    if int(st_item.get("step") or -1) == leftover_sid
                                ),
                                None,
                            )
                            if existing_step and existing_step.get("status") == "running":
                                clean_sum = str(
                                    existing_step.get("summary") or "已完成"
                                ).removesuffix("...")
                                await _emit_step(
                                    deps,
                                    tool=str(existing_step.get("tool") or "tool"),
                                    summary=clean_sum,
                                    node_ids=list(existing_step.get("node_ids") or []),
                                    status="done",
                                    step_id=leftover_sid,
                                )
                        deps.active_tool_step_ids.clear()
                if not deps.suggestions:
                    deps.suggestions = ["继续完成剩余步骤"]
                step_cap_reply = throttler.accumulated_text or (
                    f"已完成前 {_ar.MAX_AGENT_STEPS} 步画布编排与操作，已达单轮安全步数上限，"
                    "已完成的内容均保留在画布上。点击下方「继续完成剩余步骤」即可接着推进。"
                )
                ctx_u, _, compacted_count = await _finalize_thread_context_meter(
                    db,
                    canvas_id=run_canvas_id,
                    thread_id=run_thread_id,
                    agent_model=agent_model,
                    models=models,
                    latest_input_tokens=latest_input_tokens,
                    latest_cache_hit_rate=latest_cache_hit_rate,
                    reply_text=step_cap_reply,
                    fallback_compacted_count=compacted_count,
                )
                _record_eval_turn(
                    raw_reply_text=step_cap_reply,
                    final_run_status="completed",
                    error_code="step_limit_reached",
                )
                await _conclude_run(
                    db=db,
                    run=run,
                    deps=deps,
                    reply_text=step_cap_reply,
                    status="completed",
                    error_code="step_limit_reached",
                    thinking_seconds=throttler.real_thinking_seconds,
                    context_tokens=int((ctx_u or {}).get("tokens") or latest_input_tokens),
                    cache_hit_rate=latest_cache_hit_rate,
                    compacted_count=compacted_count,
                    context_usage=ctx_u,
                    user_cache_key=cache_user_tag,
                    lease_epoch=lease_epoch,
                    extra_state=run_extra_state,
                )
                turn_audit_status = "success"
                turn_audit_error_code = "step_limit_reached"
                turn_audit_outcome = "step_limit_reached"
                turn_audit_output_text = step_cap_reply
                return {"status": "completed", "run_id": run_id, "step_limit_reached": True}
            except Exception as exc:
                async def _cleanup_dangling_tool_steps(*, emit_error: bool = False) -> None:
                    async with deps.op_lock:
                        deps.completed_tool_step_ids.clear()
                        if not deps.active_tool_step_ids:
                            return
                        dangling_sids = set(deps.active_tool_step_ids.values())
                        if emit_error:
                            for leftover_sid in list(
                                dict.fromkeys(deps.active_tool_step_ids.values())
                            ):
                                existing_step = next(
                                    (
                                        st_item
                                        for st_item in deps.steps
                                        if int(st_item.get("step") or -1) == leftover_sid
                                    ),
                                    None,
                                )
                                if existing_step and existing_step.get("status") == "running":
                                    clean_sum = str(
                                        existing_step.get("summary") or "执行中断"
                                    ).removesuffix("...")
                                    await _emit_step(
                                        deps,
                                        tool=str(existing_step.get("tool") or "tool"),
                                        summary=clean_sum,
                                        node_ids=list(existing_step.get("node_ids") or []),
                                        status="error",
                                        step_id=leftover_sid,
                                    )
                        else:
                            deps.steps = [
                                st_item
                                for st_item in deps.steps
                                if int(st_item.get("step") or -1) not in dangling_sids
                            ]
                        deps.active_tool_step_ids.clear()

                if (
                    _is_context_overflow_error(exc)
                    and overflow_retried < 1
                    and canvas is not None
                    and run_thread_id
                ):
                    refreshed_canvas = await db.scalar(
                        select(Canvas)
                        .where(Canvas.id == run_canvas_id)
                        .execution_options(populate_existing=True)
                    )
                    canvas = refreshed_canvas
                    if canvas is not None:
                        overflow_retried += 1
                        base_llm_cny = deps.cost.llm_cny
                        await _cleanup_dangling_tool_steps(emit_error=False)
                        await throttler.reset_for_retry()
                        comp_res = await compact_thread_history(
                            db=db,
                            canvas=canvas,
                            thread_id=run_thread_id,
                            models=models,
                            keep_recent_tokens=compact_spec["keep_recent_tokens"],
                            force=True,
                            exclude_message_ids=excl_msg_ids or None,
                            exclude_run_id=run_id,
                            model_spec=agent_model,
                            user_cache_key=cache_user_tag,
                        )
                        compacted_count = int(comp_res.get("compacted_count") or compacted_count)
                        deps.loaded_skills.clear()
                        canvas = await db.scalar(
                            select(Canvas)
                            .where(Canvas.id == run_canvas_id)
                            .execution_options(populate_existing=True)
                        )
                        compacted_prefix, usage_meta = await build_thread_history_messages(
                            db=db,
                            canvas=canvas,
                            thread_id=run_thread_id,
                            exclude_message_ids=excl_msg_ids or None,
                            exclude_run_id=run_id,
                            models=models,
                            model_spec=agent_model,
                            user_cache_key=cache_user_tag,
                            precompact_tokens=compact_spec["precompact_tokens"],
                            hard_compact_tokens=compact_spec["hard_tokens"],
                            keep_recent_tokens=compact_spec["keep_recent_tokens"],
                        )
                        compacted_count = int(
                            usage_meta.get("compacted_count") or compacted_count
                        )
                        progressed_in_turn = any(
                            isinstance(m, ModelResponse)
                            for m in all_msgs[attempt_start_hist_len:]
                        )
                        if progressed_in_turn:
                            intra_msgs = list(all_msgs)
                            if intra_msgs and isinstance(intra_msgs[-1], ModelResponse):
                                dangling_ovf = [
                                    p for p in intra_msgs[-1].parts if isinstance(p, ToolCallPart)
                                ]
                                if dangling_ovf:
                                    intra_msgs.append(
                                        ModelRequest(
                                            parts=[
                                                ToolReturnPart(
                                                    tool_name=tc.tool_name,
                                                    content=_build_dangling_tool_return_text(
                                                        tc, deps.executed_tool_calls, resume_reason
                                                    ),
                                                    tool_call_id=tc.tool_call_id,
                                                )
                                                for tc in dangling_ovf
                                            ]
                                        )
                                    )
                            if not saved_messages_json:
                                run_suffix = intra_msgs[attempt_start_hist_len:]
                                prior_run_suffix_len = 0
                            else:
                                split_idx = _find_current_run_suffix_start(
                                    intra_msgs, history_prefix_len
                                )
                                run_suffix = intra_msgs[split_idx:]
                                prior_run_suffix_len = max(0, turn_msg_offset - split_idx)
                            combined_msgs = [*compacted_prefix, *run_suffix]
                            history_prefix_len = len(compacted_prefix)
                            run_extra_state["history_prefix_len"] = history_prefix_len
                            restored_history = _strip_foreign_thinking_parts(
                                _call_prune_observations(
                                    combined_msgs, max_obs_tokens=16_000, deps=deps
                                ),
                                turn_provider,
                            )
                            turn_msg_offset = min(
                                len(restored_history),
                                history_prefix_len + prior_run_suffix_len,
                            )
                            all_msgs = list(restored_history)
                            saved_messages_json = True
                            user_prompt_input = (
                                "（上下文已自动压缩精简，请基于上方已完成的工具结果继续推进，切勿重复已执行的操作）"
                            )
                        else:
                            if saved_messages_json:
                                split_idx = _find_current_run_suffix_start(
                                    restored_history, history_prefix_len
                                )
                                prior_run_suffix_len = max(0, turn_msg_offset - split_idx)
                                combined_msgs = [
                                    *compacted_prefix,
                                    *restored_history[split_idx:],
                                ]
                                history_prefix_len = len(compacted_prefix)
                                run_extra_state["history_prefix_len"] = history_prefix_len
                                restored_history = _strip_foreign_thinking_parts(
                                    _call_prune_observations(
                                        combined_msgs, max_obs_tokens=16_000, deps=deps
                                    ),
                                    turn_provider,
                                )
                                turn_msg_offset = min(
                                    len(restored_history),
                                    history_prefix_len + prior_run_suffix_len,
                                )
                            else:
                                restored_history = _strip_foreign_thinking_parts(
                                    compacted_prefix,
                                    turn_provider,
                                )
                                history_prefix_len = len(restored_history)
                                run_extra_state["history_prefix_len"] = history_prefix_len
                                turn_msg_offset = history_prefix_len
                            all_msgs = list(restored_history)
                        continue

                if _is_retryable_llm_error(exc) and attempt < 3:
                    base_llm_cny = deps.cost.llm_cny
                    await _cleanup_dangling_tool_steps(emit_error=False)
                    await throttler.reset_for_retry()
                    progressed_in_turn = any(
                        isinstance(m, ModelResponse)
                        for m in all_msgs[attempt_start_hist_len:]
                    )
                    if progressed_in_turn:
                        intra_retry = list(all_msgs)
                        if intra_retry and isinstance(intra_retry[-1], ModelResponse):
                            dangling_retry = [
                                p for p in intra_retry[-1].parts if isinstance(p, ToolCallPart)
                            ]
                            if dangling_retry:
                                intra_retry.append(
                                    ModelRequest(
                                        parts=[
                                            ToolReturnPart(
                                                tool_name=tc.tool_name,
                                                content=_build_dangling_tool_return_text(
                                                    tc, deps.executed_tool_calls, resume_reason
                                                ),
                                                tool_call_id=tc.tool_call_id,
                                            )
                                            for tc in dangling_retry
                                        ]
                                    )
                                )
                        restored_history = intra_retry
                        all_msgs = list(restored_history)
                        saved_messages_json = saved_messages_json or True
                        user_prompt_input = (
                            "（网络瞬态波动已恢复，请基于上方已完成的工具结果继续收尾，"
                            "切勿重复已执行的操作）"
                        )
                    else:
                        all_msgs = list(restored_history)
                    await asyncio.sleep(_compute_retry_delay_sec(exc, attempt))
                    continue
                await _cleanup_dangling_tool_steps(emit_error=True)
                err_code, friendly = _classify_llm_error(
                    exc,
                    turn_provider=turn_provider,
                    turn_model_id=turn_model_id,
                )
                _record_eval_turn(
                    raw_reply_text=friendly,
                    final_run_status="failed",
                    error_code=err_code,
                )
                await _conclude_run(
                    db=db,
                    run=run,
                    deps=deps,
                    reply_text=friendly,
                    status="failed",
                    error_code=err_code,
                    context_tokens=latest_input_tokens,
                    cache_hit_rate=latest_cache_hit_rate,
                    compacted_count=compacted_count,
                    user_cache_key=cache_user_tag,
                    lease_epoch=lease_epoch,
                    extra_state=run_extra_state,
                )
                turn_audit_status = "failed"
                turn_audit_error = exc
                turn_audit_error_code = err_code
                turn_audit_outcome = "failed"
                turn_audit_output_text = friendly
                return {"status": "failed", "run_id": run_id, "error": friendly}

        await throttler.flush()

        # Re-hydrate `run` in case any tool call executed `db.rollback()`
        refreshed_run_post = await db.scalar(
            select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        )
        if refreshed_run_post is None:
            return {"status": "not_found", "run_id": run_id}
        run = refreshed_run_post

        if deps.suspend_reason == "cancelled":
            turn_audit_status = "cancelled"
            turn_audit_outcome = "cancelled"
            turn_audit_output_text = final_output_text or throttler.accumulated_text
            # If `/stop` already transitioned this Run to `cancelled` and emitted `run.stopped`,
            # exit cleanly without emitting a duplicate `run.stopped` event!
            if run.status == "cancelled":
                _record_eval_turn(
                    raw_reply_text=turn_audit_output_text,
                    final_run_status="cancelled",
                )
                return {"status": "cancelled", "run_id": run_id}
            cancel_reply = "已停止本次执行，已完成的部分操作仍保留在画布上，可随时点击「撤销」。"
            ctx_u, _, compacted_count = await _finalize_thread_context_meter(
                db,
                canvas_id=run.canvas_id,
                thread_id=run.thread_id,
                agent_model=agent_model,
                models=models,
                latest_input_tokens=latest_input_tokens,
                latest_cache_hit_rate=latest_cache_hit_rate,
                reply_text=cancel_reply,
                fallback_compacted_count=compacted_count,
            )
            _record_eval_turn(
                raw_reply_text=cancel_reply,
                final_run_status="cancelled",
            )
            await _conclude_run(
                db=db,
                run=run,
                deps=deps,
                reply_text=cancel_reply,
                status="cancelled",
                context_tokens=int((ctx_u or {}).get("tokens") or latest_input_tokens),
                cache_hit_rate=latest_cache_hit_rate,
                compacted_count=compacted_count,
                context_usage=ctx_u,
                user_cache_key=cache_user_tag,
                lease_epoch=lease_epoch,
                extra_state=run_extra_state,
            )
            return {"status": "cancelled", "run_id": run_id}

        if deps.suspend_reason == "budget_exhausted":
            deps.client_actions.append(
                {"run_id": run_id, "action": "open_settings", "node_ids": [], "label": "调整预算"}
            )
            budget_msg = (
                f"已达到单次任务预算上限（¥{deps.cost.budget_cny:.2f}），"
                "已完成的部分操作保留在画布上，你可以在「个人设置」中调高或清空预算上限后继续。"
            )
            ctx_u, _, compacted_count = await _finalize_thread_context_meter(
                db,
                canvas_id=run.canvas_id,
                thread_id=run.thread_id,
                agent_model=agent_model,
                models=models,
                latest_input_tokens=latest_input_tokens,
                latest_cache_hit_rate=latest_cache_hit_rate,
                reply_text=budget_msg,
                fallback_compacted_count=compacted_count,
            )
            _record_eval_turn(
                raw_reply_text=budget_msg,
                final_run_status="completed",
                error_code="budget_exceeded",
            )
            await _conclude_run(
                db=db,
                run=run,
                deps=deps,
                reply_text=budget_msg,
                status="completed",
                error_code="budget_exceeded",
                context_tokens=int((ctx_u or {}).get("tokens") or latest_input_tokens),
                cache_hit_rate=latest_cache_hit_rate,
                compacted_count=compacted_count,
                context_usage=ctx_u,
                user_cache_key=cache_user_tag,
                lease_epoch=lease_epoch,
                extra_state=run_extra_state,
            )
            turn_audit_status = "success"
            turn_audit_error_code = "budget_exceeded"
            turn_audit_outcome = "budget_exhausted"
            turn_audit_output_text = budget_msg
            return {"status": "completed", "run_id": run_id}

        if deps.loop_breaker_triggered:
            breaker_msg = (
                "检测到连续重复相同调用已自动熔断停止，"
                "已完成的部分操作保留在画布上，你可以换一种描述方式重试。"
            )
            ctx_u, _, compacted_count = await _finalize_thread_context_meter(
                db,
                canvas_id=run.canvas_id,
                thread_id=run.thread_id,
                agent_model=agent_model,
                models=models,
                latest_input_tokens=latest_input_tokens,
                latest_cache_hit_rate=latest_cache_hit_rate,
                reply_text=breaker_msg,
                fallback_compacted_count=compacted_count,
            )
            _record_eval_turn(
                raw_reply_text=breaker_msg,
                final_run_status="completed",
                error_code="loop_breaker",
            )
            await _conclude_run(
                db=db,
                run=run,
                deps=deps,
                reply_text=breaker_msg,
                status="completed",
                error_code="loop_breaker",
                context_tokens=int((ctx_u or {}).get("tokens") or latest_input_tokens),
                cache_hit_rate=latest_cache_hit_rate,
                compacted_count=compacted_count,
                context_usage=ctx_u,
                user_cache_key=cache_user_tag,
                lease_epoch=lease_epoch,
                extra_state=run_extra_state,
            )
            turn_audit_status = "success"
            turn_audit_error_code = "loop_breaker"
            turn_audit_outcome = "loop_breaker"
            turn_audit_output_text = breaker_msg
            return {"status": "completed", "run_id": run_id}

        # When woken by `user_steer` (or `approval_rejected` with live Batch 1 tasks), only re-park
        # in `waiting_generation` if tasks are still in-flight or newly completed/failed without being
        # perceived during this turn (preventing duplicate `generation_done` double-reviews!).
        if (
            resume_reason in ("user_steer", "approval_rejected")
            and deps.suspend_reason is None
            and deps.active_generation_task_ids
        ):
            bg_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.id.in_(deps.active_generation_task_ids))
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            has_in_flight = any(r.status in ("pending", "ready", "running") for r in bg_rows)
            inspected_in_turn = set(perceived_node_ids_in_turn)
            for st_item in deps.steps[turn_start_step_len:]:
                if st_item.get("tool") in ("inspect", "perceive"):
                    for nid_s in list(st_item.get("node_ids") or []):
                        if nid_s:
                            inspected_in_turn.add(str(nid_s))
            has_unperceived_completed = any(
                r.status == "completed"
                and (not r.target_node_id or r.target_node_id not in inspected_in_turn)
                for r in bg_rows
            )
            has_newly_failed = any(
                r.status == "failed" and r.id not in bg_terminal_at_start for r in bg_rows
            )
            should_repark = has_in_flight or has_unperceived_completed or has_newly_failed
            if should_repark:
                deps.suspend_reason = "waiting_generation"
            else:
                deps.active_generation_task_ids = []

        # High-cost single-task approval guard (`HIGH_COST_APPROVAL_THRESHOLD_CNY = ¥10.0`):
        # Even in `auto` generation mode, any unapproved task exceeding ¥10.0 (and its downstream
        # dependents) is converted into `waiting_approval` so extreme-cost tasks require confirmation.
        if deps.active_generation_task_ids and deps.suspend_reason in (
            None,
            "waiting_generation",
            "waiting_approval",
        ):
            cand_act_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(
                            TaskItem.run_id == run_id,
                            TaskItem.id.in_(list(deps.active_generation_task_ids)),
                            TaskItem.status.in_(("pending", "ready")),
                        )
                        .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            high_cost_seed_ids: set[str] = set()
            for r_act in cand_act_rows:
                pl_act = dict(r_act.result_payload or {})
                if (
                    not pl_act.get("explicitly_approved")
                    and not pl_act.get("high_cost_approved")
                    and (
                        bool(pl_act.get("high_cost_guard"))
                        or requires_high_cost_approval(pl_act.get("estimated_cny"))
                    )
                ):
                    high_cost_seed_ids.add(r_act.id)
            if high_cost_seed_ids:
                gated_ids = set(high_cost_seed_ids)
                changed_hc = True
                while changed_hc:
                    changed_hc = False
                    for r_act in cand_act_rows:
                        if r_act.id not in gated_ids and any(
                            dep_id in gated_ids for dep_id in list(r_act.depends_on or [])
                        ):
                            gated_ids.add(r_act.id)
                            changed_hc = True
                gated_rows = [r_act for r_act in cand_act_rows if r_act.id in gated_ids]
                gated_nids = [str(r.target_node_id) for r in gated_rows if r.target_node_id]
                gated_nodes_by_id: dict[str, CanvasNode] = {}
                if gated_nids:
                    gn_rows = list(
                        (
                            await db.scalars(
                                select(CanvasNode)
                                .where(CanvasNode.id.in_(gated_nids))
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
                parked_for_cs = [
                    gnd for gnd in gated_nodes_by_id.values() if gnd.status == "needs_review"
                ]
                if parked_for_cs and deps.changeset:
                    cs_holder: dict[str, Any] = {"changeset": deps.changeset}
                    _refresh_changeset_node_timestamps(cs_holder, parked_for_cs)
                    deps.changeset = list(cs_holder.get("changeset") or [])
                gen_hc, res_hc = await _recompute_task_costs_ssot(db, run_id)
                deps.cost.generation_cny = gen_hc
                deps.cost.reserved_cny = res_hc
                await db.commit()
                deps.active_generation_task_ids = [
                    tid for tid in deps.active_generation_task_ids if tid not in gated_ids
                ]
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
                    await _safe_publish(
                        run.canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=run.canvas_id,
                            run_id=run_id,
                            node_id=pnd.id,
                            data={"status": "needs_review", "progress": 0},
                        ),
                    )
                for gr in gated_rows:
                    gr_pl = dict(gr.result_payload or {})
                    await _safe_publish(
                        gr.canvas_id,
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

        if deps.suspend_reason is None and deps.waiting_approval_task_ids:
            live_wa_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(
                            TaskItem.run_id == run_id,
                            TaskItem.id.in_(list(deps.waiting_approval_task_ids)),
                            TaskItem.status.in_(("pending", "ready")),
                        )
                        .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            if live_wa_rows:
                deps.waiting_approval_task_ids = [r.id for r in live_wa_rows]
                deps.suspend_reason = "waiting_approval"
            else:
                deps.waiting_approval_task_ids = []
                deps.approval_plan_note = ""

        if deps.suspend_reason == "waiting_generation":
            wg_raw_reply = final_output_text or throttler.accumulated_text or ""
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
                raw_interim = (final_output_text or throttler.accumulated_text or "").strip()
                clean_interim, interim_links = _sanitize_reply_with_entity_links(
                    raw_interim, deps.aliases
                )
                if clean_interim:
                    pending_interim_clean = clean_interim
                    pending_interim_links = interim_links
                    pending_interim_steps = list(deps.steps)
                    pending_interim_suggestions = list(deps.suggestions)
                    pending_interim_client_actions = list(deps.client_actions)
                    deps.suggestions = []
                    throttler.accumulated_text = ""
                    throttler.accumulated_thinking = ""
                    throttler.emitted_any_text = False

            # ALWAYS verify lease ownership & persist `waiting_generation` WHILE holding Redis lease
            # BEFORE inserting `interim_msg` or publishing `reception.message.done` to prevent split-brain!
            still_owner, _merged_wg_state = await _persist_run_state(
                run_id,
                deps,
                messages=all_msgs,
                lease_epoch=lease_epoch,
                new_status="waiting_generation",
                throttler=throttler,
                extra_state=run_extra_state,
            )
            if not still_owner:
                turn_audit_status = "cancelled"
                turn_audit_outcome = "lease_superseded"
                turn_audit_output_text = wg_raw_reply
                return {"status": "lease_superseded", "run_id": run_id}
            _set_run_status_clean(run, "waiting_generation")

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
                db.add(interim_msg)
                await db.commit()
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

            stop_hb.set()
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
                hb_task = None
            await _ar.release_run_lease(run_id, lease_owner)

            t_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.id.in_(deps.active_generation_task_ids or ["__none__"]))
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
                wg_stmt = (
                    select(AgentRun)
                    .where(AgentRun.id == run_id)
                    .execution_options(populate_existing=True)
                )
                if is_pg:
                    wg_stmt = wg_stmt.with_for_update()
                wg_run = await sdb.scalar(wg_stmt)
                if (
                    wg_run is not None
                    and wg_run.status == "waiting_generation"
                    and (wg_run.state or {}).get("queued_steers")
                ):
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
                    await pool.enqueue_job(
                        "job_run_reception", run_id, req_uid, "user_steer"
                    )
                except Exception:
                    pass
                turn_audit_status = "success"
                turn_audit_outcome = "waiting_generation_woke_steer"
                turn_audit_output_text = final_output_text or throttler.accumulated_text
                _record_eval_turn(
                    raw_reply_text=wg_raw_reply,
                    final_run_status="running",
                    error_code=turn_audit_error_code,
                )
                return {"status": "running", "run_id": run_id}
            await _try_wake_run_if_ready(run_id)
            turn_audit_status = "success"
            turn_audit_outcome = "waiting_generation"
            turn_audit_output_text = final_output_text or throttler.accumulated_text
            _record_eval_turn(
                raw_reply_text=wg_raw_reply,
                final_run_status="waiting_generation",
                error_code=turn_audit_error_code,
            )
            return {"status": "waiting_generation", "run_id": run_id}

        if deps.suspend_reason == "waiting_approval":
            # ALWAYS persist & commit `waiting_approval` WHILE holding Redis lease to prevent split-brain,
            # THEN release Redis lease, THEN emit SSE / handle queued steers!
            still_owner, _merged_wa_state = await _persist_run_state(
                run_id,
                deps,
                messages=all_msgs,
                lease_epoch=lease_epoch,
                new_status="waiting_approval",
                throttler=throttler,
                extra_state=run_extra_state,
            )
            if not still_owner:
                turn_audit_status = "cancelled"
                turn_audit_outcome = "lease_superseded"
                turn_audit_output_text = final_output_text or throttler.accumulated_text
                return {"status": "lease_superseded", "run_id": run_id}
            _set_run_status_clean(run, "waiting_approval")

            stop_hb.set()
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
                hb_task = None
            await _ar.release_run_lease(run_id, lease_owner)

            # Re-check DB steers AFTER releasing lease so steers arrived before OR during commit->release
            # cancel the unapproved batch cleanly and wake immediately instead of sleeping!
            woke_wa_steer = False
            wa_cancelled_tasks: list[TaskItem] = []
            wa_reset_nodes: list[CanvasNode] = []
            wa_removed_auto_edge_ids: list[str] = []
            wa_cost_payload: dict[str, Any] = {}
            wa_replaced_msg_id = ""
            wa_replaced_msg_text = ""
            wa_first_steer_mid = ""
            async with _fresh_db_scope(db) as sdb:
                wa_stmt = (
                    select(AgentRun)
                    .where(AgentRun.id == run_id)
                    .execution_options(populate_existing=True)
                )
                if is_pg:
                    wa_stmt = wa_stmt.with_for_update()
                wa_run = await sdb.scalar(wa_stmt)
                if (
                    wa_run is not None
                    and wa_run.status == "waiting_approval"
                    and (wa_run.state or {}).get("queued_steers")
                ):
                    wa_pending = list(
                        (
                            await sdb.scalars(
                                select(TaskItem).where(
                                    TaskItem.run_id == run_id,
                                    TaskItem.status.in_(("pending", "ready")),
                                )
                            )
                        ).all()
                    )
                    wa_scoped = select_approval_scoped_tasks(wa_pending)
                    wa_target_nids = list(
                        dict.fromkeys(
                            str(pt.target_node_id) for pt in wa_scoped if pt.target_node_id
                        )
                    )
                    wa_nodes_by_id: dict[str, CanvasNode] = {}
                    if wa_target_nids:
                        wa_node_rows = (
                            await sdb.scalars(
                                select(CanvasNode).where(CanvasNode.id.in_(wa_target_nids))
                            )
                        ).all()
                        wa_nodes_by_id = {n.id: n for n in wa_node_rows}
                    for pt in wa_scoped:
                        pt_pl_wa = dict(pt.result_payload or {})
                        pt_pl_wa["superseded_unapproved"] = True
                        pt_pl_wa["awaiting_approval"] = False
                        pt.result_payload = pt_pl_wa
                        flag_modified(pt, "result_payload")
                        pt.status = "cancelled"
                        wa_cancelled_tasks.append(pt)
                        if pt.target_node_id:
                            nd_r = wa_nodes_by_id.get(str(pt.target_node_id))
                            if nd_r is not None and nd_r.status in ("needs_review", "queued"):
                                out_r = dict(nd_r.output or {})
                                nd_r.status = (
                                    "done"
                                    if bool(
                                        out_r.get("url")
                                        or str(out_r.get("text") or "").strip()
                                    )
                                    else "idle"
                                )
                                wa_reset_nodes.append(nd_r)
                    await sdb.flush()
                    from app.orchestration.approvals import _rollback_rejected_auto_edges

                    wa_st = dict(wa_run.state or {})
                    _refresh_changeset_node_timestamps(wa_st, wa_reset_nodes)
                    wa_steers_list = list(wa_st.get("queued_steers") or [])
                    first_steer: dict[str, Any] = (
                        dict(wa_steers_list.pop(0))
                        if (wa_steers_list and isinstance(wa_steers_list[0], dict))
                        else {}
                    )
                    wa_st["queued_steers"] = wa_steers_list
                    wa_first_steer_mid = str(first_steer.get("message_id") or "").strip()
                    first_steer_text = str(
                        first_steer.get("content") or first_steer.get("message") or ""
                    ).strip()
                    if first_steer_text:
                        wa_run.goal = first_steer_text

                    first_steer_msg: Message | None = None
                    if wa_first_steer_mid:
                        first_steer_msg = await sdb.get(Message, wa_first_steer_mid)
                    first_steer_meta: dict[str, Any] = (
                        dict(first_steer_msg.metadata_json or {})
                        if first_steer_msg is not None
                        else {}
                    )
                    wa_rcfg = dict(wa_st.get("run_config") or {})
                    if wa_first_steer_mid:
                        wa_rcfg["trigger_message_id"] = wa_first_steer_mid
                    fs_req_uid = str(first_steer.get("requester_user_id") or "").strip()
                    if fs_req_uid:
                        wa_rcfg["requester_user_id"] = fs_req_uid
                        req_uid = fs_req_uid
                    elif str(first_steer.get("user_id") or "").strip():
                        wa_rcfg["requester_user_id"] = str(first_steer["user_id"]).strip()
                    fs_model = (
                        first_steer.get("model")
                        if "model" in first_steer
                        else first_steer_meta.get("model")
                    )
                    if fs_model:
                        wa_rcfg["model"] = str(fs_model).strip()
                    fs_effort = (
                        first_steer.get("thinking_effort")
                        if "thinking_effort" in first_steer
                        else first_steer_meta.get("thinking_effort")
                    )
                    if fs_effort:
                        wa_rcfg["thinking_effort"] = str(fs_effort).strip()
                    fs_ws = (
                        first_steer.get("web_search")
                        if "web_search" in first_steer
                        else first_steer_meta.get("web_search")
                    )
                    if fs_ws is not None:
                        wa_rcfg["web_search"] = bool(fs_ws)
                    if "mcp_connector_ids" in first_steer or "mcp_connector_ids" in first_steer_meta:
                        raw_fs_mcp = (
                            first_steer.get("mcp_connector_ids")
                            if "mcp_connector_ids" in first_steer
                            else first_steer_meta.get("mcp_connector_ids")
                        )
                        if raw_fs_mcp is not None:
                            wa_rcfg["mcp_connector_ids"] = (
                                [str(x).strip() for x in raw_fs_mcp if str(x or "").strip()]
                                if isinstance(raw_fs_mcp, list)
                                else []
                            )
                            wa_st.pop("mcp_connector_ids", None)
                    fs_gmode = (
                        first_steer.get("generation_mode")
                        if "generation_mode" in first_steer
                        else first_steer_meta.get("generation_mode")
                    )
                    if fs_gmode:
                        wa_rcfg["generation_mode"] = normalize_generation_mode(str(fs_gmode))
                    fs_mtier = (
                        first_steer.get("media_tier")
                        if "media_tier" in first_steer
                        else first_steer_meta.get("media_tier")
                    )
                    if fs_mtier:
                        wa_rcfg["media_tier"] = str(fs_mtier).strip()
                    for _list_key in (
                        "selected_node_ids",
                        "focused_node_ids",
                        "character_ids",
                        "comment_ids",
                        "attachments",
                        "annotations",
                    ):
                        if _list_key in first_steer and isinstance(first_steer.get(_list_key), list):
                            wa_rcfg[_list_key] = list(first_steer[_list_key])
                    if "focused_node_ids" in first_steer:
                        wa_st.pop("focused_node_ids", None)
                    if (
                        isinstance(first_steer.get("style_card_ids"), list)
                        and first_steer["style_card_ids"]
                    ):
                        wa_rcfg["style_card_ids"] = list(first_steer["style_card_ids"])
                        wa_st.pop("explicit_style_card_ids", None)
                    if "point_anchor" in first_steer:
                        wa_rcfg["point_anchor"] = first_steer.get("point_anchor")
                    if first_steer.get("viewport_rect") is not None:
                        wa_rcfg["viewport_rect"] = first_steer["viewport_rect"]
                    fs_cid = (
                        first_steer.get("client_id")
                        if "client_id" in first_steer
                        else first_steer_meta.get("client_id")
                    )
                    if fs_cid:
                        wa_rcfg["client_id"] = str(fs_cid).strip()
                    wa_st["run_config"] = wa_rcfg

                    wa_st["waiting_approval_task_ids"] = []
                    wa_st["approval_plan_note"] = ""
                    wa_st["unapproved_spent_cny"] = 0.0
                    wa_st["approval_user_locked_models"] = {}
                    wa_st["turn_audio_voice_dispatches"] = 0
                    wa_st["partial_text"] = ""
                    wa_st["partial_thinking"] = ""
                    wa_st["throttler_emitted"] = False
                    wa_st["throttler_thinking_sec"] = 0.0
                    wa_st.pop("resume_prompt", None)
                    wa_st["pending_wake_reason"] = "approval_replaced"
                    wa_st["heartbeat_at"] = datetime.now(UTC).isoformat()

                    def _norm_wa_utc(val: datetime | str | None) -> datetime | None:
                        if val is None:
                            return None
                        if isinstance(val, str):
                            try:
                                val = datetime.fromisoformat(val)
                            except ValueError:
                                return None
                        if not isinstance(val, datetime):
                            return None
                        return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)

                    if run.thread_id and await _thread_still_exists(sdb, run.thread_id):
                        wa_replaced_msg_id = (
                            f"msg_rep_{wa_first_steer_mid}"[:64]
                            if wa_first_steer_mid
                            else generate_id("msg")
                        )
                        steer_msg_ts = (
                            (
                                _norm_wa_utc(first_steer_msg.created_at)
                                if first_steer_msg is not None
                                else None
                            )
                            or datetime.now(UTC)
                        )
                        prev_max_conds = [
                            Message.thread_id == run.thread_id,
                            Message.id != wa_replaced_msg_id,
                        ]
                        if wa_first_steer_mid:
                            prev_max_conds.append(Message.id != wa_first_steer_mid)
                        prev_max_ts = _norm_wa_utc(
                            await sdb.scalar(
                                select(func.max(Message.created_at)).where(*prev_max_conds)
                            )
                        )
                        if prev_max_ts is not None and steer_msg_ts <= prev_max_ts + timedelta(
                            milliseconds=2
                        ):
                            steer_msg_ts = prev_max_ts + timedelta(milliseconds=4)
                            if first_steer_msg is not None:
                                first_steer_msg.created_at = steer_msg_ts
                        rep_created_at = steer_msg_ts - timedelta(milliseconds=2)
                        wa_replaced_msg_text = (
                            f"已取消上一版 {len(wa_cancelled_tasks)} 项待确认生成，按新指令重新调整"
                            if wa_cancelled_tasks
                            else "已取消上一版待确认生成，按新指令重新调整"
                        )
                        existing_rep = await sdb.get(Message, wa_replaced_msg_id)
                        if existing_rep is None:
                            sdb.add(
                                Message(
                                    id=wa_replaced_msg_id,
                                    thread_id=run.thread_id,
                                    sender_role="system_stopped",
                                    content=wa_replaced_msg_text,
                                    metadata_json={"run_id": run_id, "approval_replaced": True},
                                    created_at=rep_created_at,
                                )
                            )
                    c_tids = {pt.id for pt in wa_cancelled_tasks}
                    c_nids = {
                        str(pt.target_node_id)
                        for pt in wa_cancelled_tasks
                        if pt.target_node_id
                    }
                    if c_tids and wa_st.get("active_generation_task_ids"):
                        wa_st["active_generation_task_ids"] = [
                            tid
                            for tid in list(wa_st.get("active_generation_task_ids") or [])
                            if tid not in c_tids
                        ]
                    if c_tids and wa_st.get("changeset"):
                        wa_st["changeset"] = [
                            cs
                            for cs in list(wa_st.get("changeset") or [])
                            if not (
                                cs.get("kind") == "generate"
                                and (
                                    cs.get("task_id") in c_tids
                                    if cs.get("task_id")
                                    else cs.get("node_id") in c_nids
                                )
                            )
                        ]
                    if c_tids or c_nids:
                        wa_removed_auto_edge_ids = await _rollback_rejected_auto_edges(
                            sdb,
                            canvas_id=run.canvas_id,
                            state=wa_st,
                            cancelled_tasks=wa_cancelled_tasks,
                            cancelled_task_ids=c_tids,
                            cancelled_node_ids=c_nids,
                        )
                    gen_wa, res_wa = await _recompute_task_costs_ssot(sdb, run_id)
                    cost_wa = RunCostTracker.from_dict(wa_st.get("cost"))
                    cost_wa.generation_cny = gen_wa
                    cost_wa.reserved_cny = res_wa
                    wa_cost_payload = cost_wa.to_dict()
                    wa_st["cost"] = wa_cost_payload
                    wa_run.status = "running"
                    wa_run.state = wa_st
                    flag_modified(wa_run, "state")
                    await sdb.commit()
                    woke_wa_steer = True
            if woke_wa_steer:
                _set_run_status_clean(run, "running")
                if wa_removed_auto_edge_ids:
                    await _safe_publish(
                        run.canvas_id,
                        CanvasEvent(
                            type="canvas.remove",
                            canvas_id=run.canvas_id,
                            run_id=run_id,
                            thread_id=run.thread_id,
                            data={
                                "actor": "agent",
                                "run_id": run_id,
                                "node_ids": [],
                                "edge_ids": wa_removed_auto_edge_ids,
                            },
                        ),
                    )
                for pt in wa_cancelled_tasks:
                    try:
                        await set_task_cancelled(pt.id)
                    except Exception:
                        pass
                    await _safe_publish(
                        run.canvas_id,
                        CanvasEvent(
                            type="task.item.updated",
                            canvas_id=run.canvas_id,
                            run_id=run_id,
                            node_id=pt.target_node_id,
                            data={
                                "task_id": pt.id,
                                "status": "cancelled",
                                "progress": 0,
                                "superseded_unapproved": True,
                            },
                        ),
                    )
                for nd_r in wa_reset_nodes:
                    await _safe_publish(
                        run.canvas_id,
                        CanvasEvent(
                            type="node.status",
                            canvas_id=run.canvas_id,
                            run_id=run_id,
                            node_id=nd_r.id,
                            data={"status": nd_r.status, "progress": 0},
                        ),
                    )
                await _safe_publish(
                    run.canvas_id,
                    CanvasEvent(
                        type="run.cost",
                        canvas_id=run.canvas_id,
                        run_id=run_id,
                        thread_id=run.thread_id,
                        data={"run_id": run_id, **wa_cost_payload},
                    ),
                )
                if wa_first_steer_mid:
                    await _safe_publish(
                        run.canvas_id,
                        CanvasEvent(
                            type="run.steer.removed",
                            canvas_id=run.canvas_id,
                            run_id=run_id,
                            thread_id=run.thread_id,
                            data={
                                "run_id": run_id,
                                "thread_id": run.thread_id,
                                "message_id": wa_first_steer_mid,
                            },
                        ),
                    )
                await _safe_publish(
                    run.canvas_id,
                    CanvasEvent(
                        type="run.started",
                        canvas_id=run.canvas_id,
                        run_id=run_id,
                        thread_id=run.thread_id,
                        data={
                            "run_id": run_id,
                            "thread_id": run.thread_id,
                            "requester_user_id": req_uid,
                            "approval_replaced": True,
                            **(
                                {
                                    "replaced_message_id": wa_replaced_msg_id,
                                    "replaced_message_text": wa_replaced_msg_text,
                                }
                                if wa_replaced_msg_id
                                else {}
                            ),
                            **(
                                {"before_user_message_id": wa_first_steer_mid}
                                if wa_first_steer_mid
                                else {}
                            ),
                        },
                    ),
                )
                try:
                    pool = await get_arq_pool()
                    await pool.enqueue_job(
                        "job_run_reception", run_id, req_uid, "approval_replaced"
                    )
                except Exception:
                    pass
                turn_audit_status = "success"
                turn_audit_outcome = "waiting_approval_woke_steer"
                turn_audit_output_text = final_output_text or throttler.accumulated_text
                _record_eval_turn(
                    raw_reply_text=turn_audit_output_text,
                    final_run_status="running",
                )
                return {"status": "running", "run_id": run_id}

            a_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.id.in_(deps.waiting_approval_task_ids or ["__none__"]))
                        .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            approval_rows = [
                t
                for t in a_rows
                if t.status in ("pending", "ready")
                and bool((t.result_payload or {}).get("awaiting_approval"))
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
                            "approval_plan_note": str(
                                getattr(deps, "approval_plan_note", "") or ""
                            ),
                            "high_cost_warning": any(
                                requires_high_cost_approval(
                                    (t.result_payload or {}).get("estimated_cny")
                                )
                                for t in approval_rows
                            ),
                            "estimated_cny": round(
                                sum(
                                    float((t.result_payload or {}).get("estimated_cny") or 0.0)
                                    for t in approval_rows
                                ),
                                4,
                            ),
                            "tasks": [
                                {
                                    "id": t.id,
                                    "run_id": t.run_id,
                                    "thread_id": (t.result_payload or {}).get("thread_id")
                                    or run.thread_id,
                                    "title": t.title,
                                    "target_node_id": t.target_node_id,
                                    "status": t.status,
                                    "estimated_cny": float(
                                        (t.result_payload or {}).get("estimated_cny") or 0.0
                                    ),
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
                                    "awaiting_approval": bool(
                                        (t.result_payload or {}).get("awaiting_approval")
                                    ),
                                }
                                for t in approval_rows
                            ],
                        },
                    ),
                )
            turn_audit_status = "success"
            turn_audit_outcome = "waiting_approval"
            turn_audit_output_text = final_output_text or throttler.accumulated_text
            _record_eval_turn(
                raw_reply_text=turn_audit_output_text,
                final_run_status="waiting_approval",
            )
            return {"status": "waiting_approval", "run_id": run_id}

        thinking_sec = (
            None if resolved_effort in ("none", "off") else throttler.real_thinking_seconds
        )
        reasoning_text = extract_deepseek_response_telemetry(all_msgs)

        effective_reply = final_output_text
        if wall_clock_timed_out:
            timeout_notice = (
                "本次任务运行已达单次 10 分钟安全时长上限，已完成的操作已保留在画布上。"
            )
            if throttler.accumulated_text:
                effective_reply = (
                    throttler.accumulated_text
                    if timeout_notice in throttler.accumulated_text
                    else f"{throttler.accumulated_text.rstrip()}\n\n（{timeout_notice}）"
                )
            else:
                effective_reply = timeout_notice
        elif (
            throttler.accumulated_text
            and final_output_text
            and len(throttler.accumulated_text) > len(final_output_text) + 10
        ):
            effective_reply = throttler.accumulated_text

        final_reply_str = effective_reply or throttler.accumulated_text or "已完成。"
        ctx_usage, should_bg, compacted_count = await _finalize_thread_context_meter(
            db,
            canvas_id=run.canvas_id,
            thread_id=run.thread_id,
            agent_model=agent_model,
            models=models,
            latest_input_tokens=latest_input_tokens,
            latest_cache_hit_rate=latest_cache_hit_rate,
            reply_text=final_reply_str,
            fallback_compacted_count=compacted_count,
        )

        _record_eval_turn(
            raw_reply_text=final_reply_str,
            final_run_status="completed",
            error_code="wall_clock_timeout" if wall_clock_timed_out else turn_audit_error_code,
        )
        await _conclude_run(
            db=db,
            run=run,
            deps=deps,
            reply_text=final_reply_str,
            status="completed",
            reasoning_text=reasoning_text,
            thinking_seconds=thinking_sec,
            error_code="wall_clock_timeout" if wall_clock_timed_out else None,
            context_tokens=int((ctx_usage or {}).get("tokens") or latest_input_tokens),
            cache_hit_rate=latest_cache_hit_rate,
            compacted_count=compacted_count,
            context_usage=ctx_usage,
            should_bg_compact=should_bg or bool(usage_meta.get("should_bg_compact")),
            bg_compact_model_spec=agent_model,
            user_cache_key=cache_user_tag,
            lease_epoch=lease_epoch,
            extra_state=run_extra_state,
        )
        turn_audit_status = "success"
        turn_audit_outcome = "wall_clock_timeout" if wall_clock_timed_out else "completed"
        if wall_clock_timed_out:
            turn_audit_error_code = "wall_clock_timeout"
        turn_audit_output_text = final_reply_str
        return {"status": "completed", "run_id": run_id}

    except asyncio.CancelledError as c_exc:
        turn_audit_status = "cancelled"
        turn_audit_outcome = "cancelled"
        turn_audit_error = c_exc
        raise
    except BaseException as u_exc:
        turn_audit_status = "failed"
        turn_audit_outcome = "failed"
        turn_audit_error = u_exc
        raise
    finally:
        try:
            try:
                if turn_audit is not None:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        audit_usage_dict: dict[str, Any] = {
                            "input_tokens": audit_total_in,
                            "cache_read_tokens": audit_total_cache,
                            "output_tokens": audit_total_out,
                        }
                        if audit_total_reasoning > 0:
                            audit_usage_dict["reasoning_tokens"] = audit_total_reasoning
                        if audit_total_audio_in > 0:
                            audit_usage_dict["input_audio_tokens"] = audit_total_audio_in
                            audit_usage_dict["audio_input_tokens"] = audit_total_audio_in
                        if audit_total_audio_cache > 0:
                            audit_usage_dict["cache_audio_read_tokens"] = audit_total_audio_cache
                            audit_usage_dict["audio_cache_read_tokens"] = audit_total_audio_cache
                        if audit_total_video_in > 0:
                            audit_usage_dict["video_tokens"] = audit_total_video_in
                        if audit_total_video_cache > 0:
                            audit_usage_dict["cached_video_tokens"] = audit_total_video_cache
                        if audit_total_video_in > 0 or audit_total_video_cache > 0:
                            audit_det: dict[str, int] = {}
                            if audit_total_video_in > 0:
                                audit_det["video_tokens"] = audit_total_video_in
                            if audit_total_video_cache > 0:
                                audit_det["cached_video_tokens"] = audit_total_video_cache
                            audit_usage_dict["details"] = audit_det
                        primary_req_id = (
                            audit_vendor_req_ids[-1] if audit_vendor_req_ids else None
                        )
                        out_sum = (turn_audit_output_text or "").strip() or None
                        await turn_audit.finish(
                            status=turn_audit_status,
                            usage=audit_usage_dict,
                            output_summary=out_sum,
                            output_payload={
                                "outcome": turn_audit_outcome,
                                "step_count": audit_step_count,
                                "tool_names": list(dict.fromkeys(audit_called_tools)),
                                "tool_call_count": len(audit_called_tools),
                                "vendor_request_ids": list(audit_vendor_req_ids),
                                "attempts": audit_attempts,
                            },
                            vendor_request_id=primary_req_id,
                            error=turn_audit_error,
                            error_code=turn_audit_error_code,
                        )
            finally:
                try:
                    audit_stack.close()
                except BaseException:
                    pass
                stop_hb.set()
                if hb_task is not None:
                    hb_task.cancel()
                    try:
                        await asyncio.wait_for(hb_task, timeout=2.0)
                    except BaseException:
                        pass
        finally:
            try:
                await asyncio.shield(
                    asyncio.wait_for(_ar.release_run_lease(run_id, lease_owner), timeout=5.0)
                )
            except BaseException:
                pass
