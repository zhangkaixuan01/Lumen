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
import contextlib
import json
import logging
import math
import re
import sys
from collections import Counter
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
from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry, compute_node_alias, is_group_node
from app.agents.perception import DEFAULT_GENERIC_TITLES
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT
from app.core.config import Settings, get_settings
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.pricing import estimate_tokens_from_text
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun
from app.models.thread import Message
from app.providers import ModelRegistry
from app.services.usage_audit import audit_scope, begin_audit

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
MIN_PROJECT_MEMORY_RESERVE_TOKENS = 1_200

_SINGLE_OBS_OMIT_MARKER = "\n\n[... 中间内容已省略，可通过 inspect(offset=...) 或精确检索查看 ...]\n\n"
_OLD_OBS_PRUNE_MARKER = "\n\n[... tool result middle pruned ...]\n\n"
_OFFLOADED_IMAGE_PLACEHOLDER = "[较早审阅过的参考画面已归档省流，如需复看原图可调用 inspect(detail='image')]"

COMPACTION_INSTRUCTION = (
    "请作为影视与视觉创作总监的会话上下文交接整理器，基于上方对话历史（以及如有的早期会话压缩归档摘要），"
    "将已发生的创作决策与画布演进合并提炼为一份高保真结构化中文交接摘要。\n"
    "硬性规则：\n"
    "1. 严禁调用任何工具，零工具调用，仅输出纯文本摘要。\n"
    "2. 仅输出 `<compacted-summary>...</compacted-summary>` 标签包裹的正文，不加任何前后缀或寒暄。\n"
    "3. 严格按以下 5 个固定二级标题组织简洁中文要点列表（某节无内容写 `- 暂无`）：\n"
    "## 全片创作规格与视觉圣经\n"
    "## 角色/资产定妆锚点与节点映射\n"
    "## 分镜进度与当前画布拓扑\n"
    "## 已否决方向与审美避坑记录（严禁重犯）\n"
    "## 待办下一步\n"
    "4. 合并先前 `<compacted-summary>` 或早期归档摘要时，完整保留仍然成立的视觉规格、角色定妆映射、"
    "关键节点标题/ID与用户明确否决过的审美雷区，剔除已被推翻的中间临时状态，总长不超过 1800 字。"
)

_PIN_COLOR_SYNONYMS: dict[str, str] = {
    "emerald": "emerald",
    "green": "emerald",
    "绿": "emerald",
    "绿色": "emerald",
    "已确认": "emerald",
    "通过": "emerald",
    "amber": "amber",
    "yellow": "amber",
    "orange": "amber",
    "黄": "amber",
    "黄色": "amber",
    "橙": "amber",
    "橙色": "amber",
    "待确认": "amber",
    "待定": "amber",
    "blue": "blue",
    "cyan": "blue",
    "蓝": "blue",
    "蓝色": "blue",
    "青": "blue",
    "青色": "blue",
    "参考": "blue",
    "候选": "blue",
    "purple": "purple",
    "violet": "purple",
    "magenta": "purple",
    "紫": "purple",
    "紫色": "purple",
    "精选": "purple",
    "重点参考": "purple",
    "rose": "rose",
    "red": "rose",
    "pink": "rose",
    "红": "rose",
    "红色": "rose",
    "粉": "rose",
    "粉色": "rose",
    "需修改": "rose",
    "待修改": "rose",
    "待返工": "rose",
    "作废": "rose",
    "slate": "slate",
    "gray": "slate",
    "grey": "slate",
    "灰": "slate",
    "灰色": "slate",
    "标记": "slate",
}

_PIN_REVIEW_LABELS: dict[str, str] = {
    "emerald": "已确认(emerald)",
    "amber": "待确认(amber)",
    "blue": "参考(blue)",
    "purple": "精选(purple)",
    "violet": "精选(violet)",
    "rose": "需修改(rose)",
    "slate": "标记(slate)",
}

_EDGE_SLOT_BADGES: dict[str, str] = {
    "first_frame": "首帧",
    "first": "首帧",
    "start_frame": "首帧",
    "首帧": "首帧",
    "last_frame": "尾帧",
    "last": "尾帧",
    "end_frame": "尾帧",
    "尾帧": "尾帧",
    "reference": "参考",
    "reference_image": "参考",
    "ref": "参考",
    "参考": "参考",
    "audio_drive": "音驱",
    "reference_audio": "音驱",
    "音驱": "音驱",
    "video_ref": "视频参考",
    "reference_video": "视频参考",
    "视频参考": "视频参考",
}


def normalize_pin_color(raw: str | None) -> str:
    clean = str(raw or "").strip().lower()
    if not clean:
        return ""
    return _PIN_COLOR_SYNONYMS.get(clean, clean)


def extract_node_pin_colors(cfg: dict[str, Any] | None) -> list[str]:
    if not isinstance(cfg, dict):
        return []
    out: list[str] = []
    raw_list = cfg.get("pin_colors")
    if isinstance(raw_list, (list, tuple)):
        for item in raw_list:
            norm = normalize_pin_color(str(item or ""))
            if norm and norm not in out:
                out.append(norm)
    single = normalize_pin_color(str(cfg.get("pin_color") or ""))
    if single and single not in out:
        out.append(single)
    return out


def format_edge_slot_badge(slot: str | None) -> str:
    clean = str(slot or "").strip()
    if not clean:
        return ""
    mapped = _EDGE_SLOT_BADGES.get(clean.lower(), _EDGE_SLOT_BADGES.get(clean, clean))
    return f"[{mapped}]"

_SUMMARY_TAG_RE = re.compile(r"<compacted-summary>([\s\S]*?)</compacted-summary>", re.IGNORECASE)
_ZONE1_TOKEN_CACHE: tuple[int, int] | None = None

_BG_PRECOMPACT_TASKS: set[asyncio.Task[None]] = set()
_BG_IN_FLIGHT_THREADS: set[str] = set()


def get_zone1_token_estimates() -> tuple[int, int]:
    """Return cached `(system_tokens, tools_tokens)` for Zone 1 (`CANVAS_AGENT_SYSTEM_PROMPT` + 13 tools)."""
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
            instructions=CANVAS_AGENT_SYSTEM_PROMPT,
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
        or "doubao-seed-evolving" in raw
        or "seed-evolving" in raw
        or "minimax-m4" in raw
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


MAX_ZONE4_ANCHOR_OVERHEAD_TOKENS = 16_000


def clamp_anchor_input_tokens(
    anchor_input_tokens: int,
    anchor_zone23_tokens: int,
    *,
    sys_tokens: int | None = None,
    tools_tokens: int | None = None,
) -> int:
    """Clamp transient Zone-5 image/tool-observation token spikes before persisting `anchor_input_tokens`."""
    raw_anchor = int(anchor_input_tokens or 0)
    if raw_anchor <= 0:
        return 0
    if sys_tokens is None or tools_tokens is None:
        s_tok, t_tok = get_zone1_token_estimates()
        sys_tokens = s_tok if sys_tokens is None else sys_tokens
        tools_tokens = t_tok if tools_tokens is None else tools_tokens
    z23 = max(0, int(anchor_zone23_tokens or 0))
    # Preserve Zone 1 + realistic Zone 4 blackboard overhead + up to 1.5x tokenizer variance on Zone 2/3,
    # stripping out transient single-run Zone 5 image/tool-return spikes that are discarded after the run.
    max_plausible = (
        sys_tokens
        + tools_tokens
        + MAX_ZONE4_ANCHOR_OVERHEAD_TOKENS
        + max(z23, int(z23 * 1.5))
    )
    return min(raw_anchor, max_plausible)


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


def _clamp_persisted_summary_anchor(entry: dict[str, Any]) -> dict[str, Any]:
    """Clamp transient Zone-5 spikes on `anchor_input_tokens` / `last_input_tokens` before committing."""
    if not isinstance(entry, dict):
        return entry
    orig_anchor = int(entry.get("anchor_input_tokens") or 0)
    if orig_anchor <= 0:
        return entry
    raw_az23 = entry.get("anchor_zone23_tokens")
    anchor_z23 = int(raw_az23 if raw_az23 is not None else (entry.get("last_tokens") or 0))
    clamped_anchor = clamp_anchor_input_tokens(orig_anchor, anchor_z23)
    if clamped_anchor >= orig_anchor:
        return entry
    next_entry = {**entry, "anchor_input_tokens": clamped_anchor}
    last_z23 = int(next_entry.get("last_tokens") or anchor_z23)
    reproj, _, _ = project_thread_context_tokens(last_z23, next_entry, has_messages=True)
    if int(next_entry.get("last_input_tokens") or 0) > reproj:
        next_entry["last_input_tokens"] = reproj
    return next_entry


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
        return _clamp_persisted_summary_anchor(updater({}))
    c_settings = dict(fresh_canvas.settings or {})
    smap = dict(c_settings.get("thread_summaries") or {})
    cur_entry = dict(smap.get(thread_id) or {})
    next_entry = _clamp_persisted_summary_anchor(updater(cur_entry))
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


_SHORT_ALIAS_CHECK_RE = re.compile(r"^[ng][0-9][0-9a-z]{3,7}$")


def _history_node_alias(nid: str, group_ids: set[str] | None = None) -> str:
    clean = str(nid or "").strip()
    if not clean:
        return ""
    if _SHORT_ALIAS_CHECK_RE.match(clean):
        return clean
    return compute_node_alias(clean, is_group=bool(group_ids and clean in group_ids))


async def _load_canvas_node_title_map(
    db: AsyncSession | None,
    canvas_id: str | None,
) -> tuple[dict[str, str], set[str]]:
    if db is None or not canvas_id:
        return {}, set()
    try:
        rows = (
            await db.execute(
                select(
                    CanvasNode.id,
                    CanvasNode.node_type,
                    CanvasNode.title,
                    CanvasNode.config,
                ).where(CanvasNode.canvas_id == canvas_id)
            )
        ).all()
        titles: dict[str, str] = {}
        grp_ids: set[str] = set()
        for nid, ntype, ntitle, ncfg in rows:
            is_grp = ntype == "group" or bool(dict(ncfg or {}).get("is_group"))
            if is_grp:
                grp_ids.add(nid)
            t = (ntitle or ("新建组" if is_grp else ntype) or "").strip()
            if t:
                titles[nid] = t
        return titles, grp_ids
    except Exception:
        return {}, set()


def _sanitize_style_pill_title(raw: Any) -> str:
    """Sanitize style pill title for history/steer lines (preserving `×` and `·` while blocking delimiter breakout)."""
    escaped = _escape_memory_guidance_tags(str(raw or ""))
    no_crlf = re.sub(r"[\r\n\t]+", " ", escaped)
    safe_delims = no_crlf.replace("「", "[").replace("」", "]").replace("|", "/")
    return re.sub(r"\s+", " ", safe_delims).strip()[:120]


