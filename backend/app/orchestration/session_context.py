"""Turn classification, history selection, viewport, attachments and queued instructions."""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.agents.aliases as _aliases_mod
import app.providers.deepseek.llm as _ds_llm
from app.agents.aliases import AliasRegistry, sanitize_reply_aliases
from app.agents.context import (
    _escape_memory_guidance_tags,
)
from app.agents.deps import AgentDeps
from app.agents.knowledge.catalog import get_builtin_style_card
from app.agents.memory_lookup import is_canvas_memory_question, render_canvas_memory_lookup
from app.agents.perception import (
    _detect_mime_type,
    is_vision_capable_agent_model,
)
from app.agents.turn_intent import (
    TurnIntent,
    classify_turn_intent,
    is_probe_followup_prompt,
)
from app.core.canvas_values import finite_coordinate as _safe_ann_float
from app.core.canvas_values import sanitize_viewport_rect
from app.models.canvas import Canvas, CanvasNode
from app.models.task import AgentRun

_sanitize_viewport_rect = sanitize_viewport_rect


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
    if steer_intent is not None and (steer_intent.is_internal_probe or steer_intent.is_unsafe_suspect):
        return steer_intent
    return None


def _sanitize_reply_with_entity_links(text: str, aliases: AliasRegistry) -> tuple[str, list[dict[str, Any]]]:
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


_CHARACTER_REVIEW = re.compile(
    r"(?:(?:看看|查看|核对|检查|比较|对比|描述|分析|确认|说说|辨认|识别|审阅).{0,36}"
    r"(?:定妆|外[貌观]|长相|五官|妆容|发型|发色|服饰|造型|参考图|头像))"
    r"|(?:长什么样|长啥样|(?:发色|眼睛|头发|妆容|服饰|造型|外貌).{0,10}(?:什么|如何|怎样|一致吗))"
    r"|\b(?:inspect|compare|describe|check|review)\b.{0,50}\b(?:appearance|look|outfit|face|hair|portrait|reference)\b"
    r"|\bwhat does .{1,40} look like\b",
    re.I,
)


def visual_character_cards(
    deps: AgentDeps,
    prompt: str,
    character_ids: list[str],
) -> list[dict[str, Any]]:
    """Enable node-free visual inspection only for explicitly requested, image-backed cards."""
    if not character_ids or not _CHARACTER_REVIEW.search(prompt):
        return []
    if _is_pure_structural_turn(prompt) or re.search(
        r"不要看|不用看|不看图|无需看|不要读取|do not (?:read|look)", prompt, re.I
    ):
        return []
    wanted = {str(cid).strip() for cid in character_ids}
    cards = [
        c
        for c in deps.character_cards
        if c.get("id") in wanted and (c.get("reference_image_urls") or c.get("avatar_url") or c.get("source_node_ids"))
    ]
    if not cards:
        return []
    try:
        provider, model_id = deps.models.resolve_agent_llm(deps.agent_model)
    except (AttributeError, KeyError, ValueError):
        return []
    return cards if is_vision_capable_agent_model(provider.provider_name, model_id) else []


