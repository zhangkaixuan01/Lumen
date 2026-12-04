"""5-Zone Prefix-Cache-Optimal Context Engine (120K pre-compact / 160K hard-compact / 32K recent).

Layout (strictly static -> append-only -> dynamic tail):
  Zone 1: Static system prompt + tool schemas + Skill 1-line index (set on Agent)
  Zone 2: Frozen Compaction Summary block (stable between 120K/160K compactions)
  Zone 3: Clean append-only conversation history as real `ModelRequest` / `ModelResponse` turns
          (completed Runs fold tool traces into a 1-line "已执行：..." suffix; historical images
          downgrade to text captions; dynamic memories are NOT placed here so KV cache never busts!)
  Zone 4: Turn entry `user` snapshot (locked for the whole Run):
          10-min bucketed time · global instructions · numbered memories · run budget · L0/L1 canvas blackboard
          with coordinates & viewport · canvas change diff · sibling thread summaries · user message/attachments
  Zone 5: Intra-run tool calls & observations appended strictly in order (pruned via 2-tier head/tail + image quantum).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from pydantic_ai import Agent, BinaryContent, ImageUrl, UsageLimits
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.perception import DEFAULT_GENERIC_TITLES
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT
from app.core.config import Settings, get_settings
from app.core.events import CanvasEvent
from app.core.pricing import estimate_tokens_from_text
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun
from app.models.thread import Message
from app.providers import ModelRegistry

logger = logging.getLogger(__name__)

PRECOMPACT_TOKENS = 120_000
HARD_COMPACT_TOKENS = 160_000
KEEP_RECENT_TOKENS = 32_000
MAX_INTRA_RUN_OBS_TOKENS = 40_000
MAX_SINGLE_TOOL_RETURN_TOKENS = 12_500
MAX_SINGLE_TOOL_RETURN_CHARS = 36_000
MAX_INLINE_RUN_IMAGES = 8
MAX_INLINE_RUN_IMAGE_BYTES = 12 * 1024 * 1024
IMAGE_OFFLOAD_QUANTUM = 4
L1_MAX_FOCUS_NODES = 28
MAX_USER_MEMORY_TOKENS = 2_000
MAX_PROJECT_CANVAS_MEMORY_TOKENS = 3_000

_SINGLE_OBS_OMIT_MARKER = "\n\n[... 中间内容已省略，可通过 inspect(offset=...) 或精确检索查看 ...]\n\n"
_OLD_OBS_PRUNE_MARKER = "\n\n[... tool result middle pruned ...]\n\n"
_OFFLOADED_IMAGE_PLACEHOLDER = "[较早审阅过的参考画面已归档省流，如需复看原图可调用 inspect(detail='image')]"

COMPACTION_INSTRUCTION = (
    "请作为会话上下文归档整理器，基于上方对话历史（以及如有的早期会话压缩归档摘要），"
    "将已发生的对话合并提炼为一份结构化中文归档摘要。\n"
    "硬性规则：\n"
    "1. 严禁调用任何工具，零工具调用，仅输出纯文本摘要。\n"
    "2. 仅输出 `<compacted-summary>...</compacted-summary>` 标签包裹的正文，不加任何前后缀或寒暄。\n"
    "3. 严格按以下 6 个固定二级标题组织简洁中文要点列表（某节无内容写 `- 暂无`）：\n"
    "## 核心创作目标与意图\n"
    "## 已确认风格与规格约束\n"
    "## 画布关键节点与资产进展\n"
    "## 已解决与避坑记录\n"
    "## 当前推进进度\n"
    "## 下一步待办\n"
    "4. 合并先前 `<compacted-summary>` 或早期归档摘要时，保留仍然成立的事实与约束，"
    "剔除已被推翻或过时的中间状态，总长不超过 1800 字。"
)

_SUMMARY_TAG_RE = re.compile(r"<compacted-summary>([\s\S]*?)</compacted-summary>", re.IGNORECASE)
_ZONE1_TOKEN_CACHE: tuple[int, int] | None = None

_BG_PRECOMPACT_TASKS: set[asyncio.Task[None]] = set()
_BG_IN_FLIGHT_THREADS: set[str] = set()


def get_zone1_token_estimates() -> tuple[int, int]:
    """Return cached `(system_tokens, tools_tokens)` for Zone 1 (`CANVAS_AGENT_SYSTEM_PROMPT` + 12 tools)."""
    global _ZONE1_TOKEN_CACHE
    if _ZONE1_TOKEN_CACHE is not None:
        return _ZONE1_TOKEN_CACHE

    sys_tokens = estimate_tokens_from_text(CANVAS_AGENT_SYSTEM_PROMPT)
    try:
        from app.agents.deps import AgentDeps
        from app.agents.tools import register_canvas_agent_tools

        probe_agent: Agent[AgentDeps, str] = Agent(
            model="test",
            deps_type=AgentDeps,
            output_type=str,
            system_prompt=CANVAS_AGENT_SYSTEM_PROMPT,
        )
        register_canvas_agent_tools(probe_agent)
        tool_blobs: list[str] = []
        for t_name, tool_obj in probe_agent._function_toolset.tools.items():
            tdef = getattr(tool_obj, "tool_def", None)
            if tdef is not None:
                tool_blobs.append(
                    json.dumps(
                        {
                            "name": getattr(tdef, "name", t_name),
                            "description": getattr(tdef, "description", ""),
                            "parameters": getattr(tdef, "parameters_json_schema", {}),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                fn = getattr(tool_obj, "function", None)
                tool_blobs.append(f"{t_name}:{getattr(fn, '__doc__', '') or ''}")
        tools_tokens = estimate_tokens_from_text("\n".join(tool_blobs))
    except Exception:
        tools_tokens = 2_400

    _ZONE1_TOKEN_CACHE = (sys_tokens, tools_tokens)
    return _ZONE1_TOKEN_CACHE


def resolve_compact_spec(
    model_spec: str | None = None,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Resolve dynamic route-aware context window & compaction thresholds (`120K / 160K / 32K` on DeepSeek 1M)."""
    cfg = settings or get_settings()
    cfg_hard = int(cfg.agent_hard_compact_tokens)
    cfg_pre = int(cfg.agent_precompact_tokens)
    cfg_keep = int(cfg.agent_keep_recent_tokens)

    raw = (model_spec or cfg.default_agent_model or "deepseek:deepseek-flash").strip().lower()
    if "32k" in raw:
        context_window = 32_768
    elif "64k" in raw:
        context_window = 65_536
    elif "256k" in raw:
        context_window = 262_144
    elif "128k" in raw:
        context_window = 131_072
    elif (
        "1m" in raw
        or "deepseek-flash" in raw
        or "deepseek-v4" in raw
        or raw.startswith("deepseek:")
    ):
        context_window = 1_048_576
    elif raw.startswith("volcengine:"):
        context_window = 131_072
    elif raw.startswith("openai:"):
        context_window = 128_000
    else:
        context_window = 131_072

    if context_window >= 1_048_576:
        reserved_output = 65_536
        headroom = 32_768
    else:
        reserved_output = min(16_384, context_window // 4)
        headroom = min(16_384, context_window // 8)

    window_cap = math.floor(min(context_window * 0.80, (context_window - reserved_output) - headroom))
    hard_tokens = max(8_000, min(cfg_hard, window_cap))
    keep_recent_tokens = min(cfg_keep, max(4_000, int((context_window - reserved_output) * 0.18)))
    if hard_tokens < cfg_hard:
        precompact_tokens = int(hard_tokens * 0.75)
    else:
        precompact_tokens = min(cfg_pre, int(hard_tokens * 0.90))

    return {
        "context_window": context_window,
        "reserved_output": reserved_output,
        "headroom": headroom,
        "hard_tokens": hard_tokens,
        "precompact_tokens": precompact_tokens,
        "keep_recent_tokens": keep_recent_tokens,
    }


def project_thread_context_tokens(
    est_zone23: int,
    entry: dict[str, Any],
    *,
    has_messages: bool = False,
) -> tuple[int, int, int]:
    """Compute provider-anchored projected input tokens `(projected_tokens, system_tokens, tools_tokens)`."""
    sys_tokens, tools_tokens = get_zone1_token_estimates()
    heuristic_base = sys_tokens + tools_tokens + max(0, est_zone23)
    anchor_in = int(entry.get("anchor_input_tokens") or 0)
    if anchor_in > 0:
        anchor_z23 = int(entry.get("anchor_zone23_tokens") or est_zone23)
        projected = max(heuristic_base, anchor_in + (est_zone23 - anchor_z23))
        return projected, sys_tokens, tools_tokens
    if est_zone23 > 0 or has_messages:
        return heuristic_base, sys_tokens, tools_tokens
    fallback_last = int(entry.get("last_input_tokens") or 0)
    return fallback_last, sys_tokens, tools_tokens


def _to_utc_ts(dt: datetime | None) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).timestamp()
    return dt.astimezone(UTC).timestamp()


async def _atomic_update_thread_summary(
    db: AsyncSession,
    canvas: Canvas | str,
    thread_id: str,
    updater: Any,
) -> dict[str, Any]:
    """Re-read fresh `Canvas.settings` (with `FOR UPDATE` on Postgres) so concurrent memories/comments never clobber."""
    from sqlalchemy import inspect as sa_inspect

    cid = canvas if isinstance(canvas, str) else str((sa_inspect(canvas).identity or (None,))[0] or canvas.id)
    stmt = select(Canvas).where(Canvas.id == cid).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    fresh_canvas = await db.scalar(stmt)
    if fresh_canvas is None:
        return updater({})
    c_settings = dict(fresh_canvas.settings or {})
    smap = dict(c_settings.get("thread_summaries") or {})
    cur_entry = dict(smap.get(thread_id) or {})
    next_entry = updater(cur_entry)
    smap[thread_id] = next_entry
    c_settings["thread_summaries"] = smap
    fresh_canvas.settings = c_settings
    flag_modified(fresh_canvas, "settings")
    await db.commit()
    return next_entry


def _format_folded_assistant_message(msg: Message) -> str:
    """Render an assistant reply for Zone 3 history with a 1-line folded execution summary."""
    base = (msg.content or "").strip()
    meta = dict(msg.metadata_json or {})
    folded_line = str(meta.get("folded_action_log") or "").strip()
    if not folded_line:
        summary = meta.get("changeset_summary")
        if isinstance(summary, dict) and int(summary.get("total") or 0) > 0:
            parts: list[str] = []
            for key, label in (
                ("created", "新建"),
                ("updated", "修改"),
                ("deleted", "删除"),
                ("connected", "连线"),
                ("grouped", "分组"),
                ("layout", "排版"),
                ("generated", "生成"),
            ):
                if int(summary.get(key) or 0) > 0:
                    parts.append(f"{label} {summary[key]}")
            if parts:
                folded_line = "已执行：" + " · ".join(parts)
    if folded_line and folded_line not in base:
        return f"{base}\n[{folded_line}]" if base else f"[{folded_line}]"
    return base


def _format_user_history_message(msg: Message) -> str:
    """Render a past user turn cleanly; images/attachments downgraded to text references."""
    body = (msg.content or "").strip()
    meta = dict(msg.metadata_json or {})
    notes: list[str] = []
    sel = list(meta.get("selected_node_ids") or [])
    if sel:
        notes.append(f"当时选中节点数: {len(sel)}")
    atts = list(msg.attachments or [])
    if atts:
        att_names = [str(a.get("name") or a.get("title") or "图片附件") for a in atts[:4]]
        notes.append("附带图片/文件(已降级为引用): " + "、".join(att_names))
    if notes:
        return f"{body}\n（{'；'.join(notes)}）"
    return body


def _deterministic_compact(prev_summary: str, msgs: list[Message]) -> str:
    bullets: list[str] = []
    if prev_summary.strip():
        bullets.append(prev_summary.strip())
    for m in msgs:
        tag = "用户" if m.sender_role == "user" else "助手"
        snippet = re.sub(r"\s+", " ", (m.content or "").strip())[:160]
        if snippet:
            bullets.append(f"- [{tag}] {snippet}")
    joined = "\n".join(bullets)
    return joined[-6000:] if len(joined) > 6000 else joined


def _build_zone23_model_messages(
    summary_text: str, active_msgs: Sequence[Message]
) -> list[ModelMessage]:
    """Build deterministic Zone 2 (archive summary) + Zone 3 (real user/assistant turns) prefix."""
    history: list[ModelMessage] = []
    if summary_text.strip():
        history.append(
            ModelRequest(
                parts=[
                    UserPromptPart(
                        content=(
                            "【早期会话压缩归档摘要（如需查早期原话可用 search_workspace('history')）】\n"
                            + summary_text.strip()
                        )
                    )
                ]
            )
        )
        history.append(ModelResponse(parts=[TextPart(content="已载入早期会话归档摘要。")]))

    for m in active_msgs:
        if m.sender_role == "user":
            txt = _format_user_history_message(m)
            if history and isinstance(history[-1], ModelRequest):
                prev_part = history[-1].parts[-1]
                if isinstance(prev_part, UserPromptPart) and isinstance(prev_part.content, str):
                    history[-1] = ModelRequest(
                        parts=[UserPromptPart(content=f"{prev_part.content}\n\n{txt}")]
                    )
                    continue
            history.append(ModelRequest(parts=[UserPromptPart(content=txt)]))
        else:
            txt = _format_folded_assistant_message(m)
            if not history:
                history.append(ModelRequest(parts=[UserPromptPart(content="（历史会话开场）")]))
            if history and isinstance(history[-1], ModelResponse):
                prev_part = history[-1].parts[-1]
                if isinstance(prev_part, TextPart):
                    history[-1] = ModelResponse(
                        parts=[TextPart(content=f"{prev_part.content}\n\n{txt}")]
                    )
                    continue
            history.append(ModelResponse(parts=[TextPart(content=txt)]))

    if history and isinstance(history[-1], ModelRequest):
        history.append(ModelResponse(parts=[TextPart(content="收到。")]))
    return history


def _extract_compacted_summary_text(raw_output: str) -> str | None:
    """Extract `<compacted-summary>...</compacted-summary>` inner text; fail-closed on unclosed tags or empty body."""
    raw = (raw_output or "").strip()
    if not raw:
        return None
    if "<compacted-summary>" in raw.lower():
        m = _SUMMARY_TAG_RE.search(raw)
        if m is None:
            # Opening tag without closing tag indicates truncated generation -> fail closed!
            return None
        inner = m.group(1).strip()
        return inner if inner else None
    return raw


async def _llm_compact_messages(
    prev_summary: str,
    msgs: list[Message],
    models: ModelRegistry | None,
    *,
    model_spec: str | None = None,
    user_cache_key: str | None = None,
    override_model: Any = None,
) -> str:
    """Cache-reusing compaction: replays exact Zone 1 (`CANVAS_AGENT_SYSTEM_PROMPT` + 12 tools) + Zone 2 + Zone 3
    history and appends `COMPACTION_INSTRUCTION` as the final user turn (~99% DeepSeek KV prefix cache hit!).
    """
    if override_model is None and (models is None or not bool(models.settings.deepseek_api_key)):
        return _deterministic_compact(prev_summary, msgs)
    try:
        from app.agents.canvas_agent import build_unified_canvas_agent
        from app.agents.deps import AgentDeps

        eff_models = models or ModelRegistry(get_settings())
        target_spec = model_spec or "deepseek:deepseek-flash"
        summarizer = build_unified_canvas_agent(
            eff_models,
            model_spec=target_spec,
            thinking_effort="none",
            user_cache_key=user_cache_key,
            override_model=override_model,
        )
        comp_history = _build_zone23_model_messages(prev_summary, msgs)
        comp_settings: dict[str, Any] = {
            "openai_reasoning_effort": "none",
            "tool_choice": "none",
            "max_tokens": 8192,
        }
        if user_cache_key:
            comp_settings["openai_user"] = user_cache_key[:128]
        dummy_deps = AgentDeps(
            canvas_id="",
            db=None,  # type: ignore[arg-type]
            models=eff_models,
            storage=None,  # type: ignore[arg-type]
            allow_sandbox=True,
        )
        res = await summarizer.run(
            COMPACTION_INSTRUCTION,
            deps=dummy_deps,
            message_history=comp_history or None,
            model_settings=comp_settings,  # type: ignore[arg-type]
            usage_limits=UsageLimits(request_limit=1, tool_calls_limit=0),
        )
        for nm in res.new_messages():
            if isinstance(nm, ModelResponse) and nm.finish_reason == "length":
                return _deterministic_compact(prev_summary, msgs)
        extracted = _extract_compacted_summary_text(str(res.output or ""))
        if not extracted:
            return _deterministic_compact(prev_summary, msgs)
        return extracted[:6000]
    except Exception as exc:
        logger.warning("LLM cache-reusing compaction fell back to deterministic summary: %s", exc)
        return _deterministic_compact(prev_summary, msgs)


async def _emit_compaction_marker(
    db: AsyncSession,
    *,
    canvas_id: str,
    thread_id: str,
    before_tokens: int,
    after_tokens: int,
    compacted_count: int,
    summary: str,
) -> Message:
    """Insert a non-LLM `system_compacted` timeline marker and broadcast SSE `thread.compacted`."""
    import app.agents.canvas_agent as _ca

    before_k = max(1, round(before_tokens / 1000))
    after_k = max(1, round(after_tokens / 1000))
    marker_msg = Message(
        thread_id=thread_id,
        sender_role="system_compacted",
        content=f"已自动归档早期对话 · 上下文从 ~{before_k}K 精简至 ~{after_k}K",
        metadata_json={
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "compacted_count": compacted_count,
            "summary": summary,
        },
    )
    db.add(marker_msg)
    await db.commit()
    try:
        await db.refresh(marker_msg)
    except Exception:
        pass

    created_iso = (
        marker_msg.created_at.isoformat()
        if marker_msg.created_at is not None
        else datetime.now(UTC).isoformat()
    )
    try:
        await _ca.publish_canvas_event(
            canvas_id,
            CanvasEvent(
                type="thread.compacted",
                canvas_id=canvas_id,
                thread_id=thread_id,
                data={
                    "id": marker_msg.id,
                    "thread_id": thread_id,
                    "content": marker_msg.content,
                    "before_tokens": before_tokens,
                    "after_tokens": after_tokens,
                    "compacted_count": compacted_count,
                    "summary": summary,
                    "created_at": created_iso,
                },
            ),
        )
    except Exception:
        pass
    return marker_msg


def _reset_anchor_after_compaction(
    cur: dict[str, Any],
    *,
    before_z23: int,
    after_z23: int,
    sys_tokens: int,
    tools_tokens: int,
) -> tuple[int, int]:
    """Subtract compacted span delta from provider anchor & clamp transient Zone 5 spikes so meter drops immediately."""
    base_floor = sys_tokens + tools_tokens + max(0, after_z23)
    prev_anchor_in = int(cur.get("anchor_input_tokens") or 0)
    if prev_anchor_in <= 0:
        return base_floor, after_z23
    prev_anchor_z23 = int(cur.get("anchor_zone23_tokens") or before_z23)
    # Preserve realistic Zone 1 + Zone 4 blackboard overhead while clamping transient single-step Zone 5 spikes
    overhead = min(max(sys_tokens + tools_tokens, prev_anchor_in - prev_anchor_z23), sys_tokens + tools_tokens + 16_000)
    next_anchor_in = max(base_floor, overhead + max(0, after_z23))
    return next_anchor_in, after_z23


def _split_by_keep_recent_tokens(
    msgs: list[Message], keep_tokens: int = KEEP_RECENT_TOKENS
) -> tuple[list[Message], list[Message]]:
    """Keep the newest `keep_tokens` verbatim (never splitting inside the latest turn)."""
    if not msgs:
        return [], []
    acc = 0
    cut_idx = len(msgs)
    for idx in range(len(msgs) - 1, -1, -1):
        m = msgs[idx]
        txt = _format_user_history_message(m) if m.sender_role == "user" else _format_folded_assistant_message(m)
        t = estimate_tokens_from_text(txt)
        if acc + t > keep_tokens and cut_idx < len(msgs):
            break
        acc += t
        cut_idx = idx
    return msgs[:cut_idx], msgs[cut_idx:]


def _slice_after_covered(
    msgs: list[Message], covered_id: str, covered_ts: float = 0.0
) -> list[Message]:
    """Return messages strictly after `covered_id` (falling back to monotonic `covered_ts` if deleted/excluded)."""
    if covered_id:
        for i, m in enumerate(msgs):
            if m.id == covered_id:
                return msgs[i + 1 :]
    if covered_ts > 0.0:
        return [m for m in msgs if _to_utc_ts(m.created_at) > covered_ts]
    return msgs


async def compact_thread_history(
    *,
    db: AsyncSession,
    canvas: Canvas,
    thread_id: str,
    models: ModelRegistry | None = None,
    keep_recent_tokens: int | None = None,
    force: bool = False,
    exclude_message_ids: set[str] | None = None,
    exclude_run_id: str | None = None,
    model_spec: str | None = None,
    user_cache_key: str | None = None,
    override_model: Any = None,
) -> dict[str, Any]:
    """Compress older turns into `canvas.settings['thread_summaries'][thread_id]`, keeping newest 32K verbatim."""
    spec = resolve_compact_spec(model_spec, settings=models.settings if models else None)
    eff_keep = keep_recent_tokens if keep_recent_tokens is not None else spec["keep_recent_tokens"]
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
    excl = exclude_message_ids or set()
    valid_msgs: list[Message] = []
    for m in all_msgs:
        if m.id in excl or m.sender_role not in ("user", "assistant"):
            continue
        if exclude_run_id and dict(m.metadata_json or {}).get("run_id") == exclude_run_id:
            continue
        if not (m.content or "").strip():
            continue
        valid_msgs.append(m)

    c_settings = dict(canvas.settings or {})
    entry = dict((c_settings.get("thread_summaries") or {}).get(thread_id) or {})
    prev_summary = str(entry.get("summary") or "")
    covered_until_id = str(entry.get("covered_until_id") or "")
    covered_until_ts = float(entry.get("covered_until_ts") or 0.0)

    active_msgs = _slice_after_covered(valid_msgs, covered_until_id, covered_until_ts)
    before_z23 = estimate_tokens_from_text(prev_summary) + sum(
        estimate_tokens_from_text(
            _format_user_history_message(m) if m.sender_role == "user" else _format_folded_assistant_message(m)
        )
        for m in active_msgs
    )
    has_anchor = int(entry.get("anchor_input_tokens") or 0) > 0
    prev_proj, _, _ = project_thread_context_tokens(before_z23, entry, has_messages=bool(valid_msgs))

    if force and len(active_msgs) >= 4:
        target_keep = min(eff_keep, max(2000, before_z23 // 3))
        to_compact, kept = _split_by_keep_recent_tokens(active_msgs, target_keep)
    else:
        to_compact, kept = _split_by_keep_recent_tokens(active_msgs, eff_keep)

    if not to_compact:
        # Reset inflated anchor / `last_input_tokens` so we never spin on no-op compactions
        settled_proj = sys_tokens + tools_tokens + before_z23 if valid_msgs else 0
        if int(entry.get("last_input_tokens") or 0) > settled_proj or has_anchor:
            entry = await _atomic_update_thread_summary(
                db,
                canvas,
                thread_id,
                lambda cur: {
                    **cur,
                    "last_tokens": before_z23,
                    "last_input_tokens": settled_proj,
                    "anchor_input_tokens": settled_proj if valid_msgs else 0,
                    "anchor_zone23_tokens": before_z23,
                },
            )
        report_nop = settled_proj
        return {
            "thread_id": thread_id,
            "before_tokens": report_nop,
            "after_tokens": report_nop,
            "compacted": False,
            "system_tokens": sys_tokens,
            "tools_tokens": tools_tokens,
            "message_tokens": before_z23,
            "context_window": spec["context_window"],
            "limit_tokens": spec["hard_tokens"],
            "precompact_tokens": spec["precompact_tokens"],
            "compacted_count": int(entry.get("compacted_count") or 0),
            "summary_preview": prev_summary[:1200],
            "summary": prev_summary,
            "message_id": None,
        }

    new_summary = await _llm_compact_messages(
        prev_summary,
        to_compact,
        models,
        model_spec=model_spec,
        user_cache_key=user_cache_key,
        override_model=override_model,
    )
    last_compacted = to_compact[-1]
    new_covered_id = last_compacted.id
    new_covered_ts = _to_utc_ts(last_compacted.created_at)
    after_z23 = estimate_tokens_from_text(new_summary) + sum(
        estimate_tokens_from_text(
            _format_user_history_message(m) if m.sender_role == "user" else _format_folded_assistant_message(m)
        )
        for m in kept
    )

    def _apply_compact_entry(cur: dict[str, Any]) -> dict[str, Any]:
        next_anchor_in, next_anchor_z23 = _reset_anchor_after_compaction(
            cur,
            before_z23=before_z23,
            after_z23=after_z23,
            sys_tokens=sys_tokens,
            tools_tokens=tools_tokens,
        )
        return {
            **cur,
            "summary": new_summary,
            "covered_until_id": new_covered_id,
            "covered_until_ts": new_covered_ts,
            "compacted_count": int(cur.get("compacted_count") or 0) + 1,
            "last_tokens": after_z23,
            "last_input_tokens": next_anchor_in,
            "anchor_input_tokens": next_anchor_in if int(cur.get("anchor_input_tokens") or 0) > 0 else 0,
            "anchor_zone23_tokens": next_anchor_z23,
            "pending_compaction": None,
            "updated_at": datetime.now(UTC).isoformat(),
        }

    updated_entry = await _atomic_update_thread_summary(db, canvas, thread_id, _apply_compact_entry)
    new_count = int(updated_entry.get("compacted_count") or 1)
    next_proj = int(updated_entry.get("last_input_tokens") or (sys_tokens + tools_tokens + after_z23))

    if has_anchor:
        report_before = max(before_z23, prev_proj)
        report_after = next_proj
    elif valid_msgs:
        report_before = sys_tokens + tools_tokens + before_z23
        report_after = sys_tokens + tools_tokens + after_z23
    else:
        report_before = before_z23
        report_after = after_z23

    marker_msg = await _emit_compaction_marker(
        db,
        canvas_id=canvas.id,
        thread_id=thread_id,
        before_tokens=report_before,
        after_tokens=report_after,
        compacted_count=new_count,
        summary=new_summary,
    )

    return {
        "thread_id": thread_id,
        "before_tokens": report_before,
        "after_tokens": report_after,
        "compacted": True,
        "system_tokens": sys_tokens,
        "tools_tokens": tools_tokens,
        "message_tokens": after_z23,
        "context_window": spec["context_window"],
        "limit_tokens": spec["hard_tokens"],
        "precompact_tokens": spec["precompact_tokens"],
        "compacted_count": new_count,
        "summary_preview": new_summary[:1200],
        "summary": new_summary,
        "message_id": marker_msg.id,
    }


async def build_thread_history_messages(
    *,
    db: AsyncSession,
    canvas: Canvas | None,
    thread_id: str | None,
    exclude_message_ids: set[str] | None = None,
    exclude_run_id: str | None = None,
    models: ModelRegistry | None = None,
    model_spec: str | None = None,
    user_cache_key: str | None = None,
    precompact_tokens: int | None = None,
    hard_compact_tokens: int | None = None,
    keep_recent_tokens: int | None = None,
) -> tuple[list[ModelMessage], dict[str, Any]]:
    """Build Zone 2 (archive summary) + Zone 3 (real user/assistant turns) + trigger 120K/160K compaction."""
    spec = resolve_compact_spec(model_spec, settings=models.settings if models else None)
    eff_pre = precompact_tokens if precompact_tokens is not None else spec["precompact_tokens"]
    eff_hard = hard_compact_tokens if hard_compact_tokens is not None else spec["hard_tokens"]
    eff_keep = keep_recent_tokens if keep_recent_tokens is not None else spec["keep_recent_tokens"]
    sys_tokens, tools_tokens = get_zone1_token_estimates()

    if not thread_id:
        return [], {
            "tokens": 0,
            "limit_tokens": eff_hard,
            "precompact_tokens": eff_pre,
            "keep_recent_tokens": eff_keep,
            "context_window": spec["context_window"],
            "system_tokens": sys_tokens,
            "tools_tokens": tools_tokens,
            "message_tokens": 0,
            "summary_preview": "",
            "compacted_count": 0,
            "should_bg_compact": False,
        }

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
    excl = exclude_message_ids or set()
    prior_msgs: list[Message] = []
    for m in all_msgs:
        if m.id in excl or m.sender_role not in ("user", "assistant"):
            continue
        meta = dict(m.metadata_json or {})
        if exclude_run_id and meta.get("run_id") == exclude_run_id:
            continue
        if not (m.content or "").strip():
            continue
        prior_msgs.append(m)

    c_settings = dict(canvas.settings or {}) if canvas is not None else {}
    summaries_map = dict(c_settings.get("thread_summaries") or {})
    entry = dict(summaries_map.get(thread_id) or {})

    summary_text = str(entry.get("summary") or "")
    covered_until_id = str(entry.get("covered_until_id") or "")
    covered_until_ts = float(entry.get("covered_until_ts") or 0.0)

    active_msgs = _slice_after_covered(prior_msgs, covered_until_id, covered_until_ts)
    est_zone23 = estimate_tokens_from_text(summary_text) + sum(
        estimate_tokens_from_text(
            _format_user_history_message(m) if m.sender_role == "user" else _format_folded_assistant_message(m)
        )
        for m in active_msgs
    )
    projected_tokens, _, _ = project_thread_context_tokens(
        est_zone23, entry, has_messages=bool(prior_msgs)
    )
    to_compact_probe, _ = _split_by_keep_recent_tokens(active_msgs, eff_keep)

    # 160K hard switch: swap in ready pre-compaction OR run synchronous compaction now
    if (
        canvas is not None
        and (est_zone23 >= eff_hard or projected_tokens >= eff_hard)
        and len(to_compact_probe) > 0
    ):
        pending_draft = dict(entry.get("pending_compaction") or {})
        draft_ts = float(pending_draft.get("covered_until_ts") or 0.0)
        if (
            pending_draft.get("summary")
            and pending_draft.get("covered_until_id")
            and float(draft_ts or 0.0) > float(covered_until_ts or 0.0)
        ):
            before_swap_tokens = max(est_zone23, projected_tokens)
            prev_count_before_swap = int(entry.get("compacted_count") or 0)
            draft_summary = str(pending_draft["summary"])
            draft_cov_id = str(pending_draft["covered_until_id"])
            after_msgs_cand = _slice_after_covered(prior_msgs, draft_cov_id, draft_ts)
            new_est = estimate_tokens_from_text(draft_summary) + sum(
                estimate_tokens_from_text(
                    _format_user_history_message(m)
                    if m.sender_role == "user"
                    else _format_folded_assistant_message(m)
                )
                for m in after_msgs_cand
            )

            def _swap_pending(cur: dict[str, Any]) -> dict[str, Any]:
                if float(draft_ts or 0.0) <= float(cur.get("covered_until_ts") or 0.0):
                    return {**cur, "pending_compaction": None}
                next_anchor_in, next_anchor_z23 = _reset_anchor_after_compaction(
                    cur,
                    before_z23=est_zone23,
                    after_z23=new_est,
                    sys_tokens=sys_tokens,
                    tools_tokens=tools_tokens,
                )
                return {
                    **cur,
                    "summary": draft_summary,
                    "covered_until_id": draft_cov_id,
                    "covered_until_ts": draft_ts,
                    "compacted_count": int(cur.get("compacted_count") or 0) + 1,
                    "last_tokens": new_est,
                    "last_input_tokens": next_anchor_in,
                    "anchor_input_tokens": next_anchor_in if int(cur.get("anchor_input_tokens") or 0) > 0 else 0,
                    "anchor_zone23_tokens": next_anchor_z23,
                    "pending_compaction": None,
                    "updated_at": datetime.now(UTC).isoformat(),
                }

            entry = await _atomic_update_thread_summary(db, canvas, thread_id, _swap_pending)
            summary_text = str(entry.get("summary") or draft_summary)
            covered_until_id = str(entry.get("covered_until_id") or draft_cov_id)
            covered_until_ts = float(entry.get("covered_until_ts") or draft_ts)
            active_msgs = _slice_after_covered(prior_msgs, covered_until_id, covered_until_ts)
            est_zone23 = estimate_tokens_from_text(summary_text) + sum(
                estimate_tokens_from_text(
                    _format_user_history_message(m)
                    if m.sender_role == "user"
                    else _format_folded_assistant_message(m)
                )
                for m in active_msgs
            )
            projected_tokens, _, _ = project_thread_context_tokens(
                est_zone23, entry, has_messages=bool(prior_msgs)
            )
            if int(entry.get("compacted_count") or 0) > prev_count_before_swap:
                await _emit_compaction_marker(
                    db,
                    canvas_id=canvas.id,
                    thread_id=thread_id,
                    before_tokens=before_swap_tokens,
                    after_tokens=projected_tokens,
                    compacted_count=int(entry.get("compacted_count") or 1),
                    summary=summary_text,
                )
        else:
            await compact_thread_history(
                db=db,
                canvas=canvas,
                thread_id=thread_id,
                models=models,
                keep_recent_tokens=eff_keep,
                force=False,
                exclude_message_ids=excl,
                exclude_run_id=exclude_run_id,
                model_spec=model_spec,
                user_cache_key=user_cache_key,
            )
            entry = dict((canvas.settings or {}).get("thread_summaries", {}).get(thread_id) or {})
            summary_text = str(entry.get("summary") or "")
            covered_until_id = str(entry.get("covered_until_id") or "")
            covered_until_ts = float(entry.get("covered_until_ts") or 0.0)
            active_msgs = _slice_after_covered(prior_msgs, covered_until_id, covered_until_ts)
            est_zone23 = estimate_tokens_from_text(summary_text) + sum(
                estimate_tokens_from_text(
                    _format_user_history_message(m)
                    if m.sender_role == "user"
                    else _format_folded_assistant_message(m)
                )
                for m in active_msgs
            )
            projected_tokens, _, _ = project_thread_context_tokens(
                est_zone23, entry, has_messages=bool(prior_msgs)
            )

    to_compact_after, _ = _split_by_keep_recent_tokens(active_msgs, eff_keep)
    pending_existing = dict(entry.get("pending_compaction") or {})
    has_valid_pending = bool(
        pending_existing.get("summary")
        and float(pending_existing.get("covered_until_ts") or 0.0) > float(covered_until_ts or 0.0)
    )
    should_bg_compact = (
        canvas is not None
        and (est_zone23 >= eff_pre or projected_tokens >= eff_pre)
        and len(to_compact_after) > 0
        and not has_valid_pending
        and thread_id not in _BG_IN_FLIGHT_THREADS
    )

    history = _build_zone23_model_messages(summary_text, active_msgs)

    usage_meta = {
        "tokens": projected_tokens,
        "limit_tokens": eff_hard,
        "precompact_tokens": eff_pre,
        "keep_recent_tokens": eff_keep,
        "context_window": spec["context_window"],
        "system_tokens": sys_tokens,
        "tools_tokens": tools_tokens,
        "message_tokens": est_zone23,
        "summary_preview": summary_text[:1200],
        "cache_hit_rate": entry.get("last_cache_hit_rate"),
        "compacted_count": int(entry.get("compacted_count") or 0),
        "should_bg_compact": should_bg_compact,
    }
    return history, usage_meta


async def run_background_precompact(
    *,
    session_factory: Any,
    canvas_id: str,
    thread_id: str,
    models: ModelRegistry | None,
    model_spec: str | None = None,
    user_cache_key: str | None = None,
) -> None:
    """120K background pre-compaction: prepares `pending_compaction` reusing warm DeepSeek KV prefix."""
    if thread_id in _BG_IN_FLIGHT_THREADS:
        return
    _BG_IN_FLIGHT_THREADS.add(thread_id)
    try:
        spec = resolve_compact_spec(model_spec, settings=models.settings if models else None)
        async with session_factory() as db:
            canvas = await db.get(Canvas, canvas_id)
            if canvas is None:
                return
            all_msgs = list(
                (
                    await db.scalars(
                        select(Message)
                        .where(Message.thread_id == thread_id)
                        .order_by(Message.created_at.asc(), Message.id.asc())
                    )
                ).all()
            )
            valid = [
                m
                for m in all_msgs
                if m.sender_role in ("user", "assistant") and (m.content or "").strip()
            ]
            c_settings = dict(canvas.settings or {})
            entry = dict((c_settings.get("thread_summaries") or {}).get(thread_id) or {})
            prev_summary = str(entry.get("summary") or "")
            covered_id = str(entry.get("covered_until_id") or "")
            covered_ts = float(entry.get("covered_until_ts") or 0.0)
            active = _slice_after_covered(valid, covered_id, covered_ts)
            to_compact, _ = _split_by_keep_recent_tokens(active, spec["keep_recent_tokens"])
            if not to_compact:
                return
            draft_summary = await _llm_compact_messages(
                prev_summary,
                to_compact,
                models,
                model_spec=model_spec,
                user_cache_key=user_cache_key,
            )
            last_compacted = to_compact[-1]
            draft_ts = _to_utc_ts(last_compacted.created_at)
            if float(draft_ts or 0.0) <= float(covered_ts or 0.0):
                return
            await _atomic_update_thread_summary(
                db,
                canvas,
                thread_id,
                lambda cur: (
                    cur
                    if float(draft_ts or 0.0) <= float(cur.get("covered_until_ts") or 0.0)
                    else {
                        **cur,
                        "pending_compaction": {
                            "summary": draft_summary,
                            "covered_until_id": last_compacted.id,
                            "covered_until_ts": draft_ts,
                            "prepared_at": datetime.now(UTC).isoformat(),
                        },
                    }
                ),
            )
    except Exception as exc:
        logger.warning("Background pre-compaction failed for thread %s: %s", thread_id, exc)
    finally:
        _BG_IN_FLIGHT_THREADS.discard(thread_id)


def schedule_background_precompact(
    *,
    session_factory: Any,
    canvas_id: str,
    thread_id: str,
    models: ModelRegistry | None,
    model_spec: str | None = None,
    user_cache_key: str | None = None,
) -> None:
    if thread_id in _BG_IN_FLIGHT_THREADS:
        return
    try:
        task = asyncio.create_task(
            run_background_precompact(
                session_factory=session_factory,
                canvas_id=canvas_id,
                thread_id=thread_id,
                models=models,
                model_spec=model_spec,
                user_cache_key=user_cache_key,
            )
        )
        _BG_PRECOMPACT_TASKS.add(task)
        task.add_done_callback(_BG_PRECOMPACT_TASKS.discard)
    except RuntimeError:
        pass


def _offload_quantum_inline_images(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Offload oldest batch (quantum of 4) of inline `BinaryContent` / `ImageUrl` images when > 8 images or > 12 MiB."""
    img_locs: list[tuple[int, int, int | None, int]] = []
    total_bytes = 0
    for mi, m in enumerate(messages):
        if not isinstance(m, ModelRequest):
            continue
        for pi, part in enumerate(m.parts):
            if isinstance(part, (UserPromptPart, ToolReturnPart)):
                c = part.content
                if isinstance(c, BinaryContent) and str(c.media_type).startswith("image/"):
                    sz = len(c.data)
                    total_bytes += sz
                    img_locs.append((mi, pi, None, sz))
                elif isinstance(c, ImageUrl):
                    img_locs.append((mi, pi, None, 0))
                elif isinstance(c, Sequence) and not isinstance(c, (str, bytes, bytearray)):
                    for si, sub in enumerate(c):
                        if isinstance(sub, BinaryContent) and str(sub.media_type).startswith("image/"):
                            sz = len(sub.data)
                            total_bytes += sz
                            img_locs.append((mi, pi, si, sz))
                        elif isinstance(sub, ImageUrl):
                            img_locs.append((mi, pi, si, 0))

    if len(img_locs) <= MAX_INLINE_RUN_IMAGES and total_bytes <= MAX_INLINE_RUN_IMAGE_BYTES:
        return messages

    out = list(messages)
    idx = 0
    remaining_count = len(img_locs)
    remaining_bytes = total_bytes
    to_offload: set[tuple[int, int, int | None]] = set()
    while (
        remaining_count > MAX_INLINE_RUN_IMAGES or remaining_bytes > MAX_INLINE_RUN_IMAGE_BYTES
    ) and remaining_count > 1:
        batch_n = min(IMAGE_OFFLOAD_QUANTUM, remaining_count - 1)
        for _ in range(batch_n):
            mi, pi, si, sz = img_locs[idx]
            idx += 1
            remaining_count -= 1
            remaining_bytes -= sz
            to_offload.add((mi, pi, si))

    if not to_offload:
        return messages

    touched_msgs = {mi for mi, _, _ in to_offload}
    for mi in touched_msgs:
        req = out[mi]
        if not isinstance(req, ModelRequest):
            continue
        new_parts = list(req.parts)
        for pi, part in enumerate(new_parts):
            if (mi, pi, None) in to_offload and isinstance(part, (UserPromptPart, ToolReturnPart)):
                new_parts[pi] = replace(part, content=_OFFLOADED_IMAGE_PLACEHOLDER)
            elif isinstance(part, (UserPromptPart, ToolReturnPart)) and isinstance(
                part.content, Sequence
            ) and not isinstance(part.content, (str, bytes, bytearray)):
                sub_list = list(part.content)
                changed_sub = False
                for si in range(len(sub_list)):
                    if (mi, pi, si) in to_offload:
                        sub_list[si] = _OFFLOADED_IMAGE_PLACEHOLDER
                        changed_sub = True
                if changed_sub:
                    new_parts[pi] = replace(part, content=sub_list)
        out[mi] = replace(req, parts=new_parts)
    return out


def _bound_single_tool_return_text(txt: str) -> tuple[str, bool]:
    """Bound a single gigantic `ToolReturnPart` (> 12.5K tokens or > 36K chars) via 50/50 head + tail."""
    tok = estimate_tokens_from_text(txt)
    if len(txt) <= MAX_SINGLE_TOOL_RETURN_CHARS and tok <= MAX_SINGLE_TOOL_RETURN_TOKENS:
        return txt, False
    if _SINGLE_OBS_OMIT_MARKER in txt:
        return txt, False
    char_budget = min(
        MAX_SINGLE_TOOL_RETURN_CHARS - len(_SINGLE_OBS_OMIT_MARKER),
        max(4_000, int(len(txt) * (11_500 / max(1, tok)))),
    )
    half = max(2_000, char_budget // 2)
    if len(txt) <= half * 2 + len(_SINGLE_OBS_OMIT_MARKER):
        return txt, False
    bounded = txt[:half] + _SINGLE_OBS_OMIT_MARKER + txt[-half:]
    return bounded, True


def prune_large_run_observations(
    messages: list[ModelMessage], max_obs_tokens: int = MAX_INTRA_RUN_OBS_TOKENS
) -> list[ModelMessage]:
    """2-tier intra-run observation pruning + quantum inline-image offloading:
    1) Offload oldest batch of 4 inline `BinaryContent` images when > 8 images or > 12 MiB.
    2) Bound any single gigantic `ToolReturnPart` (> 12,500 tokens / ~36,000 chars) via 50/50 head + tail.
    3) Under intra-run pressure (> `max_obs_tokens`), prune older `ToolReturnPart` texts to
       `head[:4096] + ... + tail[-1024:]` (and > 1600 chars under high pressure) keeping aliases & errors!
    """
    pruned = _offload_quantum_inline_images(messages)
    copied = pruned is not messages

    obs_entries: list[tuple[int, int, int, int]] = []
    total = 0
    for mi, m in enumerate(pruned):
        if not isinstance(m, ModelRequest):
            continue
        req_parts: list[Any] | None = None
        for pi, part in enumerate(m.parts):
            if not isinstance(part, ToolReturnPart):
                continue
            if isinstance(part.content, str):
                bounded_txt, did_bound = _bound_single_tool_return_text(part.content)
                if did_bound:
                    if not copied:
                        pruned = list(pruned)
                        copied = True
                    if req_parts is None:
                        req_parts = list(m.parts)
                    part = replace(part, content=bounded_txt)
                    req_parts[pi] = part
                raw_txt = bounded_txt
            else:
                raw_txt = str(part.content or "")
            tok = estimate_tokens_from_text(raw_txt)
            total += tok
            if len(raw_txt) > 1600 or tok > 400:
                obs_entries.append((mi, pi, tok, len(raw_txt)))
        if req_parts is not None:
            pruned[mi] = replace(m, parts=req_parts)

    if total <= max_obs_tokens or not obs_entries:
        return pruned

    if not copied:
        pruned = list(pruned)

    low_water_target = max(12_000, max_obs_tokens // 2)
    candidates = obs_entries[:-2] if len(obs_entries) > 2 else obs_entries[:-1]

    def _shrink_part(mi: int, pi: int, head_n: int, tail_n: int) -> tuple[int, int]:
        req = pruned[mi]
        if not isinstance(req, ModelRequest):
            return 0, 0
        parts = list(req.parts)
        old_part = parts[pi]
        if not isinstance(old_part, ToolReturnPart) or not isinstance(old_part.content, str):
            return 0, 0
        src = old_part.content
        if _OLD_OBS_PRUNE_MARKER in src:
            left_p, right_p = src.split(_OLD_OBS_PRUNE_MARKER, 1)
            if len(left_p) <= head_n and len(right_p) <= tail_n:
                return 0, len(src)
            before_t = estimate_tokens_from_text(src)
            shrunk = left_p[:head_n] + _OLD_OBS_PRUNE_MARKER + right_p[-tail_n:]
        else:
            if len(src) <= head_n + tail_n + len(_OLD_OBS_PRUNE_MARKER):
                return 0, len(src)
            before_t = estimate_tokens_from_text(src)
            shrunk = src[:head_n] + _OLD_OBS_PRUNE_MARKER + src[-tail_n:]
        after_t = estimate_tokens_from_text(shrunk)
        parts[pi] = replace(old_part, content=shrunk)
        pruned[mi] = replace(req, parts=parts)
        return max(0, before_t - after_t), len(shrunk)

    cand_list = [[mi, pi, tok, char_len] for mi, pi, tok, char_len in candidates]

    # Pass 1: prune older bulky tool returns (> 8192 chars) to head[:4096] + marker + tail[-1024:]
    for entry in cand_list:
        if total <= low_water_target:
            break
        mi, pi, _tok, char_len = entry
        if char_len > 8192:
            saved_tok, new_len = _shrink_part(mi, pi, 4096, 1024)
            total -= saved_tok
            entry[3] = new_len

    # Pass 2 (high pressure): also prune older medium/shrunk tool returns (> 1600 chars) preserving head + tail
    if total > low_water_target:
        for entry in cand_list:
            if total <= low_water_target:
                break
            mi, pi, _tok, char_len = entry
            if char_len > 5200:
                saved_tok, new_len = _shrink_part(mi, pi, 4096, 1024)
                total -= saved_tok
                char_len = new_len
                entry[3] = new_len
            if total > low_water_target and char_len > 1600:
                saved_tok, new_len = _shrink_part(mi, pi, 900, 400)
                total -= saved_tok
                entry[3] = new_len

    return pruned


def _extract_search_grams(query: str) -> tuple[list[str], list[str]]:
    raw_words = [
        tok.strip().lower()
        for tok in re.split(r"[\s,，。！？、；：\"'“”‘’()（）\[\]【】]+", query.strip())
        if len(tok.strip()) >= 1
    ]
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", query)
    bigrams: list[str] = []
    for run in cjk_runs:
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg not in bigrams:
                bigrams.append(bg)
    return raw_words, bigrams


async def search_thread_history(
    db: AsyncSession,
    thread_id: str | None,
    query: str,
    limit: int = 8,
) -> list[dict[str, str]]:
    """Retrieve original pre-compaction details with CJK bigram scoring and match-centered snippets."""
    if not thread_id or not (query or "").strip():
        return []
    words, bigrams = _extract_search_grams(query)
    if not words and not bigrams:
        return []

    msgs = list(
        (
            await db.scalars(
                select(Message)
                .where(Message.thread_id == thread_id)
                .order_by(Message.created_at.desc())
                .limit(400)
            )
        ).all()
    )
    scored: list[tuple[int, int, Message]] = []
    for m in msgs:
        if m.sender_role not in ("user", "assistant"):
            continue
        txt = (m.content or "").strip()
        if not txt:
            continue
        low = txt.lower()
        score = 0
        first_pos = -1
        for w in words:
            pos = low.find(w)
            if pos >= 0:
                score += 4
                if first_pos < 0 or pos < first_pos:
                    first_pos = pos
        for bg in bigrams:
            pos = low.find(bg)
            if pos >= 0:
                score += 1
                if first_pos < 0 or pos < first_pos:
                    first_pos = pos
        if score > 0:
            scored.append((score, max(0, first_pos), m))
    scored.sort(key=lambda item: item[0], reverse=True)

    out: list[dict[str, str]] = []
    for _, pos, m in scored[:limit]:
        role = "用户" if m.sender_role == "user" else "Agent"
        ts = m.created_at.strftime("%m-%d %H:%M") if m.created_at else ""
        full = (m.content or "").strip()
        if len(full) <= 600:
            snippet = full
        else:
            start = max(0, min(pos - 160, len(full) - 600))
            end = start + 600
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(full) else ""
            snippet = f"{prefix}{full[start:end]}{suffix}"
        out.append({"role": role, "time": ts, "content": snippet})
    return out


_CLOSE_MEM_GUIDANCE_RE = re.compile(r"</\s*memory-guidance\s*>", re.I)
_CLOSE_EXT_CONTENT_RE = re.compile(r"</\s*external_content\s*>", re.I)
_CLOSE_COMPACTED_SUM_RE = re.compile(r"</\s*compacted-summary\s*>", re.I)


def _escape_memory_guidance_tags(text: str) -> str:
    """Escape closing boundary tags so user text / memories cannot break out of `<memory-guidance>`."""
    escaped = _CLOSE_MEM_GUIDANCE_RE.sub(lambda _m: "<\\/memory-guidance>", text)
    escaped = _CLOSE_EXT_CONTENT_RE.sub(lambda _m: "<\\/external_content>", escaped)
    escaped = _CLOSE_COMPACTED_SUM_RE.sub(lambda _m: "<\\/compacted-summary>", escaped)
    return escaped


def _truncate_text_to_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens_from_text(text) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = f"{text[:mid].rstrip()}…" if mid > 0 else ""
        if estimate_tokens_from_text(cand) <= max_tokens:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return f"{text[:best].rstrip()}…" if best > 0 else ""


def _format_scoped_memory_line(item: dict[str, Any], idx: int) -> str:
    mid = _escape_memory_guidance_tags(str(item.get("id") or f"m{idx + 1}").strip()[:64])
    raw_cat = str(item.get("category") or "general").strip().lower()
    cat = (
        raw_cat
        if raw_cat in ("style", "character", "workflow", "constraint", "general")
        else "general"
    )
    txt = _escape_memory_guidance_tags(
        re.sub(r"\s+", " ", str(item.get("text") or "").strip())[:200]
    )
    return f"- [{mid}] ({cat}) {txt}"


def _select_newest_memory_lines(
    items: list[dict[str, Any]] | None,
    token_budget: int,
) -> tuple[list[str], int]:
    """Filter enabled non-empty items and select newest-first within `token_budget`, preserving chronological order."""
    enabled_items = [
        m
        for m in (items or [])
        if isinstance(m, dict)
        and m.get("enabled", True) is not False
        and str(m.get("text") or "").strip()
    ]
    if token_budget <= 0 or not enabled_items:
        return [], 0

    kept_rev: list[str] = []
    used_tokens = 0
    for idx in range(len(enabled_items) - 1, -1, -1):
        line = _format_scoped_memory_line(enabled_items[idx], idx)
        cand_joined = "\n".join([line, *reversed(kept_rev)])
        cand_tokens = estimate_tokens_from_text(cand_joined)
        if cand_tokens > token_budget:
            break
        kept_rev.append(line)
        used_tokens = cand_tokens

    kept_rev.reverse()
    return kept_rev, used_tokens


def _render_scoped_memory_guidance(
    *,
    custom_instructions: str = "",
    user_memories: list[dict[str, Any]] | None = None,
    folder_memories: list[dict[str, Any]] | None = None,
    folder_name: str | None = None,
    canvas_memories: list[dict[str, Any]] | None = None,
    learn_from_generations: bool = True,
) -> str:
    """Render `<memory-guidance>` with precedence law and independent `2000` / `3000` token budgets."""
    raw_ci = _escape_memory_guidance_tags((custom_instructions or "").strip())
    has_enabled_user_mems = any(
        isinstance(m, dict)
        and m.get("enabled", True) is not False
        and str(m.get("text") or "").strip()
        for m in (user_memories or [])
    )
    if raw_ci:
        ci_cap = (
            min(MAX_USER_MEMORY_TOKENS, 1_400)
            if has_enabled_user_mems and estimate_tokens_from_text(raw_ci) > 1_400
            else MAX_USER_MEMORY_TOKENS
        )
        kept_ci = _truncate_text_to_tokens(raw_ci, ci_cap)
        ci_used = estimate_tokens_from_text(kept_ci)
    else:
        kept_ci = ""
        ci_used = 0

    rem_user_budget = max(0, MAX_USER_MEMORY_TOKENS - ci_used)
    kept_user_lines, _ = _select_newest_memory_lines(user_memories, rem_user_budget)

    # Project + Canvas chain (3,000 tokens): prioritize newest canvas_memories first, then newest folder_memories
    kept_canvas_lines, canvas_used = _select_newest_memory_lines(
        canvas_memories, MAX_PROJECT_CANVAS_MEMORY_TOKENS
    )
    rem_pc_budget = max(0, MAX_PROJECT_CANVAS_MEMORY_TOKENS - canvas_used)
    kept_folder_lines, _ = _select_newest_memory_lines(folder_memories, rem_pc_budget)

    if not (kept_ci or kept_user_lines or kept_folder_lines or kept_canvas_lines):
        if not learn_from_generations:
            return '自动偏好学习: 已关闭（未获用户明确「记住…」指令时勿调用 save_memory(scope="user")）'
        return ""

    learn_hint = (
        "自动偏好学习: 已开启"
        if learn_from_generations
        else '自动偏好学习: 已关闭（仅当用户明确说「记住…」时才写入 scope="user"）'
    )
    header_block = (
        "<memory-guidance>\n"
        "优先级准则：用户当轮直接指令 > 当前画布记忆 (canvas) > 所属项目共享记忆 (project) > "
        "个人长期偏好与全局规范 (user)。如需更新冲突规则请传 save_memory(..., replaces=ID)。\n"
        f"{learn_hint}"
    )
    body_blocks: list[str] = []
    if kept_ci:
        body_blocks.append(f"用户全局工作规范:\n{kept_ci}")
    if kept_user_lines:
        body_blocks.append('[个人全局记忆 scope="user"]\n' + "\n".join(kept_user_lines))
    if kept_folder_lines:
        safe_fname = _escape_memory_guidance_tags((folder_name or "未命名项目").strip())
        body_blocks.append(
            f'[项目共享记忆「{safe_fname}」 scope="project"]\n' + "\n".join(kept_folder_lines)
        )
    if kept_canvas_lines:
        body_blocks.append('[当前画布记忆 scope="canvas"]\n' + "\n".join(kept_canvas_lines))

    return "\n\n".join([header_block, *body_blocks]) + "\n</memory-guidance>"


def _render_unresolved_comments_block(
    comments: list[dict[str, Any]],
    *,
    by_id: dict[str, CanvasNode],
    aliases: AliasRegistry,
) -> str:
    """Render up to 10 unresolved review comments safely inside `<external_content>` for Zone 4."""
    unresolved = [
        c
        for c in comments
        if isinstance(c, dict)
        and not c.get("resolved")
        and str(c.get("text") or "").strip()
    ]
    if not unresolved:
        return ""

    lines: list[str] = []
    for c in unresolved[:10]:
        cid = _escape_memory_guidance_tags(str(c.get("id") or "cmt").strip()[:48])
        author = _escape_memory_guidance_tags(
            str(c.get("author") or "审阅人").replace("\n", " ").strip()[:40] or "审阅人"
        )
        raw_text = re.sub(r"\s+", " ", str(c.get("text") or "").strip())[:140]
        safe_text = _escape_memory_guidance_tags(raw_text)
        nid = str(c.get("node_id") or "").strip()
        replies = [r for r in list(c.get("replies") or []) if isinstance(r, dict)]
        reply_suffix = ""
        if replies:
            last_r = replies[-1]
            r_author = _escape_memory_guidance_tags(
                str(last_r.get("author") or "回复").replace("\n", " ").strip()[:24]
            )
            r_txt = _escape_memory_guidance_tags(
                re.sub(r"\s+", " ", str(last_r.get("text") or "").strip())[:60]
            )
            if r_txt:
                reply_suffix = f" [回复({r_author}): {r_txt}]"

        if nid and nid in by_id:
            nd = by_id[nid]
            alias = aliases.alias_of(nid)
            node_title = _escape_memory_guidance_tags(
                (nd.title or nd.node_type or "未命名").replace("\n", " ").strip()[:60]
            )
            lines.append(
                f"- [{cid}] 关联节点 {alias}「{node_title}」（{author}）：{safe_text}{reply_suffix}"
            )
        else:
            try:
                cx = int(float(c.get("x") or 0.0))
                cy = int(float(c.get("y") or 0.0))
            except (ValueError, TypeError):
                cx, cy = 0, 0
            lines.append(f"- [{cid}] 画布坐标({cx},{cy})（{author}）：{safe_text}{reply_suffix}")

    return (
        "【画布待处理审阅批注（处理后可调用 canvas_ops 的 resolve_comment 标记已解决）】\n"
        "<external_content type='canvas_comments' untrusted='true'>\n"
        + "\n".join(lines)
        + "\n</external_content>"
    )


async def build_canvas_blackboard_and_diff(
    *,
    db: AsyncSession,
    canvas: Canvas | None,
    canvas_id: str,
    thread_id: str | None,
    selected_node_ids: list[str],
    focus_text: str,
    touched_node_ids: list[str] | None = None,
    viewport_rect: dict[str, float] | None = None,
    active_node_ids: set[str] | None = None,
    custom_instructions: str = "",
    memories: list[dict[str, Any]] | None = None,
    canvas_memories: list[dict[str, Any]] | None = None,
    user_memories: list[dict[str, Any]] | None = None,
    folder_memories: list[dict[str, Any]] | None = None,
    folder_name: str | None = None,
    character_cards: list[dict[str, Any]] | None = None,
    learn_from_generations: bool = True,
    cost_summary_line: str = "",
    saved_refs: dict[str, str] | None = None,
) -> tuple[str, list[CanvasNode], AliasRegistry]:
    """Build Zone 4 Dynamic Tail: L0 map + L1 focus (with coordinates!) + change diff + sibling runs."""
    from app.agents.character_cards import render_character_cards_blackboard

    nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(CanvasNode.canvas_id == canvas_id)
                .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(CanvasEdge.canvas_id == canvas_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    aliases = AliasRegistry(nodes, saved_refs=saved_refs)
    by_id = {n.id: n for n in nodes}

    sections: list[str] = []
    dt_now = datetime.now(UTC)
    bucketed_min = (dt_now.minute // 10) * 10
    now_str = dt_now.replace(minute=bucketed_min, second=0, microsecond=0).strftime(
        "%Y-%m-%d %H:%M UTC"
    )
    header_bits = [f"当前时间: {now_str}"]
    if canvas is not None:
        header_bits.append(f"画布名称:「{canvas.title}」")
    if cost_summary_line:
        header_bits.append(cost_summary_line)
    sections.append(" | ".join(header_bits))

    eff_canvas_memories = canvas_memories if canvas_memories is not None else memories
    mem_guidance_block = _render_scoped_memory_guidance(
        custom_instructions=custom_instructions,
        user_memories=user_memories,
        folder_memories=folder_memories,
        folder_name=folder_name,
        canvas_memories=eff_canvas_memories,
        learn_from_generations=learn_from_generations,
    )
    if mem_guidance_block:
        sections.append(mem_guidance_block)

    char_cards_block = render_character_cards_blackboard(character_cards)
    if char_cards_block:
        sections.append(char_cards_block)

    if thread_id:
        last_asst = await db.scalar(
            select(Message)
            .where(Message.thread_id == thread_id, Message.sender_role == "assistant")
            .order_by(Message.created_at.desc())
        )
        if last_asst is not None and last_asst.created_at is not None:
            from app.models.task import TaskItem

            since_ts = _to_utc_ts(last_asst.created_at)
            last_meta = dict(last_asst.metadata_json or {})
            prev_snap_ids = set(last_meta.get("canvas_node_ids") or [])
            last_run_id = str(last_meta.get("run_id") or "")
            own_async_node_ids: set[str] = set()
            if last_run_id:
                own_t_nodes = list(
                    (
                        await db.scalars(
                            select(TaskItem.target_node_id).where(
                                TaskItem.run_id == last_run_id,
                                TaskItem.target_node_id.is_not(None),
                            )
                        )
                    ).all()
                )
                own_async_node_ids.update(str(nid) for nid in own_t_nodes if nid)
                for n in nodes:
                    sub_nid = (n.output or {}).get("spawned_subtitle_node_id")
                    if n.id in own_async_node_ids and sub_nid:
                        own_async_node_ids.add(str(sub_nid))

            cur_ids = {n.id for n in nodes}
            added_since = [
                n for n in nodes if _to_utc_ts(n.created_at) > since_ts and n.id not in own_async_node_ids
            ]
            updated_since = [
                n
                for n in nodes
                if _to_utc_ts(n.updated_at) > since_ts
                and n not in added_since
                and n.id not in own_async_node_ids
            ]
            own_completed_since = [
                n for n in nodes if n.id in own_async_node_ids and _to_utc_ts(n.updated_at) > since_ts
            ]
            removed_since_count = len(prev_snap_ids - cur_ids) if prev_snap_ids else 0
            diff_bits: list[str] = []
            if added_since:
                diff_bits.append(
                    "新增节点: " + "、".join(f"{aliases.alias_of(n.id)}「{n.title}」" for n in added_since[:8])
                )
            if updated_since:
                diff_bits.append(
                    "改动节点: "
                    + "、".join(f"{aliases.alias_of(n.id)}「{n.title}」(v{n.version})" for n in updated_since[:8])
                )
            if removed_since_count:
                diff_bits.append(f"已删除 {removed_since_count} 个先前节点")
            if diff_bits:
                sections.append(
                    "自你上次回复以来的画布变更 diff（由用户/协作者/其他会话引起）:\n"
                    + "；".join(diff_bits)
                )
            if own_completed_since:
                sections.append(
                    "你上一轮异步派发且现已更新完成的节点: "
                    + "、".join(
                        f"{aliases.alias_of(n.id)}「{n.title}」({n.status}, v{n.version})"
                        for n in own_completed_since[:8]
                    )
                )

    sibling_runs = list(
        (
            await db.scalars(
                select(AgentRun)
                .where(
                    AgentRun.canvas_id == canvas_id,
                    AgentRun.thread_id.is_distinct_from(thread_id),
                    AgentRun.status == "completed",
                )
                .order_by(AgentRun.updated_at.desc())
                .limit(3)
            )
        ).all()
    )
    if sibling_runs:
        sib_lines = [f"- 目标「{(r.goal or '')[:45]}」→ {(r.summary or '')[:70]}" for r in sibling_runs]
        sections.append("同画布其他会话近期进展:\n" + "\n".join(sib_lines))

    if not nodes:
        if viewport_rect:
            vp_cx = int(viewport_rect.get("cx", 240))
            vp_cy = int(viewport_rect.get("cy", 200))
            sections.append(f"当前画布为空。发起人当前视野中心约 ({vp_cx}, {vp_cy})。")
        else:
            sections.append("当前画布为空，尚无节点。")
        empty_cmts = list((canvas.settings or {}).get("comments") or []) if canvas is not None else []
        empty_cmt_block = _render_unresolved_comments_block(empty_cmts, by_id=by_id, aliases=aliases)
        if empty_cmt_block:
            sections.append(empty_cmt_block)
        return "\n\n".join(sections), nodes, aliases

    groups = [n for n in nodes if is_group_node(n)]
    media_nodes = [n for n in nodes if not is_group_node(n)]
    grouped_ids: set[str] = set()
    l0_lines: list[str] = []

    if media_nodes:
        min_x = int(min(n.position_x for n in media_nodes))
        min_y = int(min(n.position_y for n in media_nodes))
        max_x = int(max(n.position_x + (n.width or 272) for n in media_nodes))
        max_y = int(max(n.position_y + (n.height or 255) for n in media_nodes))
        vp_str = ""
        if viewport_rect:
            vx0 = int(viewport_rect.get("x", 0))
            vx1 = int(viewport_rect.get("x", 0) + viewport_rect.get("w", 1200))
            vy0 = int(viewport_rect.get("y", 0))
            vy1 = int(viewport_rect.get("y", 0) + viewport_rect.get("h", 800))
            vp_str = f"；发起人当前视野矩形: x=[{vx0}, {vx1}], y=[{vy0}, {vy1}]"
        l0_lines.append(
            f"画布共 {len(media_nodes)} 个节点、{len(groups)} 个分组，"
            f"整体范围 x=[{min_x},{max_x}] y=[{min_y},{max_y}]{vp_str}"
        )

    node_to_group_label: dict[str, str] = {}
    for g in groups:
        g_alias = aliases.alias_of(g.id)
        mids = [m for m in list(dict(g.config or {}).get("member_node_ids") or []) if m in by_id]
        grouped_ids.update(mids)
        for mid in mids:
            node_to_group_label[mid] = f"{g_alias}「{g.title or '组'}」"
        gw = int(g.width or 560)
        gh = int(g.height or 340)
        l0_lines.append(
            f"- 分组 {g_alias}「{g.title or '新建组'}」(色:{(g.config or {}).get('group_color', 'slate')}, "
            f"位置:({int(g.position_x)},{int(g.position_y)}) {gw}x{gh}, 含 {len(mids)} 个节点)"
        )
    ungrouped_count = sum(1 for n in media_nodes if n.id not in grouped_ids)
    if groups and ungrouped_count:
        l0_lines.append(f"- 另有 {ungrouped_count} 个未分组游离节点")
    sections.append("【画布 L0 空间概览】\n" + "\n".join(l0_lines))

    sel_set = set(selected_node_ids)
    touch_set = set(touched_node_ids or [])
    active_set = set(active_node_ids or set())
    lower_focus = (focus_text or "").lower()

    seed_ids: set[str] = set(sel_set | touch_set)
    for n in media_nodes:
        al = aliases.alias_of(n.id)
        t_clean = (n.title or "").strip().lower()
        if al in lower_focus or n.id.lower() in lower_focus:
            seed_ids.add(n.id)
        elif t_clean and len(t_clean) >= 2 and t_clean not in DEFAULT_GENERIC_TITLES and t_clean in lower_focus:
            seed_ids.add(n.id)

    focus_ids: set[str] = set(seed_ids)
    for e in edges:
        if e.source_node_id in seed_ids or e.target_node_id in seed_ids:
            focus_ids.add(e.source_node_id)
            focus_ids.add(e.target_node_id)

    # Bounding-box intersection check for viewport inclusion
    if viewport_rect and len(focus_ids) < L1_MAX_FOCUS_NODES:
        vx1 = float(viewport_rect.get("x", -1e9))
        vy1 = float(viewport_rect.get("y", -1e9))
        vx2 = vx1 + float(viewport_rect.get("w", 1400))
        vy2 = vy1 + float(viewport_rect.get("h", 900))
        for n in media_nodes:
            nx1, ny1 = float(n.position_x), float(n.position_y)
            nx2, ny2 = nx1 + float(n.width or 272), ny1 + float(n.height or 255)
            if nx2 >= vx1 and nx1 <= vx2 and ny2 >= vy1 and ny1 <= vy2:
                focus_ids.add(n.id)
                if len(focus_ids) >= L1_MAX_FOCUS_NODES:
                    break

    if len(media_nodes) <= 18:
        focus_ids = {n.id for n in media_nodes}
    elif len(focus_ids) < 8:
        recent = sorted(
            media_nodes, key=lambda item: _to_utc_ts(item.updated_at or item.created_at), reverse=True
        )
        for n in recent:
            focus_ids.add(n.id)
            if len(focus_ids) >= min(12, len(media_nodes)):
                break

    if len(focus_ids) > L1_MAX_FOCUS_NODES:
        ordered = sorted(
            [by_id[fid] for fid in focus_ids if fid in by_id and not is_group_node(by_id[fid])],
            key=lambda n: (
                0 if n.id in sel_set else 1,
                0 if n.id in touch_set else 1,
                -_to_utc_ts(n.updated_at or n.created_at),
            ),
        )
        focus_ids = {n.id for n in ordered[:L1_MAX_FOCUS_NODES]}

    comments = list((canvas.settings or {}).get("comments") or []) if canvas is not None else []
    open_comments_by_node: dict[str, list[str]] = {}
    for c in comments:
        if not isinstance(c, dict) or c.get("resolved"):
            continue
        safe_cid = _escape_memory_guidance_tags(str(c.get("id") or "")[:48])
        safe_ctxt = _escape_memory_guidance_tags(
            re.sub(r"\s+", " ", str(c.get("text") or "").strip())[:80]
        )
        txt = f"[{safe_cid}] {safe_ctxt}"
        if c.get("node_id"):
            open_comments_by_node.setdefault(str(c["node_id"]), []).append(txt)

    l1_lines: list[str] = []
    bg_count = 0
    for n in media_nodes:
        if n.id not in focus_ids:
            bg_count += 1
            continue
        out = dict(n.output or {})
        cfg = dict(n.config or {})
        al = aliases.alias_of(n.id)
        tags: list[str] = []
        if n.id in sel_set:
            tags.append("已选中")
        if n.id in touch_set:
            tags.append("本轮操作")
        if cfg.get("locked"):
            tags.append("已锁定")
        if n.id in active_set:
            tags.append("用户正在编辑")
        if n.id in node_to_group_label:
            tags.append(f"组:{node_to_group_label[n.id]}")
        tag_str = f" [{'·'.join(tags)}]" if tags else ""

        cfg_params = dict(cfg.get("params") or {})
        spec_bits: list[str] = []
        cfg_model_v = str(out.get("model_id") or cfg.get("model") or "").strip()
        if cfg_model_v and n.node_type in ("image", "video", "audio"):
            spec_bits.append(cfg_model_v.split(":", 1)[-1])
        ratio_v = out.get("ratio") or cfg_params.get("ratio") or cfg_params.get("aspect_ratio")
        if ratio_v and n.node_type in ("image", "video"):
            spec_bits.append(str(ratio_v))
        dur_v = out.get("duration") or cfg_params.get("duration")
        if dur_v and n.node_type in ("video", "audio"):
            spec_bits.append(f"{dur_v}s")
        if out.get("is_draft") or cfg_params.get("is_draft"):
            spec_bits.append("480p草稿")
        else:
            res_v = out.get("resolution") or cfg_params.get("resolution") or cfg_params.get("size")
            if res_v and n.node_type in ("image", "video"):
                spec_bits.append(str(res_v))
        if n.node_type == "video":
            vmode = str(cfg_params.get("video_mode") or "").strip()
            has_ff = bool(cfg_params.get("first_frame_url") or cfg_params.get("first_frame"))
            has_lf = bool(cfg_params.get("last_frame_url") or cfg_params.get("last_frame"))
            if vmode == "first_last" or has_ff or has_lf:
                frame_notes = []
                if has_ff:
                    frame_notes.append("首帧已设")
                if has_lf:
                    frame_notes.append("尾帧已设")
                spec_bits.append(
                    f"首尾帧({'+'.join(frame_notes)})" if frame_notes else "首尾帧模式"
                )
            elif vmode in ("edit", "extend"):
                spec_bits.append(f"模式:{vmode}")
            ref_imgs_cfg = cfg_params.get("reference_images")
            if isinstance(ref_imgs_cfg, list) and ref_imgs_cfg:
                spec_bits.append(f"参考图x{len(ref_imgs_cfg)}")
            if cfg_params.get("generate_audio") is False:
                spec_bits.append("静音")
        elif n.node_type == "image":
            ref_imgs_cfg = cfg_params.get("reference_images")
            if isinstance(ref_imgs_cfg, list) and ref_imgs_cfg:
                spec_bits.append(f"参考图x{len(ref_imgs_cfg)}")
        spec_str = f", 规格:{'/'.join(spec_bits)}" if spec_bits else ""

        err_prefix = ""
        if n.status == "failed" and out.get("error"):
            err_prefix = f"失败原因:{str(out['error']).replace(chr(10), ' ')[:140]} | "

        raw_cfg_prompt = str(cfg.get("prompt") or "").replace("\n", " ").strip()
        prompt_preview = ""
        if raw_cfg_prompt:
            p_cap = 600 if n.id in sel_set else 160
            clipped_p = (
                f"{raw_cfg_prompt[:p_cap]}…(共{len(raw_cfg_prompt)}字，直接执行时可省略 prompt 沿用完整原词)"
                if len(raw_cfg_prompt) > p_cap
                else raw_cfg_prompt
            )
            prompt_preview = f"已填提示词: {clipped_p}"

        desc = (
            str(out.get("media_caption") or "").replace("\n", " ").strip()[:200]
            or str(out.get("text") or "").replace("\n", " ").strip()[:200]
            or (n.summary or "").strip()
            or prompt_preview
            or "(空)"
        )
        cmt_note = ""
        if n.id in open_comments_by_node:
            cmt_note = " | 批注: " + "; ".join(open_comments_by_node[n.id][:2])
        w = int(n.width or 280)
        h = int(n.height or 260)
        px_i = int(n.position_x)
        py_i = int(n.position_y)
        l1_lines.append(
            f"- {al}{tag_str} ({n.node_type}, 状态:{n.status}, v{n.version}{spec_str}, "
            f"坐标:({px_i},{py_i}) {w}x{h}) 「{n.title or '未命名'}」: {err_prefix}{desc}{cmt_note}"
        )

    sections.append("【画布 L1 焦点节点详情（画布实时状态一律以本区为准）】\n" + "\n".join(l1_lines))

    focus_edges = [
        e
        for e in edges
        if (e.source_node_id in focus_ids or e.target_node_id in focus_ids)
        and e.source_node_id in by_id
        and e.target_node_id in by_id
    ]
    if focus_edges:
        e_lines = [
            f"- {aliases.alias_of(e.source_node_id)}「{by_id[e.source_node_id].title}」"
            f"{'' if e.source_node_id in focus_ids else '(背景)'} -> "
            f"{aliases.alias_of(e.target_node_id)}「{by_id[e.target_node_id].title}」"
            f"{'' if e.target_node_id in focus_ids else '(背景)'}"
            for e in focus_edges[:36]
        ]
        sections.append("焦点连线拓扑:\n" + "\n".join(e_lines))

    unresolved_comments_block = _render_unresolved_comments_block(
        comments, by_id=by_id, aliases=aliases
    )
    if unresolved_comments_block:
        sections.append(unresolved_comments_block)

    if bg_count > 0:
        sections.append(
            f"（另有 {bg_count} 个远端背景节点未展开，如需检索请调用 search_workspace('nodes', query=...)）"
        )

    return "\n\n".join(sections), nodes, aliases


build_canvas_blackboard = build_canvas_blackboard_and_diff