def _format_user_history_message(
    msg: Message,
    node_titles: dict[str, str] | None = None,
    *,
    group_ids: set[str] | None = None,
) -> str:
    """Render a past user turn cleanly; preserve referenced node titles/aliases & spatial annotation notes."""
    body = (msg.content or "").strip()
    meta = dict(msg.metadata_json or {})
    meta_titles = meta.get("selected_node_titles")
    persisted_titles: dict[str, str] = {}
    if isinstance(meta_titles, dict):
        for k, v in meta_titles.items():
            if k and v:
                persisted_titles[str(k)] = str(v).strip()
    live_titles: dict[str, str] = dict(node_titles or {})
    raw_meta_grps = meta.get("selected_group_ids")
    eff_grp_ids: set[str] | None = (
        {str(x).strip() for x in raw_meta_grps if str(x or "").strip()}
        if isinstance(raw_meta_grps, list)
        else group_ids
    )

    notes: list[str] = []
    sel = [str(s).strip() for s in list(meta.get("selected_node_ids") or []) if str(s).strip()]
    if sel:
        sel_refs: list[str] = []
        for idx, sid in enumerate(sel[:10]):
            t_str = persisted_titles.get(sid, "").strip()
            if not t_str and isinstance(meta_titles, list) and idx < len(meta_titles):
                t_str = str(meta_titles[idx] or "").strip()
            if not t_str:
                t_str = live_titles.get(sid, "").strip()
            s_al = _history_node_alias(sid, eff_grp_ids)
            sel_refs.append(f"「{t_str}」({s_al})" if t_str else s_al)
        extra_n = f" 等共{len(sel)}个" if len(sel) > 10 else ""
        notes.append("当时选中节点: " + "、".join(sel_refs) + extra_n)

    anns = [
        a
        for a in list(meta.get("annotations") or meta.get("spatial_annotations") or [])[:6]
        if isinstance(a, dict)
    ]
    if anns:
        ann_refs: list[str] = []
        for a in anns:
            akind = str(a.get("kind") or "").strip().lower()
            snid = str(a.get("source_node_id") or "").strip()
            stitle = (
                str(a.get("source_node_title") or "").strip()
                or (persisted_titles.get(snid, "").strip() if snid else "")
                or (live_titles.get(snid, "").strip() if snid else "")
            )
            sal = _history_node_alias(snid, eff_grp_ids) if snid else ""
            anid = str(a.get("target_node_id") or a.get("node_id") or "").strip()
            atitle = (
                str(a.get("target_node_title") or "").strip()
                or (persisted_titles.get(anid, "").strip() if anid else "")
                or (live_titles.get(anid, "").strip() if anid else "")
            )
            if not atitle:
                raw_tt = a.get("target_node_titles")
                if isinstance(raw_tt, list) and raw_tt:
                    atitle = "、".join(str(x).strip() for x in raw_tt[:4] if str(x or "").strip())
            aal = _history_node_alias(anid, eff_grp_ids) if anid else ""
            anote = str(
                a.get("note") or a.get("comment") or a.get("label") or a.get("text") or ""
            ).strip()
            if atitle and aal:
                target_part = f"「{atitle}」({aal})"
            elif atitle:
                target_part = f"「{atitle}」"
            else:
                target_part = aal or "画布区域"
            if akind == "arrow" or snid or stitle:
                if stitle and atitle:
                    if sal and aal:
                        arrow_part = f"「{stitle}」→「{atitle}」({sal}→{aal})"
                    elif sal:
                        arrow_part = f"「{stitle}」→「{atitle}」({sal})"
                    elif aal:
                        arrow_part = f"「{stitle}」→「{atitle}」({aal})"
                    else:
                        arrow_part = f"「{stitle}」→「{atitle}」"
                else:
                    if stitle and sal:
                        src_part = f"「{stitle}」({sal})"
                    elif stitle:
                        src_part = f"「{stitle}」"
                    else:
                        src_part = sal or "起点空白处"
                    arrow_part = f"{src_part}→{target_part}"
                ann_refs.append(f"{arrow_part}: {anote[:100]}" if anote else arrow_part)
            else:
                ann_refs.append(f"{target_part}: {anote[:100]}" if anote else target_part)
        notes.append("当时圈选标注: " + "；".join(ann_refs))

    raw_cids = [
        _escape_memory_guidance_tags(str(cid).strip())
        for cid in list(meta.get("comment_ids") or [])[:20]
        if str(cid or "").strip()
    ]
    if raw_cids:
        notes.append("指派审片批注ID: " + "、".join(raw_cids))

    raw_style_titles = [
        clean_st
        for st in list(meta.get("style_titles") or [])[:3]
        if (clean_st := _sanitize_style_pill_title(st))
    ]
    if not raw_style_titles and meta.get("style_card_ids"):
        from app.agents.knowledge.catalog import get_builtin_style_card

        for raw_sid in list(meta.get("style_card_ids") or [])[:3]:
            clean_sid = _sanitize_style_pill_title(raw_sid)
            if not clean_sid:
                continue
            builtin_sc = get_builtin_style_card(clean_sid)
            if builtin_sc is not None:
                resolved_lbl = _sanitize_style_pill_title(builtin_sc.title) or clean_sid
            elif clean_sid.lower().startswith("stl_") or "stl_" in clean_sid.lower():
                resolved_lbl = "已选自定义风格卡"
            else:
                resolved_lbl = clean_sid
            if resolved_lbl and resolved_lbl not in raw_style_titles:
                raw_style_titles.append(resolved_lbl)
    if raw_style_titles:
        notes.append("当时选用参考风格: " + "、".join(f"「{t}」" for t in raw_style_titles))

    raw_pa = meta.get("point_anchor")
    if isinstance(raw_pa, dict) and ("x" in raw_pa or "cx" in raw_pa):
        try:
            px = int(float(raw_pa.get("x", raw_pa.get("cx", 0))))
            py = int(float(raw_pa.get("y", raw_pa.get("cy", 0))))
            notes.append(f"指定画布锚点: ({px},{py})")
        except (TypeError, ValueError):
            pass

    atts = list(msg.attachments or [])
    if atts:
        att_names: list[str] = []
        for a in atts[:4]:
            if not isinstance(a, dict):
                continue
            aname = str(a.get("name") or a.get("title") or "图片附件")
            anid = str(a.get("node_id") or "").strip()
            aal = _history_node_alias(anid, eff_grp_ids) if anid else ""
            att_names.append(f"{aname}({aal})" if aal else aname)
        if att_names:
            notes.append("附带图片/文件(已降级为引用): " + "、".join(att_names))
    if notes:
        return f"{body}\n（{'；'.join(notes)}）" if body else f"（{'；'.join(notes)}）"
    return body


def _has_renderable_history_content(msg: Message) -> bool:
    """Return True if a user/assistant message has text OR attachments, annotations, selection, or action log."""
    if (msg.content or "").strip():
        return True
    if msg.sender_role == "user":
        if list(msg.attachments or []):
            return True
        meta = dict(msg.metadata_json or {})
        return bool(
            meta.get("selected_node_ids")
            or meta.get("annotations")
            or meta.get("spatial_annotations")
            or meta.get("comment_ids")
            or any(
                _sanitize_style_pill_title(x)
                for x in [
                    *(meta.get("style_titles") or [])[:3],
                    *(meta.get("style_card_ids") or [])[:3],
                ]
            )
            or meta.get("point_anchor")
        )
    return bool(_format_folded_assistant_message(msg).strip())


_PROTECTED_SUMMARY_HEADING_RE = re.compile(
    r"^##\s*(?:全片创作规格|视觉圣经|制片圣经|production\s*bible|已确认风格|角色|资产定妆|已否决方向|审美避坑|已解决与避坑)",
    re.IGNORECASE,
)


def _extract_protected_summary_sections(prev_summary: str, *, max_chars: int = 2800) -> tuple[str, str]:
    """Split `prev_summary` into `(protected_anchors, remainder)` so fallback compaction keeps anchors."""
    clean = (prev_summary or "").strip()
    if not clean:
        return "", ""
    lines = clean.splitlines()
    protected_lines: list[str] = []
    other_lines: list[str] = []
    in_protected = False
    has_headings = any(ln.strip().startswith("##") for ln in lines)
    if has_headings:
        for ln in lines:
            s = ln.strip()
            if s.startswith("##"):
                in_protected = bool(_PROTECTED_SUMMARY_HEADING_RE.match(s))
            if in_protected:
                protected_lines.append(ln)
            else:
                other_lines.append(ln)
    else:
        for ln in lines:
            s = ln.strip()
            if any(
                kw in s.lower()
                for kw in (
                    "制片圣经",
                    "production_bible",
                    "production bible",
                    "角色定妆",
                    "角色锚点",
                    "视觉圣经",
                    "审美禁区",
                )
            ):
                protected_lines.append(ln)
            else:
                other_lines.append(ln)

    prot_text = "\n".join(protected_lines).strip()
    if len(prot_text) > max_chars:
        prot_text = prot_text[:max_chars].rstrip()
    return prot_text, "\n".join(other_lines).strip()


def _deterministic_compact(prev_summary: str, msgs: list[Message]) -> str:
    """Deterministic fallback compaction that pins Production Bible & character anchors while keeping newest turns."""
    max_total = 6000
    protected_head, prev_rest = _extract_protected_summary_sections(prev_summary, max_chars=2800)

    tail_lines: list[str] = []
    if prev_rest:
        tail_lines.extend(ln for ln in prev_rest.splitlines() if ln.strip())
    for m in msgs:
        tag = "用户" if m.sender_role == "user" else "助手"
        rendered = (
            _format_user_history_message(m)
            if m.sender_role == "user"
            else _format_folded_assistant_message(m)
        )
        snippet = re.sub(r"\s+", " ", rendered.strip())[:160]
        if snippet:
            tail_lines.append(f"- [{tag}] {snippet}")

    if not protected_head:
        joined = "\n".join(tail_lines)
        return joined[-max_total:] if len(joined) > max_total else joined

    sep = "\n" if tail_lines else ""
    rem_budget = max(0, max_total - len(protected_head) - len(sep))
    kept_tail_rev: list[str] = []
    used = 0
    for ln in reversed(tail_lines):
        add_len = len(ln) + (1 if kept_tail_rev else 0)
        if used + add_len > rem_budget:
            if not kept_tail_rev and rem_budget > 0:
                kept_tail_rev.append(ln[-rem_budget:])
            break
        kept_tail_rev.append(ln)
        used += add_len
    kept_tail_rev.reverse()
    if kept_tail_rev:
        return f"{protected_head}\n" + "\n".join(kept_tail_rev)
    return protected_head[:max_total]


def _build_zone23_model_messages(
    summary_text: str,
    active_msgs: Sequence[Message],
    *,
    node_titles: dict[str, str] | None = None,
    group_ids: set[str] | None = None,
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
            txt = _format_user_history_message(m, node_titles=node_titles, group_ids=group_ids)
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
    node_titles: dict[str, str] | None = None,
    group_ids: set[str] | None = None,
) -> str:
    """Cache-reusing compaction: replays exact Zone 1 (`CANVAS_AGENT_SYSTEM_PROMPT` + 12 tools) + Zone 2 + Zone 3
    history and appends `COMPACTION_INSTRUCTION` as the final user turn (~99% DeepSeek KV prefix cache hit!).
    """
    if override_model is None and models is None:
        return _deterministic_compact(prev_summary, msgs)
    try:
        from app.agents.canvas_agent import build_unified_canvas_agent
        from app.agents.deps import AgentDeps

        eff_models = models or ModelRegistry(get_settings())
        target_spec = model_spec or "deepseek:deepseek-flash"
        try:
            resolved_prov_obj, comp_mid = eff_models.resolve_agent_llm(target_spec)
            comp_prov = str(getattr(resolved_prov_obj, "provider_name", None) or "deepseek")
        except Exception:
            comp_prov, comp_mid = (
                target_spec.split(":", 1) if ":" in target_spec else ("deepseek", target_spec)
            )
        comp_prov = comp_prov.strip().lower()
        if override_model is None:
            if comp_prov == "deepseek":
                has_comp_key = bool(eff_models.settings.deepseek_api_key)
            elif comp_prov == "volcengine":
                has_comp_key = bool(eff_models.settings.volcengine_ark_api_key)
            elif comp_prov == "dashscope":
                has_comp_key = bool(eff_models.settings.dashscope_api_key)
            elif comp_prov == "minimax":
                has_comp_key = bool(eff_models.settings.minimax_api_key)
            elif comp_prov == "openai":
                has_comp_key = bool(eff_models.settings.openai_api_key)
            else:
                has_comp_key = False
            if not has_comp_key:
                return _deterministic_compact(prev_summary, msgs)
        summarizer = build_unified_canvas_agent(
            eff_models,
            model_spec=target_spec,
            thinking_effort="none",
            user_cache_key=user_cache_key,
            override_model=override_model,
        )
        comp_history = _build_zone23_model_messages(
            prev_summary, msgs, node_titles=node_titles, group_ids=group_ids
        )
        comp_settings: dict[str, Any] = {
            "tool_choice": "none",
            "max_tokens": 8192,
        }
        if comp_prov == "deepseek":
            comp_settings["openai_reasoning_effort"] = "none"
            if user_cache_key:
                comp_settings["openai_user"] = user_cache_key[:128]
        elif comp_prov == "volcengine":
            comp_settings["extra_body"] = {"thinking": {"type": "disabled"}}
        elif comp_prov == "dashscope":
            comp_settings["extra_body"] = {"enable_thinking": False}
        dummy_deps = AgentDeps(
            canvas_id="",
            db=None,  # type: ignore[arg-type]
            models=eff_models,
            storage=None,  # type: ignore[arg-type]
            allow_sandbox=True,
        )
        audit_h = await begin_audit(
            category="text_gen",
            provider=comp_prov,
            model_id=comp_mid,
            action="thread_compact",
            input_summary=f"压缩会话上下文 ({len(msgs)} 条消息)",
            input_payload={"message_count": len(msgs), "has_prev_summary": bool(prev_summary)},
            params={"max_tokens": 8192, "thinking_effort": "none"},
        )
        audit_status = "failed"
        audit_error: BaseException | None = None
        comp_usage: dict[str, Any] | None = None
        comp_req_id: str | None = None
        out_summary: str | None = None
        out_payload: dict[str, Any] | None = None
        hit_length = False
        extracted = ""
        try:
            res = await summarizer.run(
                COMPACTION_INSTRUCTION,
                deps=dummy_deps,
                message_history=comp_history or None,
                model_settings=comp_settings,  # type: ignore[arg-type]
                usage_limits=UsageLimits(request_limit=1, tool_calls_limit=0),
            )
            raw_comp_usage = getattr(res, "usage", None)
            comp_usage_obj = (
                raw_comp_usage
                if hasattr(raw_comp_usage, "input_tokens")
                else (raw_comp_usage() if callable(raw_comp_usage) else raw_comp_usage)
            )
            comp_u_det = getattr(comp_usage_obj, "details", None)
            raw_comp_reason = getattr(comp_usage_obj, "output_reasoning_tokens", None)
            if not raw_comp_reason and isinstance(comp_u_det, dict):
                raw_comp_reason = comp_u_det.get("reasoning_tokens")
            comp_reason_tok = int(raw_comp_reason or 0)
            comp_usage = {
                "input_tokens": int(getattr(comp_usage_obj, "input_tokens", 0) or 0),
                "cache_read_tokens": int(getattr(comp_usage_obj, "cache_read_tokens", 0) or 0),
                "output_tokens": int(getattr(comp_usage_obj, "output_tokens", 0) or 0),
                "input_audio_tokens": int(getattr(comp_usage_obj, "input_audio_tokens", 0) or 0),
                "cache_audio_read_tokens": int(
                    getattr(comp_usage_obj, "cache_audio_read_tokens", 0) or 0
                ),
            }
            if comp_reason_tok > 0:
                comp_usage["reasoning_tokens"] = comp_reason_tok
            if isinstance(comp_u_det, dict) and comp_u_det:
                comp_usage["details"] = dict(comp_u_det)
            for nm in res.new_messages():
                if isinstance(nm, ModelResponse):
                    if getattr(nm, "provider_response_id", None):
                        comp_req_id = str(nm.provider_response_id)
                    if nm.finish_reason == "length":
                        hit_length = True
            extracted = (
                "" if hit_length else _extract_compacted_summary_text(str(res.output or ""))
            ) or ""
            audit_status = "success"
            out_summary = extracted[:500] if extracted else "fallback_deterministic"
            out_payload = {"truncated_by_length": hit_length, "summary_chars": len(extracted)}
        except BaseException as run_exc:
            audit_status = (
                "cancelled" if isinstance(run_exc, asyncio.CancelledError) else "failed"
            )
            audit_error = run_exc
            raise
        finally:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await audit_h.finish(
                    status=audit_status,
                    usage=comp_usage,
                    vendor_request_id=comp_req_id,
                    output_summary=out_summary,
                    output_payload=out_payload,
                    error=audit_error,
                )
        if hit_length or not extracted:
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