async def build_turn_blackboard(
    builder: Callable[..., Awaitable[tuple[str, list[CanvasNode], AliasRegistry]]],
    *,
    deps: AgentDeps,
    canvas: Canvas | None,
    queued_steers: list[dict[str, Any]],
    fresh_turn: bool,
    focus_text: str,
    omit_unchanged_guidance: bool,
    custom_instructions: str,
    canvas_memories: list[dict[str, Any]],
    user_memories: list[dict[str, Any]],
    folder_memories: list[dict[str, Any]],
    folder_name: str | None,
    production_bible: Any,
    cost_line: str,
    saved_refs: dict[str, str],
    prev_injected_style_ids: list[str],
    style_wake_mode: str,
) -> tuple[str, list[CanvasNode], AliasRegistry, bool]:
    """Choose scoped memory Q&A or the ordinary board, merging all selected inputs before routing."""
    bb_selected_ids = list(deps.selected_node_ids)
    for att_pre in deps.attachments[:6]:
        if isinstance(att_pre, dict) and att_pre.get("node_id"):
            nid_pre = str(att_pre["node_id"])
            if nid_pre not in bb_selected_ids:
                bb_selected_ids.append(nid_pre)
    for qs_pre in queued_steers:
        for sid_pre in list(qs_pre.get("selected_node_ids") or []):
            if sid_pre and str(sid_pre) not in bb_selected_ids:
                bb_selected_ids.append(str(sid_pre))
        for s_att in list(qs_pre.get("attachments") or [])[:6]:
            if isinstance(s_att, dict) and s_att.get("node_id"):
                s_nid = str(s_att["node_id"])
                if s_nid not in bb_selected_ids:
                    bb_selected_ids.append(s_nid)
    if deps.assigned_comment_ids and canvas is not None:
        _cmt_map_pre = {
            str(c.get("id") or "").strip(): c
            for c in list((canvas.settings or {}).get("comments") or [])
            if isinstance(c, dict) and str(c.get("id") or "").strip()
        }
        for _acid in deps.assigned_comment_ids:
            _acmt = _cmt_map_pre.get(_acid)
            _anid = str((_acmt or {}).get("node_id") or "").strip()
            if _anid and _anid not in bb_selected_ids:
                bb_selected_ids.append(_anid)

    # A standalone question about enabled canvas memories has a single
    # authoritative source. Never interpret an omitted resume delta as empty.
    canvas_memory_only = (
        fresh_turn
        and not queued_steers
        and canvas is not None
        and not bb_selected_ids
        and not deps.attachments
        and not deps.explicit_character_ids
        and not deps.explicit_style_card_ids
        and not deps.assigned_comment_ids
        and not deps.spatial_annotations
        and not deps.point_anchor
        and is_canvas_memory_question(focus_text)
    )
    if canvas_memory_only:
        blackboard_str = render_canvas_memory_lookup(focus_text, canvas_memories)
        return blackboard_str, [], AliasRegistry(), True

    bb_sig = inspect.signature(builder)
    bb_kwargs: dict[str, Any] = {
        "db": deps.db,
        "canvas": canvas,
        "canvas_id": deps.canvas_id,
        "thread_id": deps.thread_id,
        "selected_node_ids": bb_selected_ids,
        "focus_text": focus_text,
        "touched_node_ids": [str(c.get("node_id")) for c in deps.changeset if c.get("node_id")],
        "viewport_rect": deps.viewport_rect,
        "active_node_ids": deps.active_node_ids,
        "custom_instructions": "" if omit_unchanged_guidance else custom_instructions,
        "memories": [] if omit_unchanged_guidance else canvas_memories,
        "user_memories": [] if omit_unchanged_guidance else user_memories,
        "folder_memories": [] if omit_unchanged_guidance else folder_memories,
        "folder_name": folder_name,
        "character_cards": deps.character_cards,
        "learn_from_generations": True if omit_unchanged_guidance else deps.learn_from_generations,
        "cost_summary_line": cost_line,
        "saved_refs": saved_refs,
    }
    if "explicit_character_ids" in bb_sig.parameters:
        bb_kwargs["explicit_character_ids"] = deps.explicit_character_ids
    if "production_bible" in bb_sig.parameters:
        bb_kwargs["production_bible"] = {} if omit_unchanged_guidance else production_bible
    if "focused_node_ids" in bb_sig.parameters:
        bb_kwargs["focused_node_ids"] = deps.focused_node_ids
    if "deps" in bb_sig.parameters:
        bb_kwargs["deps"] = deps
    if "already_injected_style_card_ids" in bb_sig.parameters:
        bb_kwargs["already_injected_style_card_ids"] = prev_injected_style_ids
    if "style_wake_mode" in bb_sig.parameters:
        bb_kwargs["style_wake_mode"] = style_wake_mode
    board, nodes, aliases = await builder(**bb_kwargs)
    return board, nodes, aliases, False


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