def _estimate_history_message_tokens(
    m: Message,
    *,
    node_titles: dict[str, str] | None = None,
    group_ids: set[str] | None = None,
) -> int:
    """Reuse persisted `metadata_json['estimated_tokens']` when available; otherwise compute once."""
    meta = m.metadata_json if isinstance(m.metadata_json, dict) else None
    if meta is not None:
        cached = meta.get("estimated_tokens")
        if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
            return cached
    txt = (
        _format_user_history_message(m, node_titles=node_titles, group_ids=group_ids)
        if m.sender_role == "user"
        else _format_folded_assistant_message(m)
    )
    return estimate_tokens_from_text(txt)


def _split_by_keep_recent_tokens(
    msgs: list[Message],
    keep_tokens: int = KEEP_RECENT_TOKENS,
    *,
    node_titles: dict[str, str] | None = None,
    group_ids: set[str] | None = None,
) -> tuple[list[Message], list[Message]]:
    """Keep the newest `keep_tokens` verbatim (never splitting inside the latest turn)."""
    if not msgs:
        return [], []
    acc = 0
    cut_idx = len(msgs)
    for idx in range(len(msgs) - 1, -1, -1):
        m = msgs[idx]
        t = _estimate_history_message_tokens(m, node_titles=node_titles, group_ids=group_ids)
        if acc + t > keep_tokens and cut_idx < len(msgs):
            break
        acc += t
        cut_idx = idx
    # Never orphan an `assistant` reply at the start of `kept` (would merge into archive summary ack!)
    while 0 < cut_idx < len(msgs) and msgs[cut_idx].sender_role == "assistant":
        cut_idx -= 1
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


def _build_bounded_thread_messages_stmt(
    thread_id: str,
    covered_until_ts: float,
    *,
    populate_existing: bool = True,
) -> Any:
    """Build SQL query for thread messages bounded by `covered_until_ts` (with 60s overlap buffer)."""
    stmt = select(Message).where(Message.thread_id == thread_id)
    if covered_until_ts > 0.0:
        cutoff_dt = datetime.fromtimestamp(max(0.0, covered_until_ts - 60.0), tz=UTC)
        stmt = stmt.where(Message.created_at >= cutoff_dt)
    stmt = stmt.order_by(Message.created_at.asc(), Message.id.asc())
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    return stmt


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
    preloaded_node_titles: dict[str, str] | None = None,
    preloaded_group_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Compress older turns into `canvas.settings['thread_summaries'][thread_id]`, keeping newest 32K verbatim."""
    spec = resolve_compact_spec(model_spec, settings=models.settings if models else None)
    eff_keep = keep_recent_tokens if keep_recent_tokens is not None else spec["keep_recent_tokens"]
    sys_tokens, tools_tokens = get_zone1_token_estimates()

    c_settings = dict(canvas.settings or {})
    entry = dict((c_settings.get("thread_summaries") or {}).get(thread_id) or {})
    prev_summary = str(entry.get("summary") or "")
    covered_until_id = str(entry.get("covered_until_id") or "")
    covered_until_ts = float(entry.get("covered_until_ts") or 0.0)

    all_msgs = list(
        (
            await db.scalars(
                _build_bounded_thread_messages_stmt(
                    thread_id, covered_until_ts, populate_existing=True
                )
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
        if not _has_renderable_history_content(m):
            continue
        valid_msgs.append(m)

    if preloaded_node_titles is not None:
        node_titles = dict(preloaded_node_titles)
        group_ids = set(preloaded_group_ids or set())
    else:
        node_titles, group_ids = (
            await _load_canvas_node_title_map(db, canvas.id) if valid_msgs else ({}, set())
        )
    active_msgs = _slice_after_covered(valid_msgs, covered_until_id, covered_until_ts)
    before_z23 = estimate_tokens_from_text(prev_summary) + sum(
        _estimate_history_message_tokens(m, node_titles=node_titles, group_ids=group_ids)
        for m in active_msgs
    )
    has_any_history = bool(valid_msgs or prev_summary or covered_until_id or covered_until_ts > 0.0)
    has_anchor = int(entry.get("anchor_input_tokens") or 0) > 0
    prev_proj, _, _ = project_thread_context_tokens(before_z23, entry, has_messages=has_any_history)

    if force and len(active_msgs) >= 4:
        target_keep = min(eff_keep, max(2000, before_z23 // 3))
        to_compact, kept = _split_by_keep_recent_tokens(
            active_msgs, target_keep, node_titles=node_titles, group_ids=group_ids
        )
    else:
        to_compact, kept = _split_by_keep_recent_tokens(
            active_msgs, eff_keep, node_titles=node_titles, group_ids=group_ids
        )

    if not to_compact:
        # Reset inflated anchor / `last_input_tokens` so we never spin on no-op compactions
        settled_proj = sys_tokens + tools_tokens + before_z23 if has_any_history else 0
        if int(entry.get("last_input_tokens") or 0) > settled_proj or has_anchor:
            entry = await _atomic_update_thread_summary(
                db,
                canvas,
                thread_id,
                lambda cur: {
                    **cur,
                    "last_tokens": before_z23,
                    "last_input_tokens": settled_proj,
                    "anchor_input_tokens": settled_proj if has_any_history else 0,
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

    # Release read-only PG tx before multi-second compaction LLM call (/compact & auto-compact).
    await release_readonly_tx(db)
    with audit_scope(canvas_id=canvas.id if canvas is not None else None, thread_id=thread_id):
        new_summary = await _llm_compact_messages(
            prev_summary,
            to_compact,
            models,
            model_spec=model_spec,
            user_cache_key=user_cache_key,
            override_model=override_model,
            node_titles=node_titles,
            group_ids=group_ids,
        )
    last_compacted = to_compact[-1]
    new_covered_id = last_compacted.id
    new_covered_ts = _to_utc_ts(last_compacted.created_at)
    after_z23 = estimate_tokens_from_text(new_summary) + sum(
        _estimate_history_message_tokens(m, node_titles=node_titles, group_ids=group_ids)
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
    elif has_any_history:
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
    node_titles: dict[str, str] | None = None,
    group_ids: set[str] | None = None,
    preloaded_node_titles: dict[str, str] | None = None,
    preloaded_group_ids: set[str] | None = None,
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

    c_settings = dict(canvas.settings or {}) if canvas is not None else {}
    summaries_map = dict(c_settings.get("thread_summaries") or {})
    entry = dict(summaries_map.get(thread_id) or {})

    summary_text = str(entry.get("summary") or "")
    covered_until_id = str(entry.get("covered_until_id") or "")
    covered_until_ts = float(entry.get("covered_until_ts") or 0.0)

    all_msgs = list(
        (
            await db.scalars(
                _build_bounded_thread_messages_stmt(
                    thread_id, covered_until_ts, populate_existing=True
                )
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
        if not _has_renderable_history_content(m):
            continue
        prior_msgs.append(m)

    has_preloaded = preloaded_node_titles is not None or node_titles is not None
    eff_titles: dict[str, str] = dict(
        preloaded_node_titles if preloaded_node_titles is not None else (node_titles or {})
    )
    eff_grp_ids: set[str] = set(
        preloaded_group_ids if preloaded_group_ids is not None else (group_ids or set())
    )
    if prior_msgs and not has_preloaded and canvas is not None:
        eff_titles, eff_grp_ids = await _load_canvas_node_title_map(db, canvas.id)

    has_any_history = bool(
        prior_msgs or summary_text or covered_until_id or covered_until_ts > 0.0
    )
    active_msgs = _slice_after_covered(prior_msgs, covered_until_id, covered_until_ts)
    est_zone23 = estimate_tokens_from_text(summary_text) + sum(
        _estimate_history_message_tokens(m, node_titles=eff_titles, group_ids=eff_grp_ids)
        for m in active_msgs
    )
    projected_tokens, _, _ = project_thread_context_tokens(
        est_zone23, entry, has_messages=has_any_history
    )
    to_compact_probe, _ = _split_by_keep_recent_tokens(
        active_msgs, eff_keep, node_titles=eff_titles, group_ids=eff_grp_ids
    )

    # 160K hard switch: swap in ready pre-compaction OR run synchronous compaction now
    if (
        canvas is not None
        and (est_zone23 >= eff_hard or projected_tokens >= eff_hard)
        and len(to_compact_probe) > 0
    ):
        pending_draft = dict(entry.get("pending_compaction") or {})
        draft_ts = float(pending_draft.get("covered_until_ts") or 0.0)
        need_sync_compact = True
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
                _estimate_history_message_tokens(
                    m, node_titles=eff_titles, group_ids=eff_grp_ids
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
                _estimate_history_message_tokens(
                    m, node_titles=eff_titles, group_ids=eff_grp_ids
                )
                for m in active_msgs
            )
            projected_tokens, _, _ = project_thread_context_tokens(
                est_zone23, entry, has_messages=has_any_history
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
            to_compact_post_swap, _ = _split_by_keep_recent_tokens(
                active_msgs, eff_keep, node_titles=eff_titles, group_ids=eff_grp_ids
            )
            need_sync_compact = bool(
                (est_zone23 >= eff_hard or projected_tokens >= eff_hard)
                and len(to_compact_post_swap) > 0
            )
        if need_sync_compact:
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
                preloaded_node_titles=eff_titles,
                preloaded_group_ids=eff_grp_ids,
            )
            entry = dict((canvas.settings or {}).get("thread_summaries", {}).get(thread_id) or {})
            summary_text = str(entry.get("summary") or "")
            covered_until_id = str(entry.get("covered_until_id") or "")
            covered_until_ts = float(entry.get("covered_until_ts") or 0.0)
            active_msgs = _slice_after_covered(prior_msgs, covered_until_id, covered_until_ts)
            est_zone23 = estimate_tokens_from_text(summary_text) + sum(
                _estimate_history_message_tokens(
                    m, node_titles=eff_titles, group_ids=eff_grp_ids
                )
                for m in active_msgs
            )
            projected_tokens, _, _ = project_thread_context_tokens(
                est_zone23, entry, has_messages=has_any_history
            )

    to_compact_after, _ = _split_by_keep_recent_tokens(
        active_msgs, eff_keep, node_titles=eff_titles, group_ids=eff_grp_ids
    )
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

    history = _build_zone23_model_messages(
        summary_text, active_msgs, node_titles=eff_titles, group_ids=eff_grp_ids
    )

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
            c_settings = dict(canvas.settings or {})
            entry = dict((c_settings.get("thread_summaries") or {}).get(thread_id) or {})
            prev_summary = str(entry.get("summary") or "")
            covered_id = str(entry.get("covered_until_id") or "")
            covered_ts = float(entry.get("covered_until_ts") or 0.0)
            all_msgs = list(
                (
                    await db.scalars(
                        _build_bounded_thread_messages_stmt(
                            thread_id, covered_ts, populate_existing=False
                        )
                    )
                ).all()
            )
            valid = [
                m
                for m in all_msgs
                if m.sender_role in ("user", "assistant") and _has_renderable_history_content(m)
            ]
            bg_titles, bg_grps = await _load_canvas_node_title_map(db, canvas.id)
            active = _slice_after_covered(valid, covered_id, covered_ts)
            to_compact, _ = _split_by_keep_recent_tokens(
                active, spec["keep_recent_tokens"], node_titles=bg_titles, group_ids=bg_grps
            )
            if not to_compact:
                return
            await release_readonly_tx(db)
            with audit_scope(canvas_id=canvas_id, thread_id=thread_id):
                draft_summary = await _llm_compact_messages(
                    prev_summary,
                    to_compact,
                    models,
                    model_spec=model_spec,
                    user_cache_key=user_cache_key,
                    node_titles=bg_titles,
                    group_ids=bg_grps,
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
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    if sb_mod is not None and sb_mod.eval_suppress_bg_precompact.get():
        return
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


_ANCHOR_REF_IMAGE_RE = re.compile(
    r"(?:\[角色定妆参考锚点\]|\[角色标准定妆参考锚点图\]|\[局部圈选高清放大图|"
    r"角色定妆参考锚点|角色标准定妆参考锚点图|视觉参考锚点|风格参考锚点|"
    r"\[style[\s_-]*anchor\]|\[character[\s_-]*anchor\]|\[reference[\s_-]*anchor\])",
    re.IGNORECASE,
)


def _extract_part_text_context(req: ModelRequest, part: UserPromptPart | ToolReturnPart) -> str:
    snippets: list[str] = []
    if isinstance(part, ToolReturnPart) and getattr(part, "tool_name", None):
        snippets.append(str(part.tool_name))
    c = part.content
    if isinstance(c, str):
        snippets.append(c)
    elif isinstance(c, Sequence) and not isinstance(c, (str, bytes, bytearray)):
        for sub in c:
            if isinstance(sub, str):
                snippets.append(sub)
    for sibling in req.parts:
        if sibling is part:
            continue
        sc = getattr(sibling, "content", None)
        if isinstance(sc, str):
            snippets.append(sc)
        elif isinstance(sc, Sequence) and not isinstance(sc, (str, bytes, bytearray)):
            for sub in sc:
                if isinstance(sub, str):
                    snippets.append(sub)
    return "\n".join(snippets)


def _build_explicit_character_anchor_tokens(
    explicit_character_ids: Sequence[str] | None,
    character_cards: Sequence[dict[str, Any]] | None,
) -> set[str]:
    if not explicit_character_ids:
        return set()
    explicit_set = {
        str(cid).strip() for cid in explicit_character_ids if str(cid or "").strip()
    }
    if not explicit_set:
        return set()
    tokens: set[str] = set(explicit_set)
    for card in character_cards or ():
        if not isinstance(card, dict):
            continue
        cid = str(card.get("id") or "").strip()
        if cid not in explicit_set:
            continue
        for raw_sid in list(card.get("source_node_ids") or []):
            sid = str(raw_sid or "").strip()
            if sid:
                tokens.add(sid)
                tokens.add(compute_node_alias(sid))
    return tokens


_IMAGE_DESCRIPTOR_LINE_RE = re.compile(
    r"(?:已直接附带高清视觉输入|已附带局部放大原图|已附带用于对比核查)"
)


def _text_matches_anchor(text: str, explicit_anchor_tokens: set[str]) -> bool:
    if not text:
        return False
    if _ANCHOR_REF_IMAGE_RE.search(text):
        return True
    return bool(explicit_anchor_tokens and any(tok in text for tok in explicit_anchor_tokens))


def _resolve_sequence_item_anchor_flags(
    seq_content: Sequence[Any],
    req: ModelRequest,
    part: UserPromptPart | ToolReturnPart,
    explicit_anchor_tokens: set[str],
) -> dict[int, bool]:
    """Determine `is_explicit_anchor` per image element inside a multimodal `Sequence` part."""
    img_indices = [
        si
        for si, sub in enumerate(seq_content)
        if (isinstance(sub, BinaryContent) and str(sub.media_type).startswith("image/"))
        or isinstance(sub, ImageUrl)
    ]
    if not img_indices:
        return {}

    if len(img_indices) == 1:
        ctx_txt = _extract_part_text_context(req, part)
        return {img_indices[0]: _text_matches_anchor(ctx_txt, explicit_anchor_tokens)}

    # Case 1: Interleaved `[label0, img0, label1, img1, ...]` where strings sit between images
    has_interleaved_str = any(
        isinstance(seq_content[k], str) and seq_content[k].strip()
        for k in range(img_indices[0] + 1, img_indices[-1])
    )
    if has_interleaved_str:
        flags: dict[int, bool] = {}
        last_label = ""
        for si, sub in enumerate(seq_content):
            if isinstance(sub, str):
                if sub.strip():
                    last_label = sub
            elif si in img_indices:
                flags[si] = _text_matches_anchor(last_label, explicit_anchor_tokens)
                last_label = ""
        return flags

    # Case 2: Combined perception text before all images (`[prompt_with_descriptors, img0, img1, ...]`)
    combined_txt = "\n".join(sub for sub in seq_content if isinstance(sub, str))
    desc_lines = [
        ln.strip()
        for ln in combined_txt.splitlines()
        if _IMAGE_DESCRIPTOR_LINE_RE.search(ln)
    ]
    if desc_lines:
        return {
            si: (
                _text_matches_anchor(desc_lines[pos], explicit_anchor_tokens)
                if pos < len(desc_lines)
                else False
            )
            for pos, si in enumerate(img_indices)
        }

    # No per-image anchor labels: do NOT assume every image in a multi-image bundle is an anchor!
    return {si: False for si in img_indices}


def _offload_quantum_inline_images(
    messages: list[ModelMessage],
    *,
    explicit_character_ids: Sequence[str] | None = None,
    character_cards: Sequence[dict[str, Any]] | None = None,
) -> list[ModelMessage]:
    """Offload oldest batch (quantum of 4) of inline `BinaryContent` / `ImageUrl` images when > 8 images or > 12 MiB.
    Pins ONLY up to 2 explicitly tagged character/style/crop reference anchors so non-anchor images evict FIFO.
    """
    explicit_anchor_tokens = _build_explicit_character_anchor_tokens(
        explicit_character_ids, character_cards
    )
    img_locs: list[tuple[int, int, int | None, int, bool, bool]] = []
    total_bytes = 0
    for mi, m in enumerate(messages):
        if not isinstance(m, ModelRequest):
            continue
        # PydanticAI places multimodal `ToolReturn.content` images in a sibling `UserPromptPart`
        # inside the same `ModelRequest` as its `ToolReturnPart`; classify those as tool-return images!
        has_tool_return_part = any(isinstance(p, ToolReturnPart) for p in m.parts)
        for pi, part in enumerate(m.parts):
            if isinstance(part, (UserPromptPart, ToolReturnPart)):
                is_user_turn_part = isinstance(part, UserPromptPart) and not has_tool_return_part
                c = part.content
                if isinstance(c, BinaryContent) and str(c.media_type).startswith("image/"):
                    sz = len(c.data)
                    total_bytes += sz
                    ctx_txt = _extract_part_text_context(m, part)
                    is_explicit_anchor = _text_matches_anchor(ctx_txt, explicit_anchor_tokens)
                    img_locs.append((mi, pi, None, sz, is_explicit_anchor, is_user_turn_part))
                elif isinstance(c, ImageUrl):
                    sz = (len(c.url) * 3) // 4 if str(c.url or "").startswith("data:") else 0
                    total_bytes += sz
                    ctx_txt = _extract_part_text_context(m, part)
                    is_explicit_anchor = _text_matches_anchor(ctx_txt, explicit_anchor_tokens)
                    img_locs.append((mi, pi, None, sz, is_explicit_anchor, is_user_turn_part))
                elif isinstance(c, Sequence) and not isinstance(c, (str, bytes, bytearray)):
                    seq_anchor_flags = _resolve_sequence_item_anchor_flags(
                        c, m, part, explicit_anchor_tokens
                    )
                    for si, sub in enumerate(c):
                        if isinstance(sub, BinaryContent) and str(sub.media_type).startswith("image/"):
                            sz = len(sub.data)
                            total_bytes += sz
                            img_locs.append(
                                (mi, pi, si, sz, seq_anchor_flags.get(si, False), is_user_turn_part)
                            )
                        elif isinstance(sub, ImageUrl):
                            sz = (
                                (len(sub.url) * 3) // 4
                                if str(sub.url or "").startswith("data:")
                                else 0
                            )
                            total_bytes += sz
                            img_locs.append(
                                (mi, pi, si, sz, seq_anchor_flags.get(si, False), is_user_turn_part)
                            )

    if len(img_locs) <= MAX_INLINE_RUN_IMAGES and total_bytes <= MAX_INLINE_RUN_IMAGE_BYTES:
        return messages

    # Pin strictly up to 2 explicitly marked character/style/crop anchor images (NEVER non-anchor user images!)
    pinned_keys: set[tuple[int, int, int | None]] = set()
    pinned_bytes = 0
    max_pin_bytes = MAX_INLINE_RUN_IMAGE_BYTES // 2
    for mi, pi, si, sz, is_explicit_anchor, _is_user in img_locs:
        if len(pinned_keys) >= 2:
            break
        if is_explicit_anchor and pinned_bytes + sz <= max_pin_bytes:
            pinned_keys.add((mi, pi, si))
            pinned_bytes += sz

    evict_order = [
        (mi, pi, si, sz)
        for mi, pi, si, sz, _exp, _usr in img_locs
        if (mi, pi, si) not in pinned_keys
    ] + [
        (mi, pi, si, sz)
        for mi, pi, si, sz, _exp, _usr in img_locs
        if (mi, pi, si) in pinned_keys
    ]

    out = list(messages)
    idx = 0
    remaining_count = len(img_locs)
    remaining_bytes = total_bytes
    unpinned_avail = len(img_locs) - len(pinned_keys)
    to_offload: set[tuple[int, int, int | None]] = set()
    while (
        remaining_count > MAX_INLINE_RUN_IMAGES or remaining_bytes > MAX_INLINE_RUN_IMAGE_BYTES
    ) and remaining_count > 1 and idx < len(evict_order):
        # Keep at least 1 newest shot image alongside pinned anchors unless byte cap forces eviction
        min_keep = min(len(img_locs), len(pinned_keys) + 1) if unpinned_avail > 1 else 1
        if remaining_count <= min_keep and remaining_bytes <= MAX_INLINE_RUN_IMAGE_BYTES:
            break
        cap_this_step = max(1, remaining_count - min_keep)
        batch_n = min(IMAGE_OFFLOAD_QUANTUM, cap_this_step, len(evict_order) - idx)
        for _ in range(batch_n):
            mi, pi, si, sz = evict_order[idx]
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


def _bound_single_tool_return_text_with_tokens(txt: str) -> tuple[str, bool, int]:
    """Bound a single large `ToolReturnPart` (>12.5K tok / >36K chars); return `(text, bounded, tok)`."""
    tok = estimate_tokens_from_text(txt)
    if len(txt) <= MAX_SINGLE_TOOL_RETURN_CHARS and tok <= MAX_SINGLE_TOOL_RETURN_TOKENS:
        return txt, False, tok
    if _SINGLE_OBS_OMIT_MARKER in txt:
        return txt, False, tok
    char_budget = min(
        MAX_SINGLE_TOOL_RETURN_CHARS - len(_SINGLE_OBS_OMIT_MARKER),
        max(4_000, int(len(txt) * (11_500 / max(1, tok)))),
    )
    half = max(2_000, char_budget // 2)
    if len(txt) <= half * 2 + len(_SINGLE_OBS_OMIT_MARKER):
        return txt, False, tok
    bounded = txt[:half] + _SINGLE_OBS_OMIT_MARKER + txt[-half:]
    return bounded, True, estimate_tokens_from_text(bounded)


def _bound_single_tool_return_text(txt: str) -> tuple[str, bool]:
    """Bound a single gigantic `ToolReturnPart` (> 12.5K tokens or > 36K chars) via 50/50 head + tail."""
    bounded, did_bound, _ = _bound_single_tool_return_text_with_tokens(txt)
    return bounded, did_bound


def prune_large_run_observations(
    messages: list[ModelMessage],
    max_obs_tokens: int = MAX_INTRA_RUN_OBS_TOKENS,
    *,
    explicit_character_ids: Sequence[str] | None = None,
    character_cards: Sequence[dict[str, Any]] | None = None,
    on_skill_pruned: Any = None,
) -> list[ModelMessage]:
    """2-tier intra-run observation pruning + quantum inline-image offloading:
    1) Offload oldest batch of 4 inline `BinaryContent` images when > 8 images or > 12 MiB.
    2) Bound any single gigantic `ToolReturnPart` (> 12,500 tokens / ~36,000 chars) via 50/50 head + tail.
    3) Under intra-run pressure (> `max_obs_tokens`), prune older `ToolReturnPart` texts to
       `head[:4096] + ... + tail[-1024:]` (and > 1600 chars under high pressure) keeping aliases & errors!
    """
    pruned = _offload_quantum_inline_images(
        messages,
        explicit_character_ids=explicit_character_ids,
        character_cards=character_cards,
    )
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
                bounded_txt, did_bound, tok = _bound_single_tool_return_text_with_tokens(part.content)
                if did_bound:
                    if not copied:
                        pruned = list(pruned)
                        copied = True
                    if req_parts is None:
                        req_parts = list(m.parts)
                    part = replace(part, content=bounded_txt)
                    req_parts[pi] = part
                    if part.tool_name == "load_skill" and callable(on_skill_pruned):
                        on_skill_pruned()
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
        if old_part.tool_name == "load_skill" and callable(on_skill_pruned):
            on_skill_pruned()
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


def score_search_relevance(query: str, text: str, *, title_text: str = "") -> int:
    """CJK Bigram + token-coverage relevance scorer shared across workspace & history retrieval."""
    q_clean = (query or "").strip()
    if not q_clean:
        return 1
    q_low = q_clean.lower()
    low_blob = (text or "").lower()
    low_title = (title_text or "").strip().lower()
    if not low_blob and not low_title:
        return 0

    words, bigrams = _extract_search_grams(q_clean)
    if not words and not bigrams:
        return 4 if (q_low in low_blob or q_low in low_title) else 0

    score = 0
    phrase_hit = q_low in low_blob or (bool(low_title) and q_low in low_title)
    if phrase_hit:
        score += 8
        if low_title and q_low in low_title:
            score += 4

    word_hits = 0
    for w in words:
        if w in low_blob or (low_title and w in low_title):
            word_hits += 1
            score += 6
            if low_title and w in low_title:
                score += 4

    bg_hits = 0
    for bg in bigrams:
        if bg in low_blob or (low_title and bg in low_title):
            bg_hits += 1
            score += 2
            if low_title and bg in low_title:
                score += 2

    title_sub_hit = bool(len(low_title) >= 2 and low_title in q_low)
    if title_sub_hit:
        score += 5

    if phrase_hit or word_hits > 0 or title_sub_hit:
        return score

    if bigrams:
        min_bg = 1 if len(bigrams) <= 3 else max(2, math.ceil(len(bigrams) * 0.25))
        if bg_hits >= min_bg:
            return score
    return 0


def _escape_sql_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_thread_history(
    db: AsyncSession,
    thread_id: str | None,
    query: str,
    limit: int = 8,
) -> list[dict[str, str]]:
    """Retrieve original pre-compaction details across the FULL thread with CJK bigram scoring."""
    if not thread_id or not (query or "").strip():
        return []
    words, bigrams = _extract_search_grams(query)
    if not words and not bigrams:
        return []

    is_sqlite = bool(
        db.bind is not None and getattr(db.bind.dialect, "name", "") == "sqlite"
    )
    sql_terms = list(dict.fromkeys([*words[:20], *bigrams[:28]]))
    content_clauses = []
    meta_clauses = []
    att_clauses = []
    for term in sql_terms:
        if not term:
            continue
        esc_term = _escape_sql_like(term)
        pat = f"%{esc_term}%"
        content_clauses.append(Message.content.ilike(pat, escape="\\"))
        meta_clauses.append(cast(Message.metadata_json, String).ilike(pat, escape="\\"))
        att_clauses.append(cast(Message.attachments, String).ilike(pat, escape="\\"))
        if is_sqlite:
            ascii_json_term = json.dumps(term, ensure_ascii=True)[1:-1]
            if ascii_json_term and ascii_json_term != term:
                esc_ascii_pat = f"%{_escape_sql_like(ascii_json_term)}%"
                meta_clauses.append(
                    cast(Message.metadata_json, String).ilike(esc_ascii_pat, escape="\\")
                )
                att_clauses.append(
                    cast(Message.attachments, String).ilike(esc_ascii_pat, escape="\\")
                )
    like_clauses = [
        *content_clauses,
        *(
            [
                and_(
                    Message.sender_role == "user",
                    or_(*meta_clauses, *att_clauses),
                )
            ]
            if (meta_clauses or att_clauses)
            else []
        ),
        *(
            [
                and_(
                    Message.sender_role == "assistant",
                    (Message.content == "") | Message.content.is_(None),
                    or_(*meta_clauses),
                )
            ]
            if meta_clauses
            else []
        ),
    ]
    base_stmt = select(Message).where(
        Message.thread_id == thread_id,
        Message.sender_role.in_(("user", "assistant")),
    )
    if like_clauses:
        base_stmt = base_stmt.where(or_(*like_clauses))
    msgs = list(
        (
            await db.scalars(
                base_stmt.order_by(Message.created_at.desc(), Message.id.desc()).limit(
                    max(400, int(limit or 8) * 10)
                )
            )
        ).all()
    )
    scored: list[tuple[int, int, str, Message]] = []
    for m in msgs:
        if m.sender_role not in ("user", "assistant"):
            continue
        txt = (
            _format_user_history_message(m).strip()
            if m.sender_role == "user"
            else ((m.content or "").strip() or _format_folded_assistant_message(m).strip())
        )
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
            scored.append((score, max(0, first_pos), txt, m))
    scored.sort(key=lambda item: item[0], reverse=True)

    out: list[dict[str, str]] = []
    for _, pos, full, m in scored[:limit]:
        role = "用户" if m.sender_role == "user" else "Agent"
        ts = m.created_at.strftime("%m-%d %H:%M") if m.created_at else ""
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


_OPEN_EXT_CONTENT_RE = re.compile(r"<\s*external_content(?![A-Za-z0-9])", re.I)
_CLOSE_MEM_GUIDANCE_RE = re.compile(r"<\s*/\s*memory-guidance(?![A-Za-z0-9])(?:\s*(?=>))?", re.I)
_CLOSE_EXT_CONTENT_RE = re.compile(r"<\s*/\s*external_content(?![A-Za-z0-9])(?:\s*(?=>))?", re.I)
_CLOSE_COMPACTED_SUM_RE = re.compile(r"<\s*/\s*compacted-summary(?![A-Za-z0-9])(?:\s*(?=>))?", re.I)


def _escape_memory_guidance_tags(text: str) -> str:
    """Escape boundary tags so user text / memories cannot break out of `<memory-guidance>` or `<external_content>`."""
    escaped = _CLOSE_MEM_GUIDANCE_RE.sub(lambda _m: "<\\/memory-guidance", text)
    escaped = _OPEN_EXT_CONTENT_RE.sub(lambda _m: "<\\external_content", escaped)
    escaped = _CLOSE_EXT_CONTENT_RE.sub(lambda _m: "<\\/external_content", escaped)
    escaped = _CLOSE_COMPACTED_SUM_RE.sub(lambda _m: "<\\/compacted-summary", escaped)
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
        line_tokens = estimate_tokens_from_text(line)
        if used_tokens + line_tokens > token_budget:
            break
        kept_rev.append(line)
        used_tokens += line_tokens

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

    # Project + Canvas chain (3,000 tokens): reserve up to 1,200 tokens for `folder_memories`
    # so project-level shared lore/style is never starved, then let `canvas_memories` take priority
    # over the remainder and return any unused canvas tokens back to `folder_memories`.
    _, reserved_folder_tokens = _select_newest_memory_lines(
        folder_memories, min(MIN_PROJECT_MEMORY_RESERVE_TOKENS, MAX_PROJECT_CANVAS_MEMORY_TOKENS)
    )
    canvas_budget = max(0, MAX_PROJECT_CANVAS_MEMORY_TOKENS - reserved_folder_tokens)
    kept_canvas_lines, canvas_used = _select_newest_memory_lines(canvas_memories, canvas_budget)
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
    focus_node_ids: set[str] | None = None,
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
    if focus_node_ids:
        unresolved = sorted(
            unresolved,
            key=lambda c: 0 if str(c.get("node_id") or "").strip() in focus_node_ids else 1,
        )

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
        '【画布待处理审阅批注（处理后可通过 canvas_ops 调用 '
        '{op: "reply_comment", comment_id: ..., text: ..., resolve: true} 回复并关闭，'
        "异步生成须待 await_generations() 审片确认后再关闭）】\n"
        "<external_content type='canvas_comments' untrusted='true'>\n"
        + "\n".join(lines)
        + "\n</external_content>"
    )


_MAX_ASSIGNED_COMMENTS_INLINE = 16
_MAX_ASSIGNED_COMMENTS_CHARS = 8_000
_MAX_PENDING_COMMENT_REMINDERS = 20
_MAX_PENDING_COMMENT_REMINDER_CHARS = 2_400


def _safe_comment_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val if val is not None else default)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _format_assigned_comments_block(
    comment_ids: list[str],
    canvas_comments: list[Any],
    *,
    existing_nodes: list[CanvasNode],
    aliases: AliasRegistry,
) -> tuple[str, list[str], dict[str, float] | None]:
    """Build `<external_content>`-isolated, char-budgeted context for explicitly assigned canvas review comments."""
    clean_ids = list(
        dict.fromkeys(str(cid).strip() for cid in list(comment_ids or []) if str(cid or "").strip())
    )[:50]
    if not clean_ids:
        return "", [], None

    comment_by_id: dict[str, dict[str, Any]] = {}
    for c in list(canvas_comments or []):
        if isinstance(c, dict):
            cid_k = str(c.get("id") or "").strip()
            if cid_k:
                comment_by_id[cid_k] = c

    nodes_by_id = {n.id: n for n in existing_nodes}
    linked_node_ids: list[str] = []
    fallback_point_anchor: dict[str, float] | None = None

    for cid in clean_ids:
        c = comment_by_id.get(cid)
        if c is None:
            continue
        nid = str(c.get("node_id") or "").strip()
        if nid and nid in nodes_by_id:
            if nid not in linked_node_ids:
                linked_node_ids.append(nid)
        else:
            cx = _safe_comment_float(c.get("x", 0.0))
            cy = _safe_comment_float(c.get("y", 0.0))
            has_nonzero_coord = (
                (c.get("x") is not None or c.get("y") is not None)
                and not (cx == 0.0 and cy == 0.0)
            )
            if fallback_point_anchor is None and has_nonzero_coord:
                fallback_point_anchor = {"x": cx, "y": cy}

    truncation_reserve = 110
    soft_limit = _MAX_ASSIGNED_COMMENTS_CHARS - truncation_reserve
    lines: list[str] = []
    used_chars = 0
    shown_comments = 0
    omitted_comments = 0
    budget_reached = False

    for idx, cid in enumerate(clean_ids, start=1):
        if shown_comments >= _MAX_ASSIGNED_COMMENTS_INLINE or budget_reached:
            omitted_comments += 1
            continue

        c = comment_by_id.get(cid)
        safe_cid = _escape_memory_guidance_tags(cid[:64])
        if c is None:
            header_line = f"- 评论 #{idx} [{safe_cid}]: （该批注已删除或不存在）"
            replies_raw: list[dict[str, Any]] = []
        else:
            author = _escape_memory_guidance_tags(
                re.sub(r"\s+", " ", str(c.get("author") or "审阅人")).strip()[:40] or "审阅人"
            )
            status_lbl = "已解决" if c.get("resolved") else "待解决"
            body_txt = _escape_memory_guidance_tags(
                re.sub(r"\s+", " ", str(c.get("text") or "")).strip()[:600]
            )
            nid = str(c.get("node_id") or "").strip()
            cx = _safe_comment_float(c.get("x", 0.0))
            cy = _safe_comment_float(c.get("y", 0.0))
            if nid and nid in nodes_by_id:
                nd = nodes_by_id[nid]
                al = aliases.alias_of(nid)
                ntitle = _escape_memory_guidance_tags(
                    (nd.title or nd.node_type or "未命名").replace("\n", " ").strip()[:60]
                )
                loc_lbl = f"关联节点 {al}「{ntitle}」"
            else:
                has_nonzero_coord = (
                    (c.get("x") is not None or c.get("y") is not None)
                    and not (cx == 0.0 and cy == 0.0)
                )
                loc_lbl = f"画布坐标 ({int(cx)}, {int(cy)})" if has_nonzero_coord else "画布全局"

            header_line = (
                f"- 评论 #{idx} [comment_id={safe_cid}] "
                f"({status_lbl} · {loc_lbl} · {author})：{body_txt or '（无正文）'}"
            )
            replies_raw = [r for r in list(c.get("replies") or []) if isinstance(r, dict)]

        sep_len = 1 if lines else 0
        if used_chars + sep_len + len(header_line) > soft_limit:
            if shown_comments == 0:
                avail = max(60, soft_limit - used_chars - sep_len - 1)
                header_line = _escape_memory_guidance_tags(header_line[:avail].rstrip()) + "…"
                lines.append(header_line)
                used_chars += sep_len + len(header_line)
                shown_comments += 1
                budget_reached = True
            else:
                omitted_comments += 1
                budget_reached = True
            continue

        lines.append(header_line)
        used_chars += sep_len + len(header_line)
        shown_comments += 1

        if replies_raw:
            shown_replies = replies_raw[-12:]
            older_pre_count = len(replies_raw) - len(shown_replies)
            reply_lines_cand: list[str] = []
            for rep in shown_replies:
                r_author = _escape_memory_guidance_tags(
                    re.sub(r"\s+", " ", str(rep.get("author") or "回复")).strip()[:32] or "回复"
                )
                r_txt = _escape_memory_guidance_tags(
                    re.sub(r"\s+", " ", str(rep.get("text") or "")).strip()[:300]
                )
                if r_txt:
                    reply_lines_cand.append(f"  ↳ 回复 ({r_author})：{r_txt}")

            if reply_lines_cand:
                kept_rev: list[str] = []
                avail_for_replies = max(0, soft_limit - used_chars)
                note_buf = 68
                r_used = 0
                for rl in reversed(reply_lines_cand):
                    needed = 1 + len(rl)
                    extra_reserve = (
                        note_buf
                        if (older_pre_count > 0 or len(kept_rev) + 1 < len(reply_lines_cand))
                        else 0
                    )
                    if r_used + needed + extra_reserve <= avail_for_replies:
                        kept_rev.append(rl)
                        r_used += needed
                    else:
                        budget_reached = True
                        break
                kept_replies = list(reversed(kept_rev))
                omitted_r_total = older_pre_count + (len(reply_lines_cand) - len(kept_replies))
                if omitted_r_total > 0:
                    omit_r_line = (
                        f'  （省略更早的 {omitted_r_total} 条回复，可调用 inspect(detail="comments") 查看）'
                    )
                    if used_chars + 1 + len(omit_r_line) <= soft_limit:
                        lines.append(omit_r_line)
                        used_chars += 1 + len(omit_r_line)
                for rl in kept_replies:
                    if used_chars + 1 + len(rl) <= soft_limit:
                        lines.append(rl)
                        used_chars += 1 + len(rl)

    if not lines:
        return "", linked_node_ids, fallback_point_anchor

    if omitted_comments > 0:
        lines.append(
            f'- （其余 {omitted_comments} 条指派评论因预算上限未展开，请调用 inspect(detail="comments") 查看完整列表）'
        )

    inner_body = "\n".join(lines)
    if len(inner_body) > _MAX_ASSIGNED_COMMENTS_CHARS:
        tail_note = '\n…（超出字符预算，请调用 inspect(detail="comments") 查看剩余内容）'
        cut = max(0, _MAX_ASSIGNED_COMMENTS_CHARS - len(tail_note))
        inner_body = _escape_memory_guidance_tags(inner_body[:cut].rstrip()) + tail_note

    footer = (
        '（闭环规范：同步改动完成后立即通过 canvas_ops 调用 '
        '{op: "reply_comment", comment_id: ..., text: "...", resolve: true}'
        '（即 reply_comment(comment_id=..., text="...", resolve=True)）汇报修改并关闭；'
        "若涉及异步生图/视频/音频，切勿在派发前提前关闭，须调用 await_generations() "
        "审片确认合格后再通过 canvas_ops 调用 reply_comment(..., resolve=True)；"
        "若失败、被跳过或仅给建议未改动，仅通过 canvas_ops 调用 "
        "reply_comment(..., resolve=False) 说明进展，不关闭批注。）"
    )
    block = (
        "【指派处理的审片评论】\n"
        "<external_content type='canvas_comments' untrusted='true'>\n"
        + inner_body
        + "\n</external_content>\n"
        + footer
    )
    return block, linked_node_ids, fallback_point_anchor


def _format_pending_assigned_comments_reminder(
    comment_ids: list[str],
    canvas_comments: list[Any],
    *,
    existing_nodes: list[CanvasNode],
    aliases: AliasRegistry,
    mode: str = "generation_done",
) -> str:
    """Remind the agent on wake-up about assigned comments still awaiting reply/resolve."""
    clean_ids = list(
        dict.fromkeys(str(cid).strip() for cid in list(comment_ids or []) if str(cid or "").strip())
    )[:50]
    if not clean_ids:
        return ""
    comment_by_id = {
        str(c.get("id") or "").strip(): c
        for c in list(canvas_comments or [])
        if isinstance(c, dict) and str(c.get("id") or "").strip()
    }
    nodes_by_id = {n.id: n for n in existing_nodes}

    unresolved_entries: list[tuple[str, dict[str, Any]]] = []
    for cid in clean_ids:
        c = comment_by_id.get(cid)
        if c is None or c.get("resolved"):
            continue
        unresolved_entries.append((cid, c))
    if not unresolved_entries:
        return ""

    truncation_reserve = 96
    soft_limit = _MAX_PENDING_COMMENT_REMINDER_CHARS - truncation_reserve
    lines: list[str] = []
    used_chars = 0
    omitted = 0
    budget_reached = False

    for cid, c in unresolved_entries:
        if len(lines) >= _MAX_PENDING_COMMENT_REMINDERS or budget_reached:
            omitted += 1
            continue
        nid = str(c.get("node_id") or "").strip()
        if nid and nid in nodes_by_id:
            nd = nodes_by_id[nid]
            al = aliases.alias_of(nid)
            ntitle = _escape_memory_guidance_tags((nd.title or nd.node_type or "未命名")[:50])
            loc_lbl = f"关联节点 {al}「{ntitle}」"
        else:
            loc_lbl = "画布评论"
        body_txt = _escape_memory_guidance_tags(
            re.sub(r"\s+", " ", str(c.get("text") or "")).strip()[:160]
        )
        line = f"- [comment_id={_escape_memory_guidance_tags(cid[:64])}] ({loc_lbl})：{body_txt}"
        sep_len = 1 if lines else 0
        if used_chars + sep_len + len(line) > soft_limit:
            if not lines:
                avail = max(40, soft_limit - 1)
                line = _escape_memory_guidance_tags(line[:avail].rstrip()) + "…"
                lines.append(line)
                used_chars += len(line)
                budget_reached = True
            else:
                omitted += 1
                budget_reached = True
            continue
        lines.append(line)
        used_chars += sep_len + len(line)

    if omitted > 0:
        lines.append(
            f'- （其余 {omitted} 条待处理批注因预算限制未展开，请调用 inspect(detail="comments") 查看）'
        )
    inner_body = "\n".join(lines)
    if len(inner_body) > _MAX_PENDING_COMMENT_REMINDER_CHARS:
        tail_note = '\n…（更多批注请调用 inspect(detail="comments") 查看）'
        cut = max(0, _MAX_PENDING_COMMENT_REMINDER_CHARS - len(tail_note))
        inner_body = _escape_memory_guidance_tags(inner_body[:cut].rstrip()) + tail_note

    if mode == "approval_rejected":
        header = "【待留言说明的指派审片评论（生成已跳过，请勿关闭）】"
        footer = (
            '（用户已跳过本批待确认生成，请通过 canvas_ops 调用 '
            '{op: "reply_comment", comment_id: ..., text: "...", resolve: false}'
            '（即 reply_comment(comment_id=..., text="...", resolve=False)）'
            "向审阅人说明生成已跳过及当前进展，切勿将上述批注标记为已解决。）"
        )
    else:
        header = "【待回写关闭的指派审片评论】"
        footer = (
            '（若本次生成结果审片合格且已满足上述评论要求，请立即通过 canvas_ops 调用 '
            '{op: "reply_comment", comment_id: ..., text: "...", resolve: true}'
            '（即 reply_comment(comment_id=..., text="...", resolve=True)）汇报修改结果并自动关闭；'
            "若生成失败或仍需重试，请待确认合格后再关闭或先通过 canvas_ops 调用 "
            "reply_comment(..., resolve=False) 说明进展。）"
        )
    return (
        f"{header}\n"
        "<external_content type='canvas_comments' untrusted='true'>\n"
        + inner_body
        + "\n</external_content>\n"
        + footer
    )


_BIBLE_FIELD_LABELS: dict[str, str] = {
    "title": "项目/剧名",
    "logline": "核心梗概",
    "genre": "题材类型",
    "default_ratio": "默认画幅",
    "aspect_ratio": "全片画幅",
    "ratio": "全片画幅",
    "default_resolution": "默认清晰度",
    "resolution": "默认清晰度",
    "resolution_target": "目标清晰度",
    "fps": "帧率规格",
    "target_duration": "目标总时长",
    "duration": "目标总时长",
    "duration_target": "目标总时长",
    "visual_style": "视觉美术风格",
    "art_style": "视觉美术风格",
    "style": "视觉美术风格",
    "character_style": "人物造型基调",
    "color_palette": "色彩与影调",
    "color_grade": "调色风格",
    "lighting": "光影基调",
    "mood": "情绪氛围",
    "tone": "全片基调",
    "camera_language": "摄影与镜头语言",
    "framing": "构图与景别规范",
    "lens_style": "摄影与镜头语言",
    "world_setting": "世界观与环境设定",
    "setting": "场景与环境设定",
    "world_rules": "世界观规则",
    "era_setting": "时代背景设定",
    "era": "时代背景",
    "audio_pacing": "声音与节奏",
    "pacing": "叙事节奏",
    "audio_style": "声音与配乐基调",
    "sound": "声音基调",
    "music_style": "配乐风格",
    "bgm_style": "配乐基调",
    "voice_style": "人声与旁白基调",
    "dialogue_tone": "对白与旁白语气",
    "sound_design": "音效与环境声",
    "negative_prompt": "全片审美禁区(禁用项)",
    "negative_constraints": "全片审美禁区(禁用项)",
    "forbidden": "全片审美禁区(禁用项)",
    "taboos": "全片审美禁区(禁用项)",
    "continuity_rules": "连戏与一致性铁律",
    "safe_zones": "版式负空间与体裁结构",
    "target_audience": "目标受众",
    "platform": "发布平台",
    "notes": "导演补充备注",
    "summary": "总纲摘要",
}


def _render_production_bible_block(bible: Any) -> str:
    """Render `canvas.settings['production_bible']` into Zone 4 Blackboard when present."""
    if not bible:
        return ""
    if isinstance(bible, str):
        clean_s = _escape_memory_guidance_tags(bible.strip()[:1600])
        if not clean_s:
            return ""
        return (
            "【全片制片圣经 Production Bible（分镜/生图/生视频/配乐须严格遵循统一视觉与声音基调）】\n"
            f"{clean_s}"
        )
    if not isinstance(bible, dict):
        return ""
    lines: list[str] = []
    skip_meta_keys = {
        "updated_at",
        "created_at",
        "updated_by",
        "version",
        "id",
        "preset_style_id",
        "preset_format_id",
        "preset_managed_keys",
    }
    known_order = {k: idx for idx, k in enumerate(_BIBLE_FIELD_LABELS)}
    ordered_items = sorted(
        bible.items(),
        key=lambda kv: (
            0 if str(kv[0] or "").strip() in known_order else 1,
            known_order.get(str(kv[0] or "").strip(), 0),
            str(kv[0] or "").strip(),
        ),
    )
    for raw_k, raw_v in ordered_items:
        k_str = str(raw_k or "").strip()
        if not k_str or k_str in skip_meta_keys or raw_v in (None, "", [], {}):
            continue
        if (
            k_str == "lighting"
            and str(bible.get("lighting") or "").strip()
            == str(bible.get("color_palette") or "").strip()
        ):
            continue
        label = _BIBLE_FIELD_LABELS.get(k_str, k_str)
        if isinstance(raw_v, (list, tuple)):
            val_txt = "、".join(str(x).strip() for x in raw_v if str(x).strip())
        elif isinstance(raw_v, dict):
            val_txt = "；".join(
                f"{sk}:{sv}"
                for sk, sv in sorted(raw_v.items(), key=lambda item: str(item[0]))
                if sv not in (None, "", [], {})
            )
        else:
            val_txt = str(raw_v).strip()
        val_txt = _escape_memory_guidance_tags(re.sub(r"\s+", " ", val_txt)[:300])
        if val_txt:
            lines.append(f"- {label}: {val_txt}")
    if not lines:
        return ""
    return (
        "【全片制片圣经 Production Bible（默认视觉与声音基调；"
        "若用户当轮显式要求其他画风或跨界混搭则以当轮要求为准）】\n"
        + "\n".join(lines[:16])
    )


def _resolve_baseline_output_prompt(out: dict[str, Any], node_version: int | None) -> str:
    """Resolve the prompt that produced the node's current active output (falling back to `versions[i].prompt`)."""
    top_p = str(out.get("prompt") or "").strip()
    if top_p:
        return top_p
    raw_versions = out.get("versions")
    if not isinstance(raw_versions, list) or not raw_versions:
        return ""
    dict_versions = [v for v in raw_versions if isinstance(v, dict)]
    if not dict_versions:
        return ""
    target_ver_raw = out.get("active_version")
    if target_ver_raw is None:
        target_ver_raw = node_version
    if target_ver_raw is not None:
        try:
            target_ver = int(target_ver_raw)
            for v in reversed(dict_versions):
                try:
                    if int(v.get("version") or -1) == target_ver:
                        vp = str(v.get("prompt") or "").strip()
                        if vp:
                            return vp
                        break
                except (TypeError, ValueError):
                    continue
        except (TypeError, ValueError):
            pass
    return str(dict_versions[-1].get("prompt") or "").strip()