def _infer_thinking_part_origin_provider(resp: ModelResponse, part: ThinkingPart) -> str:
    """Infer canonical provider (`deepseek`, `volcengine`, `dashscope`, `minimax`, `unknown`) of a `ThinkingPart`."""
    p_prov = str(getattr(part, "provider_name", None) or "").strip().lower()
    r_prov = str(getattr(resp, "provider_name", None) or "").strip().lower()
    r_url = str(getattr(resp, "provider_url", None) or "").strip().lower()
    r_model = str(getattr(resp, "model_name", None) or "").strip().lower()
    if "volc" in p_prov or "volc" in r_prov or "volces.com" in r_url:
        return "volcengine"
    if "deepseek" in p_prov or "deepseek" in r_prov or "deepseek.com" in r_url or "deepseek" in r_url:
        return "deepseek"
    if "dashscope" in p_prov or "dashscope" in r_prov or "dashscope" in r_url or "aliyuncs.com" in r_url:
        return "dashscope"
    if "minimax" in p_prov or "minimax" in r_prov or "minimax" in r_url or "minimaxi" in r_url:
        return "minimax"
    if r_model.startswith(("volcengine:", "ark:")) or any(k in r_model for k in ("doubao", "seed-", "ep-")):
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
        if not isinstance(msg, ModelResponse) or not any(isinstance(p, ThinkingPart) for p in msg.parts):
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


def _find_current_run_suffix_start(msgs: list[ModelMessage], saved_prefix_len: int | None) -> int:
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

    if saved_prefix_len is not None and 0 < saved_prefix_len < n and _is_safe_user_request(saved_prefix_len):
        return saved_prefix_len

    for i, m in enumerate(msgs):
        if not _is_safe_user_request(i):
            continue
        joined = " ".join(
            str(p.content) for p in m.parts if isinstance(p, UserPromptPart) and isinstance(p.content, str)
        )
        if "【画布 L1 焦点节点详情" in joined or "【用户当前消息】" in joined:
            return i

    for i in range(n - 1, -1, -1):
        if _is_safe_user_request(i):
            return i
    return 0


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
            cid_lbl = _escape_memory_guidance_tags(str(item.get("comment_id") or item.get("id") or "").strip()[:64])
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
            src_nid = _escape_memory_guidance_tags(str(item.get("source_node_id") or "").strip()[:64])
            src_lbl = f"来源节点 [{src_t}]" if src_t else (f"来源节点 ({src_nid})" if src_nid else "起点空白处")
            end_pt = item.get("end") or item.get("point_anchor") or {}
            if not isinstance(end_pt, dict):
                end_pt = {}
            end_x = int(_safe_ann_float(end_pt.get("x", 0)))
            end_y = int(_safe_ann_float(end_pt.get("y", 0)))
            dst_t = (
                "目标节点 " + "、".join(f"[{t}]" for t in t_titles)
                if t_titles
                else (f"目标节点 ({target_nid})" if target_nid else f"画布空白坐标 ({end_x}, {end_y})")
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
            target_lbl = f"节点 [{t_titles[0]}]" if t_titles else (f"节点 ({target_nid})" if target_nid else "")
            if pnorm_pct is not None:
                px_pct, py_pct = pnorm_pct
                native_pt = f"，原生坐标：<point>{pnorm_999[0]} {pnorm_999[1]}</point>" if pnorm_999 is not None else ""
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
            ann_body_lines = [ln.lstrip("- ").strip() for ln in ann_blk.splitlines()[1:] if ln.strip()]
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

        s_cids = [str(cid).strip() for cid in list(s.get("comment_ids") or [])[:20] if str(cid or "").strip()]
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
            seg_bits.append("指派审片批注ID: " + "、".join(_escape_memory_guidance_tags(c) for c in s_cids))
        if ann_note_str:
            seg_bits.append("画布标注: " + ann_note_str)
        if att_note_str:
            seg_bits.append("附带文件: " + att_note_str)
        if seg_bits:
            lines.append("- " + " | ".join(seg_bits))

    return lines, steer_focus_ids, steer_transient_nodes