def _has_valid_media_caption(out: dict[str, Any], *, node_type: str = "") -> bool:
    """Only trust `media_caption` on an image/video/audio node when `cur_url` is non-empty and `cap_url == cur_url`."""
    if not str(out.get("media_caption") or "").strip():
        return False
    cur_url = str(out.get("url") or "").strip()
    cap_url = str(out.get("media_caption_url") or "").strip()
    if node_type in ("image", "video", "audio") or cur_url:
        return bool(cur_url and cap_url == cur_url)
    return not cap_url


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
    explicit_character_ids: Sequence[str] | None = None,
    production_bible: Any = None,
    learn_from_generations: bool = True,
    cost_summary_line: str = "",
    saved_refs: dict[str, str] | None = None,
    focused_node_ids: Sequence[str] | None = None,
    deps: Any = None,
    already_injected_style_card_ids: Sequence[str] | None = None,
    style_wake_mode: str = "full",
) -> tuple[str, list[CanvasNode], AliasRegistry]:
    """Build Zone 4 Dynamic Tail: L0 map + L1 focus (with coordinates!) + change diff + sibling runs."""
    from app.agents.character_cards import (
        match_character_cards_in_prompt,
        render_character_cards_blackboard,
    )
    from app.agents.ops.serializers import _coerce_param_bool
    from app.orchestration.direct_runner import (
        _is_derived_provenance_edge,
        compute_node_input_ref_mapping,
        format_node_input_ref_mapping,
        sort_incoming_edges_deterministically,
    )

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
                .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    in_viewport_ids: set[str] = set()
    in_viewport_order: list[str] = []
    if viewport_rect:
        vx1_p = float(viewport_rect.get("x", -1e9))
        vy1_p = float(viewport_rect.get("y", -1e9))
        vx2_p = vx1_p + float(viewport_rect.get("w", 1400))
        vy2_p = vy1_p + float(viewport_rect.get("h", 900))
        for nd_vp in nodes:
            nx1_p, ny1_p = float(nd_vp.position_x), float(nd_vp.position_y)
            nx2_p = nx1_p + float(nd_vp.width or 272)
            ny2_p = ny1_p + float(nd_vp.height or 255)
            if nx2_p >= vx1_p and nx1_p <= vx2_p and ny2_p >= vy1_p and ny1_p <= vy2_p:
                in_viewport_ids.add(nd_vp.id)
                in_viewport_order.append(nd_vp.id)

    aliases = AliasRegistry(
        nodes,
        saved_refs=saved_refs,
        preferred_ids=[*selected_node_ids, *in_viewport_order],
    )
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

    prod_bible = (
        production_bible
        if production_bible is not None
        else ((canvas.settings or {}).get("production_bible") if canvas is not None else None)
    )
    prod_bible_block = _render_production_bible_block(prod_bible)
    if prod_bible_block:
        sections.append(prod_bible_block)

    explicit_style_ids = [
        str(sid).strip()
        for sid in list(getattr(deps, "explicit_style_card_ids", None) or [])[:3]
        if str(sid or "").strip()
    ]
    if explicit_style_ids:
        from app.agents.knowledge.catalog import format_style_card_for_agent
        from app.services.library_ops import get_user_team_ids
        from app.services.style_library import resolve_style_card_by_id

        req_uid_z4 = getattr(deps, "requester_user_id", None)
        dep_models = getattr(deps, "models", None)
        eff_settings_z4 = getattr(dep_models, "settings", None) if dep_models is not None else None
        only_tid_z4 = (
            canvas.team_id
            if (canvas is not None and canvas.space_type == "team" and canvas.team_id)
            else None
        )
        prefetched_tids_z4: set[str] | None = None
        if (
            db is not None
            and req_uid_z4
            and any(sid.startswith("stl_") for sid in explicit_style_ids)
        ):
            prefetched_tids_z4 = await get_user_team_ids(db, str(req_uid_z4))
        already_style_set = {
            str(x).strip()
            for x in (already_injected_style_card_ids or ())
            if str(x or "").strip()
        }
        rendered_new_styles: list[str] = []
        retained_prev_cards: list[Any] = []
        for st_id_z4 in explicit_style_ids:
            resolved_sc_z4 = await resolve_style_card_by_id(
                db,
                st_id_z4,
                requester_user_id=req_uid_z4,
                only_team_id=only_tid_z4,
                accessible_team_ids=prefetched_tids_z4,
            )
            if resolved_sc_z4 is None:
                continue
            if style_wake_mode != "full" and resolved_sc_z4.style_id in already_style_set:
                retained_prev_cards.append(resolved_sc_z4)
            else:
                rendered_new_styles.append(
                    format_style_card_for_agent(resolved_sc_z4, settings=eff_settings_z4)
                )
        if rendered_new_styles:
            sections.append(
                "【本轮用户显式选定的参考风格/体裁（仅作用于本轮创作，不自动锁死全局圣经；"
                "完整光学与构图配方已注入下方，无需再调 search_workspace 检索该卡；"
                "若用户文字有额外个性化要求，以用户文字为准）】\n"
                + "\n\n".join(rendered_new_styles)
            )
        if retained_prev_cards and style_wake_mode != "suppress_unchanged":
            if style_wake_mode == "critique":
                crit_lines: list[str] = []
                for sc_prev in retained_prev_cards:
                    t_prev = _escape_memory_guidance_tags(str(sc_prev.title or ""))
                    chk_items = [
                        _escape_memory_guidance_tags(str(ci).strip())
                        for ci in list(sc_prev.inspect_checklist or [])[:3]
                        if str(ci or "").strip()
                    ]
                    chk_str = f" — 审片核查要点：{'；'.join(chk_items)}" if chk_items else ""
                    crit_lines.append(f"- 「{t_prev}」{chk_str}")
                sections.append(
                    "【本轮选定参考风格/体裁审片锚点（完整配方已在首轮上下文中）】\n"
                    + "\n".join(crit_lines)
                )
            else:
                prev_titles_s = "、".join(
                    f"「{_escape_memory_guidance_tags(str(sc_p.title or ''))}」"
                    for sc_p in retained_prev_cards
                )
                sections.append(
                    f"【本轮延续参考风格/体裁：{prev_titles_s}"
                    "（完整配方见首轮上下文；若用户最新指令调整了风格，以用户最新指令为准）】"
                )

    explicit_char_set = {
        str(cid).strip() for cid in (explicit_character_ids or ()) if str(cid or "").strip()
    }
    explicit_char_anchor_node_ids: set[str] = set()
    explicit_char_names: list[str] = []
    if explicit_char_set and character_cards:
        for cc in character_cards:
            if not isinstance(cc, dict):
                continue
            cc_id = str(cc.get("id") or "").strip()
            if cc_id in explicit_char_set:
                cc_name = str(cc.get("name") or "").strip().lstrip("@").strip()
                if cc_name and cc_name not in explicit_char_names:
                    explicit_char_names.append(cc_name)
                for raw_sid in list(cc.get("source_node_ids") or []):
                    sid = str(raw_sid or "").strip()
                    if sid:
                        explicit_char_anchor_node_ids.add(sid)

    char_cards_block = render_character_cards_blackboard(character_cards, aliases=aliases)
    if explicit_char_names:
        lock_line = (
            "本轮已显式选定锁定角色: "
            + "、".join(f"@{nm}" for nm in explicit_char_names)
            + "（生成与审片须严格保持该角色外貌与音色锚点一致）"
        )
        char_cards_block = f"{char_cards_block}\n{lock_line}" if char_cards_block else lock_line
    if char_cards_block:
        sections.append(char_cards_block)

    touch_set = {str(x).strip() for x in (touched_node_ids or ()) if str(x or "").strip()}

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
                parent_async_ids = set(own_async_node_ids)
                for n in nodes:
                    if n.id not in parent_async_ids:
                        continue
                    n_out = dict(n.output or {})
                    sub_nid = n_out.get("spawned_subtitle_node_id")
                    if sub_nid:
                        own_async_node_ids.add(str(sub_nid))
                    for list_k in ("spawned_audio_derived_node_ids", "spawned_layer_node_ids"):
                        for sp_nid in list(n_out.get(list_k) or []):
                            if sp_nid:
                                own_async_node_ids.add(str(sp_nid))

            # Exclude both prior run's async nodes AND current run's touched nodes (e.g. on suspend-resume)
            own_diff_excluded_ids = own_async_node_ids | touch_set
            cur_ids = {n.id for n in nodes}
            added_since = [
                n for n in nodes if _to_utc_ts(n.created_at) > since_ts and n.id not in own_diff_excluded_ids
            ]
            updated_since = [
                n
                for n in nodes
                if _to_utc_ts(n.updated_at) > since_ts
                and n not in added_since
                and n.id not in own_diff_excluded_ids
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
    active_set = set(active_node_ids or set())
    lower_focus = (focus_text or "").lower()

    raw_focused_ids = (
        list(focused_node_ids)
        if focused_node_ids is not None
        else list(getattr(deps, "focused_node_ids", None) or [])
    )
    unselected_focused_nodes: list[CanvasNode] = []
    seen_focused_ids: set[str] = set(sel_set)
    for raw_fid in raw_focused_ids:
        fid_s = str(raw_fid or "").strip()
        if not fid_s or fid_s in seen_focused_ids:
            continue
        f_nd = by_id.get(fid_s)
        if f_nd is None:
            resolved_fid = aliases.resolve(fid_s)
            if resolved_fid:
                f_nd = by_id.get(resolved_fid)
        if f_nd is not None and f_nd.id not in seen_focused_ids:
            seen_focused_ids.add(f_nd.id)
            unselected_focused_nodes.append(f_nd)
    suppress_unselected_focus = False
    if unselected_focused_nodes and focus_text:
        has_global_wrapup_intent = bool(
            re.search(
                r"(?:(?:合成|导出|拼接|拼成|合并|输出|剪辑).{0,8}(?:粗剪|成片))"
                r"|(?:粗剪成片|一键粗剪|整理排版|全局排版|全画布|整理.{0,4}画布|一键处理全部|处理(?:全部|所有)批注)",
                lower_focus,
            )
        )
        has_deictic_pronoun = any(
            kw in lower_focus
            for kw in ("这个", "这张", "该图", "该节点", "选中", "这段", "这镜", "当前节点")
        )
        mentions_focused_node = False
        if has_global_wrapup_intent and not has_deictic_pronoun:
            for fn in unselected_focused_nodes:
                fn_al = aliases.alias_of(fn.id).lower()
                fn_t = (fn.title or "").strip().lower()
                if (
                    f"@{fn_al}" in lower_focus
                    or f"@{fn.id.lower()}" in lower_focus
                    or (fn_t and f"@{fn_t}" in lower_focus)
                ):
                    mentions_focused_node = True
                    break
            if not mentions_focused_node:
                suppress_unselected_focus = True

    if unselected_focused_nodes and not suppress_unselected_focus:
        foc_desc = "、".join(
            f"{aliases.alias_of(fn.id)}「{(fn.title or '未命名').strip() or '未命名'}」"
            for fn in unselected_focused_nodes[:6]
        )
        sections.append(
            f"当前画布检视焦点（仅当用户使用“这个/该图/这段”等指代词且未显式 @ 时参考）: {foc_desc}"
        )

    # Expand any selected Group node's `member_node_ids` into L1 focus so group contents are visible!
    selected_group_member_ids: set[str] = set()
    for sid in sel_set:
        sel_nd = by_id.get(sid)
        if sel_nd is not None and is_group_node(sel_nd):
            for mid in list(dict(sel_nd.config or {}).get("member_node_ids") or []):
                mid_s = str(mid or "").strip()
                if mid_s and mid_s in by_id and not is_group_node(by_id[mid_s]):
                    selected_group_member_ids.add(mid_s)

    focused_seed_ids = (
        set()
        if suppress_unselected_focus
        else {fn.id for fn in unselected_focused_nodes if not is_group_node(fn)}
    )
    seed_ids: set[str] = set(
        sel_set
        | selected_group_member_ids
        | focused_seed_ids
        | touch_set
        | (explicit_char_anchor_node_ids & set(by_id.keys()))
    )
    for n in media_nodes:
        al = aliases.alias_of(n.id)
        t_clean = (n.title or "").strip().lower()
        if isinstance((n.config or {}).get("timeline_spec"), dict):
            seed_ids.add(n.id)
        if al in lower_focus or n.id.lower() in lower_focus:
            seed_ids.add(n.id)
        elif t_clean and len(t_clean) >= 2 and t_clean not in DEFAULT_GENERIC_TITLES and t_clean in lower_focus:
            seed_ids.add(n.id)

    focus_ids: set[str] = {fid for fid in seed_ids if fid in by_id and not is_group_node(by_id[fid])}
    for e in edges:
        if e.source_node_id in seed_ids or e.target_node_id in seed_ids:
            if e.source_node_id in by_id and not is_group_node(by_id[e.source_node_id]):
                focus_ids.add(e.source_node_id)
            if e.target_node_id in by_id and not is_group_node(by_id[e.target_node_id]):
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
                0 if n.id in sel_set else (1 if n.id in selected_group_member_ids else 2),
                0 if n.id in touch_set else 1,
                -_to_utc_ts(n.updated_at or n.created_at),
            ),
        )
        focus_ids = {n.id for n in ordered[:L1_MAX_FOCUS_NODES]}

    comments = list((canvas.settings or {}).get("comments") or []) if canvas is not None else []
    # Keep untrusted comment body text strictly inside `<external_content>` below; L1 only references comment IDs!
    open_comment_ids_by_node: dict[str, list[str]] = {}
    for c in comments:
        if not isinstance(c, dict) or c.get("resolved") or not str(c.get("text") or "").strip():
            continue
        safe_cid = _escape_memory_guidance_tags(str(c.get("id") or "cmt").strip()[:48])
        if c.get("node_id"):
            open_comment_ids_by_node.setdefault(str(c["node_id"]), []).append(f"[{safe_cid}]")

    incoming_by_target: dict[str, list[CanvasEdge]] = {}
    for e in edges:
        if e.source_node_id in by_id and e.target_node_id in by_id:
            incoming_by_target.setdefault(e.target_node_id, []).append(e)

    title_counts = Counter((nd.title or "未命名").strip() for nd in media_nodes)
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
        elif n.id in selected_group_member_ids:
            tags.append("所属组已选中")
        if n.id in explicit_char_anchor_node_ids:
            tags.append("角色定妆参考锚点")
        if n.id in touch_set:
            tags.append("本轮操作")
        if n.id in in_viewport_ids:
            tags.append("视野内")
        if cfg.get("locked"):
            tags.append("已锁定")
        if n.id in active_set:
            tags.append("用户正在编辑")
        if n.id in node_to_group_label:
            tags.append(f"组:{node_to_group_label[n.id]}")
        pins = extract_node_pin_colors(cfg)
        if pins:
            pin_lbls = [_PIN_REVIEW_LABELS.get(p, p) for p in pins]
            tags.append(f"审片标:{'/'.join(pin_lbls)}")
        card_c = str(cfg.get("card_color") or "").strip()
        if card_c and card_c.lower() not in ("default", "none", "slate"):
            tags.append(f"卡色:{card_c}")
        if str(out.get("last_frame_url") or "").strip():
            tags.append("可抽尾帧")
        vers_list = list(out.get("versions") or [])
        has_timeline_flag = isinstance(cfg.get("timeline_spec"), dict)
        has_anchors_flag = bool(
            (isinstance(out.get("media_anchors"), dict) and out.get("media_anchors"))
            or (isinstance(cfg.get("media_anchors"), dict) and cfg.get("media_anchors"))
            or (isinstance(out.get("anchors"), dict) and out.get("anchors"))
        )
        if not has_anchors_flag and n.node_type in ("video", "audio"):
            anc_cache_src = str(out.get("object_key") or out.get("url") or "").strip()
            if anc_cache_src:
                try:
                    from app.services.media_anchors import (
                        _lru_get as _anchors_lru_get,
                    )
                    from app.services.media_anchors import (
                        media_anchors_cache_key,
                    )

                    if _anchors_lru_get(media_anchors_cache_key(anc_cache_src)) is not None:
                        has_anchors_flag = True
                except Exception:
                    pass
        has_multi_ver_flag = int(n.version or 1) > 1 or len(vers_list) > 1
        if has_timeline_flag:
            tags.append("has_timeline")
        if has_anchors_flag:
            tags.append("has_anchors")
        if has_multi_ver_flag:
            tags.append("v>1")
        tag_str = f" [{'·'.join(tags)}]" if tags else ""

        cfg_params = dict(cfg.get("params") or {})
        spec_bits: list[str] = []
        from app.agents.ops.serializers import (
            get_default_node_model_spec,
            normalize_node_model_spec,
        )

        active_ver_entry: dict[str, Any] = {}
        if vers_list:
            act_v_num = out.get("active_version") or n.version
            for v_it in vers_list:
                if isinstance(v_it, dict) and v_it.get("version") == act_v_num:
                    active_ver_entry = v_it
                    break
            if not active_ver_entry and isinstance(vers_list[-1], dict):
                active_ver_entry = vers_list[-1]

        gen_provider_v = str(
            active_ver_entry.get("generation_provider") or out.get("generation_provider") or ""
        ).strip().lower()
        vendor_task_id_v = str(
            active_ver_entry.get("vendor_task_id") or out.get("vendor_task_id") or ""
        ).strip()
        out_source_v = str(
            active_ver_entry.get("source") or out.get("source") or ""
        ).strip().lower()
        cfg_source_v = str(
            cfg.get("source") or cfg_params.get("source") or ""
        ).strip().lower()
        explicit_upload_v = (
            out_source_v == "upload"
            or cfg_source_v == "upload"
            or bool(cfg.get("is_uploaded"))
            or bool(cfg_params.get("is_uploaded"))
        )
        has_gen_provenance_v = bool(gen_provider_v or vendor_task_id_v)
        raw_cfg_prompt_chk = str(cfg.get("prompt") or "").strip()
        is_legacy_upload_v = bool(
            not has_gen_provenance_v
            and n.status == "done"
            and str(out.get("url") or "").strip()
            and not str(active_ver_entry.get("model_id") or out.get("model_id") or "").strip()
            and raw_cfg_prompt_chk.startswith(("本地上传", "上传素材", "Uploaded", "uploaded:"))
        )
        is_uploaded_media = bool(
            n.node_type in ("image", "video", "audio")
            and out_source_v != "generated"
            and not has_gen_provenance_v
            and (explicit_upload_v or is_legacy_upload_v)
        )

        raw_cfg_m = str(cfg.get("model") or "").strip()
        norm_cfg_m, _ = normalize_node_model_spec(n.node_type, raw_cfg_m) if raw_cfg_m else (None, None)
        eff_cfg_m = norm_cfg_m or raw_cfg_m
        raw_out_m = str(active_ver_entry.get("model_id") or out.get("model_id") or "").strip()
        norm_out_m, _ = normalize_node_model_spec(n.node_type, raw_out_m) if raw_out_m else (None, None)
        eff_out_m = norm_out_m or raw_out_m

        if is_uploaded_media:
            spec_bits.append("[本地上传外部素材 · 非模型原生生成]")
        elif n.node_type in ("image", "video", "audio"):
            disp_m = eff_cfg_m or eff_out_m or get_default_node_model_spec(n.node_type)
            if disp_m:
                if eff_cfg_m and eff_out_m and eff_cfg_m != eff_out_m:
                    spec_bits.append(f"模型:{disp_m}(旧版产物:{eff_out_m.split(':', 1)[-1]})")
                else:
                    spec_bits.append(f"模型:{disp_m}")
            norm_prov_model = (eff_out_m or eff_cfg_m or "").strip().lower()
            is_ark_native = (gen_provider_v == "volcengine") or (
                not is_uploaded_media
                and bool(vendor_task_id_v)
                and norm_prov_model.startswith("volcengine:")
            )
            if is_ark_native and n.node_type in ("image", "video") and n.status == "done":
                spec_bits.append("方舟原生生成")
        elif n.node_type == "text" and eff_cfg_m:
            spec_bits.append(f"模型:{eff_cfg_m}")
        ratio_v = (
            out.get("ratio")
            if is_uploaded_media
            else (out.get("ratio") or cfg_params.get("ratio") or cfg_params.get("aspect_ratio"))
        )
        if ratio_v and n.node_type in ("image", "video"):
            spec_bits.append(str(ratio_v))
        dur_v = out.get("duration") if is_uploaded_media else (out.get("duration") or cfg_params.get("duration"))
        if dur_v and n.node_type in ("video", "audio"):
            spec_bits.append(f"{dur_v}s")
        if not is_uploaded_media and (out.get("is_draft") or cfg_params.get("is_draft")):
            spec_bits.append("480p草稿")
        else:
            res_v = (
                out.get("resolution")
                if is_uploaded_media
                else (out.get("resolution") or cfg_params.get("resolution") or cfg_params.get("size"))
            )
            if res_v and n.node_type in ("image", "video"):
                spec_bits.append(str(res_v))
        if n.node_type == "video":
            vmode = str(
                cfg_params.get("omni_reference_task_type") or cfg_params.get("video_mode") or ""
            ).strip().lower()
            has_ff = bool(cfg_params.get("first_frame_url") or cfg_params.get("first_frame"))
            has_lf = bool(cfg_params.get("last_frame_url") or cfg_params.get("last_frame"))
            if vmode in ("edit", "extend"):
                spec_bits.append(f"模式:{vmode}")
            elif vmode in ("reference", "auto"):
                spec_bits.append("模式:reference")
            elif vmode == "first_last" or has_ff or has_lf:
                frame_notes = []
                if has_ff:
                    frame_notes.append("首帧已设")
                if has_lf:
                    frame_notes.append("尾帧已设")
                spec_bits.append(
                    f"首尾帧({'+'.join(frame_notes)})" if frame_notes else "首尾帧模式"
                )
            ref_imgs_cfg = cfg_params.get("reference_images")
            if isinstance(ref_imgs_cfg, list) and ref_imgs_cfg:
                spec_bits.append(f"参考图x{len(ref_imgs_cfg)}")
            if cfg_params.get("generate_audio") is False:
                spec_bits.append("静音")
        elif n.node_type == "image":
            ref_imgs_cfg = cfg_params.get("reference_images")
            if isinstance(ref_imgs_cfg, list) and ref_imgs_cfg:
                spec_bits.append(f"参考图x{len(ref_imgs_cfg)}")
            img_bg_val = str(cfg_params.get("background") or "").strip().lower()
            if _coerce_param_bool(cfg_params.get("transparent_bg")) or img_bg_val == "transparent":
                spec_bits.append("透明底")
            if _coerce_param_bool(cfg_params.get("layer_decomposition")):
                spec_bits.append("图层拆解")
        elif n.node_type == "audio":
            aud_purpose = str(cfg_params.get("purpose") or "").strip()
            aud_task = str(cfg_params.get("audio_task_type") or "").strip()
            if aud_purpose:
                spec_bits.append(f"用途:{aud_purpose}")
            if aud_task and aud_task != aud_purpose:
                spec_bits.append(f"任务:{aud_task}")
            dub_cfg = cfg_params.get("dubbing_config")
            tgt_lang = str(
                cfg_params.get("target_language")
                or (dub_cfg.get("target_language") if isinstance(dub_cfg, dict) else "")
                or ""
            ).strip()
            if tgt_lang:
                spec_bits.append(f"目标语种:{tgt_lang}")
            vid_voice = str(
                cfg_params.get("voice_id")
                or cfg_params.get("voice_type")
                or cfg_params.get("speaker")
                or ""
            ).strip()
            if vid_voice:
                spec_bits.append(f"音色:{vid_voice}")
            if cfg_params.get("subtitles") is True:
                spec_bits.append("提取字幕")
            if cfg_params.get("include_video") is False:
                spec_bits.append("仅音频(include_video=false)")
            elif cfg_params.get("include_video") is True:
                spec_bits.append("含翻配视频")
        spec_str = f", 规格:{'/'.join(spec_bits)}" if spec_bits else ""

        err_prefix = ""
        if n.status == "failed" and out.get("error"):
            err_prefix = f"失败原因:{str(out['error']).replace(chr(10), ' ')[:140]} | "

        raw_cfg_prompt_orig = str(cfg.get("prompt") or "").strip()
        raw_out_prompt_orig = _resolve_baseline_output_prompt(out, n.version)
        raw_cfg_prompt = raw_cfg_prompt_orig.replace("\n", " ").strip()
        clipped_p = ""
        prompt_preview = ""
        if raw_cfg_prompt:
            p_cap = 600 if n.id in sel_set else 160
            clipped_p = (
                f"{raw_cfg_prompt[:p_cap]}…(共{len(raw_cfg_prompt)}字，直接执行时可省略 prompt 沿用完整原词)"
                if len(raw_cfg_prompt) > p_cap
                else raw_cfg_prompt
            )
            prompt_preview = f"已填提示词: {clipped_p}"

        trusted_caption = (
            str(out.get("media_caption") or "").replace("\n", " ").strip()[:200]
            if _has_valid_media_caption(out, node_type=n.node_type)
            else ""
        )
        media_or_text_desc = (
            trusted_caption
            or str(out.get("text") or "").replace("\n", " ").strip()[:200]
            or (n.summary or "").strip()
        )
        if (
            n.status == "done"
            and raw_cfg_prompt_orig
            and bool(raw_out_prompt_orig)
            and raw_cfg_prompt_orig != raw_out_prompt_orig
        ):
            base_desc = media_or_text_desc or "已生成成片"
            desc = f"{base_desc} | ⚠️用户已修改待跑新提示词: {clipped_p}"
        else:
            desc = media_or_text_desc or prompt_preview or "(空)"

        cmt_note = ""
        if n.id in open_comment_ids_by_node:
            cmt_ids = open_comment_ids_by_node[n.id][:2]
            cmt_note = " | 待处理批注: " + ", ".join(cmt_ids) + "（内容见下方批注区）"
        input_map_note = ""
        if n.node_type in ("image", "video", "audio"):
            in_edges_n = incoming_by_target.get(n.id) or []
            has_mm_in = any(
                not _is_derived_provenance_edge(ie)
                and by_id[ie.source_node_id].node_type in ("image", "video", "audio")
                for ie in in_edges_n
            )
            has_param_refs = bool(
                cfg_params.get("reference_images")
                or cfg_params.get("reference_videos")
                or cfg_params.get("reference_audios")
                or cfg_params.get("reference_video_url")
                or cfg_params.get("reference_image_url")
                or cfg_params.get("first_frame_url")
                or cfg_params.get("first_frame")
                or cfg_params.get("last_frame_url")
                or cfg_params.get("last_frame")
            )
            matched_n_cards = (
                match_character_cards_in_prompt(
                    raw_cfg_prompt_orig,
                    character_cards,
                    (
                        cfg_params.get("character_ids")
                        if isinstance(cfg_params.get("character_ids"), list)
                        else None
                    ),
                    order_by_appearance=True,
                )
                if character_cards
                else None
            )
            if has_mm_in or has_param_refs or matched_n_cards:
                ref_map = compute_node_input_ref_mapping(
                    n,
                    in_edges_n,
                    by_id,
                    matched_cards=matched_n_cards,
                    model_spec=eff_cfg_m or eff_out_m,
                    params=cfg_params,
                )
                map_str = format_node_input_ref_mapping(ref_map, node_type=n.node_type)
                if n.node_type == "image" and not map_str:
                    img_labels_fb: list[str] = []
                    seen_img_fb: set[str] = set()
                    for ie in sort_incoming_edges_deterministically(in_edges_n, by_id):
                        if _is_derived_provenance_edge(ie):
                            continue
                        src_n = by_id.get(ie.source_node_id)
                        if src_n is not None and src_n.node_type == "image":
                            skey = str((src_n.output or {}).get("url") or src_n.id).strip()
                            if skey not in seen_img_fb:
                                seen_img_fb.add(skey)
                                img_labels_fb.append((src_n.title or "参考图").strip()[:32])
                    for rtok in (
                        cfg_params.get("reference_images")
                        if isinstance(cfg_params.get("reference_images"), list)
                        else []
                    ):
                        rtok_s = str(rtok or "").strip()
                        if rtok_s and rtok_s not in seen_img_fb:
                            seen_img_fb.add(rtok_s)
                            img_labels_fb.append("参数参考图")
                    for mc in matched_n_cards or []:
                        if not isinstance(mc, dict):
                            continue
                        mc_urls = list(mc.get("reference_image_urls") or [])
                        if mc_urls and str(mc_urls[0]).strip() not in seen_img_fb:
                            seen_img_fb.add(str(mc_urls[0]).strip())
                            cname = str(mc.get("name") or "角色").strip()[:24]
                            img_labels_fb.append(f"{cname}(角色卡)")
                    if img_labels_fb:
                        map_str = ", ".join(
                            f"图{idx}={lbl}" for idx, lbl in enumerate(img_labels_fb[:14], start=1)
                        )
                if map_str:
                    input_map_note = f" | 输入映射: {map_str}"
        w = int(n.width or 280)
        h = int(n.height or 260)
        px_i = int(n.position_x)
        py_i = int(n.position_y)
        ver_str = (
            f"v{n.version}/共{len(vers_list)}版"
            if len(vers_list) > 1
            else f"v{n.version}"
        )
        clean_title = (n.title or "未命名").strip() or "未命名"
        disambig = f"(x={px_i},y={py_i})" if title_counts.get(clean_title, 0) > 1 else ""
        l1_lines.append(
            f"- {al}{tag_str} ({n.node_type}, 状态:{n.status}, {ver_str}{spec_str}, "
            f"坐标:({px_i},{py_i}) {w}x{h}) 「{clean_title}」{disambig}: "
            f"{err_prefix}{desc}{input_map_note}{cmt_note}"
        )
        if isinstance(cfg.get("timeline_spec"), dict):
            from app.services.timeline_spec import (
                MediaRefInfo,
                collect_timeline_media_refs,
                normalize_timeline_spec,
                timeline_brief_marker,
                validate_media_refs,
            )

            try:
                tl_s, _ = normalize_timeline_spec(cfg["timeline_spec"])
                tl_refs_map: dict[str, MediaRefInfo] = {}
                for mref in collect_timeline_media_refs(tl_s):
                    if not mref.node_id:
                        continue
                    ref_nd = by_id.get(mref.node_id)
                    if ref_nd is None:
                        resolved_ref_id = aliases.resolve(mref.node_id)
                        if resolved_ref_id:
                            ref_nd = by_id.get(resolved_ref_id)
                    if ref_nd is not None and not is_group_node(ref_nd):
                        r_out = dict(ref_nd.output or {})
                        r_url = str(r_out.get("url") or "").strip()
                        r_svg = (
                            ref_nd.node_type == "video"
                            and (
                                r_url.lower().startswith("data:image/svg+xml")
                                or str(r_out.get("mime_type") or "").lower() == "image/svg+xml"
                            )
                        )
                        r_has_media = bool(r_url and not r_svg)
                        r_dur_raw = r_out.get("duration")
                        r_dur: float | None = None
                        if (
                            isinstance(r_dur_raw, (int, float))
                            and not isinstance(r_dur_raw, bool)
                            and float(r_dur_raw) > 0
                        ):
                            r_dur = float(r_dur_raw) / 1000.0 if float(r_dur_raw) > 3600.0 else float(r_dur_raw)
                        tl_refs_map[mref.node_id] = MediaRefInfo(
                            node_id=ref_nd.id,
                            node_type=ref_nd.node_type,
                            active_version=(
                                int(r_out.get("active_version") or ref_nd.version or 1)
                                if r_has_media
                                else None
                            ),
                            duration_sec=r_dur,
                            has_media=r_has_media,
                            title=ref_nd.title or "",
                        )
                tl_rep = validate_media_refs(tl_s, tl_refs_map)
                tl_marker = timeline_brief_marker(tl_s, tl_rep)
            except Exception:
                tl_marker = timeline_brief_marker(cfg["timeline_spec"])
            l1_lines.append(f"  ↳ {tl_marker}")

    sections.append("【画布 L1 焦点节点详情（画布实时状态一律以本区为准）】\n" + "\n".join(l1_lines))

    focus_edges = sort_incoming_edges_deterministically(
        [
            e
            for e in edges
            if (e.source_node_id in focus_ids or e.target_node_id in focus_ids)
            and e.source_node_id in by_id
            and e.target_node_id in by_id
        ],
        by_id,
    )
    if focus_edges:
        e_lines: list[str] = []
        for e in focus_edges[:36]:
            slot_badge = format_edge_slot_badge((e.edge_meta or {}).get("slot"))
            slot_infix = f" {slot_badge}" if slot_badge else ""
            e_lines.append(
                f"- {aliases.alias_of(e.source_node_id)}「{by_id[e.source_node_id].title}」"
                f"{'' if e.source_node_id in focus_ids else '(背景)'} ->{slot_infix} "
                f"{aliases.alias_of(e.target_node_id)}「{by_id[e.target_node_id].title}」"
                f"{'' if e.target_node_id in focus_ids else '(背景)'}"
            )
        sections.append("焦点连线拓扑:\n" + "\n".join(e_lines))

    unresolved_comments_block = _render_unresolved_comments_block(
        comments, by_id=by_id, aliases=aliases, focus_node_ids=focus_ids
    )
    if unresolved_comments_block:
        sections.append(unresolved_comments_block)

    if bg_count > 0:
        sections.append(
            f"（另有 {bg_count} 个远端背景节点未展开，如需检索请调用 search_workspace('nodes', query=...)）"
        )

    return "\n\n".join(sections), nodes, aliases


build_canvas_blackboard = build_canvas_blackboard_and_diff
