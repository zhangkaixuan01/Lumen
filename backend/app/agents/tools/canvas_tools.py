"""Canvas graph manipulation, deep node inspection, and lightweight client UI action tools."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic_ai import RunContext, ToolReturn
from sqlalchemy import select

from app.agents.aliases import is_group_node
from app.agents.canvas_ops import _as_str_list, execute_canvas_ops_batch
from app.agents.deps import AgentDeps
from app.agents.perception import perceive_media_nodes_for_agent
from app.agents.tools.common import (
    _check_loop_breaker,
    _drain_steers_suffix,
    _safe_publish,
    emit_step,
)
from app.core.events import CanvasEvent
from app.models.canvas import Canvas, CanvasEdge, CanvasNode

_CLOSING_EXT_TAG_RE = re.compile(r"</\s*external_content\s*>", re.IGNORECASE)


def _escape_external_content(text: str) -> str:
    return _CLOSING_EXT_TAG_RE.sub("&lt;/external_content&gt;", text or "")


async def canvas_ops(ctx: RunContext[AgentDeps], ops: list[dict[str, Any]]) -> str:
    """批量执行画布操作（最多 40 项，单事务提交）。支持：
        - create_node: {op:"create_node", ref?, node_type:"text"|"image"|"video"|"audio", \
title, text?, prompt?, model?, params?, placement?:"right_of"|"left_of"|"below"|"above"|\
"in_group"|"near_selection"|"at_anchor"|"in_view", anchor?, attachment_index?, asset_id?, \
card_color?, pin_color?}
        - update_node: {op:"update_node", target, title?, text?, prompt?, model?, params?, card_color?}
        - duplicate_node: {op:"duplicate_node", target, ref?, title?, placement?}
        - move_nodes: {op:"move_nodes", targets:[], placement?, anchor?, dx?, dy?}
        - delete_nodes: {op:"delete_nodes", targets:[], delete_members?:false}（空节点直接删，有内容节点弹确认卡片）
        - connect / disconnect: {op:"connect"|"disconnect", source, target}
        - group / ungroup / update_group: {op:"group", ref?, title, color?, members:[]} / \
{op:"ungroup", target} / {op:"update_group", target, title?, color?, add_members?:[], remove_members?:[]}
        - auto_layout: {op:"auto_layout", mode:"flow"|"grid"|"row", targets?:[], group?}
        - set_active_version / split_version: {op:"set_active_version"|"split_version", target, version, ref?, title?}
        - lock / pin: {op:"lock", targets:[], locked?:bool} / {op:"pin", target, color|colors}
        - add_comment / resolve_comment: {op:"add_comment", text, target?} / {op:"resolve_comment", comment_id}
        - save_to_assets: {op:"save_to_assets", target, title?}
        - apply_template: {op:"apply_template", template_id?, query?}
        - upsert_character_card: {op:"upsert_character_card", name, scope?:"canvas"|"project", \
role_tag?, description?, negative_prompt?, voice_id?, source_nodes?:[], reference_image_urls?:[]}
        - export_rough_cut: {op:"export_rough_cut", ref?, video_targets?:[], group?, \
audio_target?, subtitle_target?, resolution?:"720p"|"1080p", title?}
        - rename_canvas: {op:"rename_canvas", title}
        """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    deps.canvas_ops_in_flight += 1
    deps.canvas_ops_idle_event.clear()
    try:
        async with deps.op_lock:
            breaker = _check_loop_breaker(deps, "canvas_ops", ops)
            if breaker:
                return breaker
            res = await execute_canvas_ops_batch(
                deps=deps,
                ops=ops,
                tool_call_id=tc_id,
            )
            if not res.get("ok"):
                await emit_step(
                    deps,
                    tool="canvas_ops",
                    summary=f"画布操作未生效：{str(res.get('error') or '')[:32]}",
                    status="error",
                    tool_call_id=tc_id,
                )
                return f"画布操作失败：{res.get('error', '未知错误')}"
            await emit_step(
                deps,
                tool="canvas_ops",
                summary=str(res.get("summary") or "画布操作"),
                node_ids=list(res.get("node_ids") or []),
                cursor_pos=res.get("cursor_pos"),
                tool_call_id=tc_id,
            )
            steer = await _drain_steers_suffix(deps)
            return str(res.get("results_text") or "") + steer
    finally:
        deps.canvas_ops_in_flight = max(0, deps.canvas_ops_in_flight - 1)
        if deps.canvas_ops_in_flight == 0:
            deps.canvas_ops_idle_event.set()


async def inspect(
    ctx: RunContext[AgentDeps],
    targets: list[str],
    detail: Literal[
        "full_text", "versions", "image", "group_members", "upstream", "comments"
    ] = "full_text",
    offset: int = 0,
    limit: int = 3000,
) -> Any:
    """按需深读画布节点/分组的详细内容：
    - full_text: 读取完整正文或提示词（支持 offset/limit 分页）
    - versions: 查看所有历史版本列表
    - image: 查看图像原图（flash 直接返回视觉原图，v4-pro 返回高精度画面描述）
    - group_members: 查看分组内的所有成员节点及位置摘要
    - upstream: 查看节点的所有上游连线节点
    - comments: 查看节点关联或全画布的批注列表
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    reminder = _check_loop_breaker(
        deps,
        "inspect",
        {"targets": targets, "detail": detail, "offset": offset, "limit": limit},
        is_mutating=False,
    )
    if deps.loop_breaker_triggered and reminder:
        return reminder

    def _with_reminder(body: str) -> str:
        return f"{body}\n\n{reminder}" if reminder else body

    async with deps.op_lock:
        db = deps.db
        resolved_nodes: list[CanvasNode] = []
        for tok in _as_str_list(targets)[:8]:
            nid = deps.aliases.resolve(tok)
            if nid:
                nd = await db.scalar(
                    select(CanvasNode)
                    .where(CanvasNode.id == nid, CanvasNode.canvas_id == deps.canvas_id)
                    .execution_options(populate_existing=True)
                )
                if nd is not None:
                    resolved_nodes.append(nd)

        if detail == "comments":
            canvas = await db.scalar(
                select(Canvas)
                .where(Canvas.id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
            cmts = list((canvas.settings or {}).get("comments") or []) if canvas else []
            filter_ids = {n.id for n in resolved_nodes}
            matched = [c for c in cmts if (not filter_ids or c.get("node_id") in filter_ids)]
            await emit_step(
                deps,
                tool="inspect",
                summary="查看画布批注",
                node_ids=list(filter_ids),
                tool_call_id=tc_id,
            )
            if not matched:
                return _with_reminder("暂无匹配的批注。")
            lines = [
                f"- [{c.get('id')}] {'(已解决)' if c.get('resolved') else '(待处理)'} {c.get('text', '')}"
                for c in matched[:30]
            ]
            return _with_reminder(
                "<external_content type='canvas_comments' untrusted='true'>\n"
                + _escape_external_content("\n".join(lines))
                + "\n</external_content>"
            )

        if not resolved_nodes:
            return _with_reminder("未找到对应的画布节点或分组。")

        touched = [n.id for n in resolved_nodes]
        if detail == "image":
            bundle = await perceive_media_nodes_for_agent(
                db=db,
                nodes=resolved_nodes,
                models=deps.models,
                storage=deps.storage,
                agent_model_spec=deps.agent_model,
                requester_user_id=deps.requester_user_id,
                aliases=deps.aliases,
            )
            await emit_step(
                deps,
                tool="inspect",
                summary=f"查看 {len(resolved_nodes)} 个媒体节点画面",
                node_ids=touched,
                tool_call_id=tc_id,
            )
            steer = await _drain_steers_suffix(deps)
            raw_ctx = _escape_external_content(
                bundle.context_block or "所选节点暂无可查看的媒体图片。"
            )
            text_out = _with_reminder(
                f"<external_content type='canvas_media' untrusted='true'>\n"
                f"{raw_ctx}\n</external_content>{steer}"
            )
            if bundle.binary_images:
                return ToolReturn(
                    return_value=text_out,
                    content=bundle.binary_images,
                )
            return text_out

        lines_out: list[str] = []
        safe_off = max(0, int(offset or 0))
        safe_lim = max(200, min(8000, int(limit or 3000)))
        for nd in resolved_nodes:
            al = deps.aliases.alias_of(nd.id)
            out = dict(nd.output or {})
            cfg = dict(nd.config or {})
            if detail == "full_text":
                body = str(out.get("text") or cfg.get("prompt") or "")
                start = min(safe_off, len(body))
                chunk = body[start : start + safe_lim]
                more = (
                    f"（总长 {len(body)} 字，已显示 {start}~{start + len(chunk)}）"
                    if len(body) > len(chunk)
                    else ""
                )
                lines_out.append(f"### {al}「{nd.title}」{more}\n{chunk or '(空)'}")
            elif detail == "versions":
                vers = list(out.get("versions") or [])
                if not vers:
                    lines_out.append(f"- {al}「{nd.title}」暂无历史版本")
                else:
                    cur_ver = int(nd.version or 1)
                    v_lines = [
                        f"  - v{v.get('version')} "
                        f"{'[当前]' if int(v.get('version') or 0) == cur_ver else ''}: "
                        f"prompt={str(v.get('prompt') or '')[:100]} | "
                        f"url={str(v.get('url') or '')[:60]}"
                        for v in vers[-12:]
                    ]
                    lines_out.append(f"### {al}「{nd.title}」历史版本：\n" + "\n".join(v_lines))
            elif detail == "group_members":
                if not is_group_node(nd):
                    lines_out.append(f"- {al}「{nd.title}」不是分组")
                    continue
                mids = list(cfg.get("member_node_ids") or [])
                members = (
                    list(
                        (
                            await db.scalars(
                                select(CanvasNode).where(
                                    CanvasNode.canvas_id == deps.canvas_id,
                                    CanvasNode.id.in_(mids),
                                )
                            )
                        ).all()
                    )
                    if mids
                    else []
                )
                m_lines = [
                    f"  - {deps.aliases.alias_of(m.id)} "
                    f"({m.node_type}, {m.status}, ({int(m.position_x)},{int(m.position_y)})) "
                    f"「{m.title}」"
                    for m in members
                ]
                lines_out.append(
                    f"### 分组 {al}「{nd.title}」成员（{len(members)} 个）：\n"
                    + ("\n".join(m_lines) or "  (空组)")
                )
            elif detail == "upstream":
                edges = list(
                    (
                        await db.scalars(
                            select(CanvasEdge).where(
                                CanvasEdge.canvas_id == deps.canvas_id,
                                CanvasEdge.target_node_id == nd.id,
                            )
                        )
                    ).all()
                )
                src_ids = [e.source_node_id for e in edges]
                srcs = (
                    list(
                        (
                            await db.scalars(
                                select(CanvasNode).where(
                                    CanvasNode.canvas_id == deps.canvas_id,
                                    CanvasNode.id.in_(src_ids),
                                )
                            )
                        ).all()
                    )
                    if src_ids
                    else []
                )
                s_lines = []
                for s in srcs:
                    s_out = s.output or {}
                    s_desc = str(
                        s_out.get("media_caption") or s_out.get("text") or s.summary or ""
                    )[:160]
                    s_al = deps.aliases.alias_of(s.id)
                    s_lines.append(f"  - {s_al} ({s.node_type}, {s.status})「{s.title}」: {s_desc}")
                lines_out.append(
                    f"### {al}「{nd.title}」上游节点：\n" + ("\n".join(s_lines) or "  (无上游)")
                )

        await emit_step(
            deps,
            tool="inspect",
            summary=f"深读 {len(resolved_nodes)} 个节点 ({detail})",
            node_ids=touched,
            tool_call_id=tc_id,
        )
        steer = await _drain_steers_suffix(deps)
        return _with_reminder(
            "<external_content type='canvas_node_detail' untrusted='true'>\n"
            + _escape_external_content("\n\n".join(lines_out))
            + "\n</external_content>"
            + steer
        )


def _normalize_spec_questions(raw_questions: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, q in enumerate((raw_questions or [])[:4]):
        if not isinstance(q, dict):
            continue
        qid = str(q.get("id") or f"q{idx + 1}").strip()[:40] or f"q{idx + 1}"
        header = str(q.get("header") or q.get("title") or f"规格 {idx + 1}").strip()[:24]
        question_txt = str(q.get("question") or q.get("prompt") or header).strip()[:160]
        multi_select = bool(q.get("multi_select") or q.get("multiSelect") or False)
        raw_opts = q.get("options")
        clean_opts: list[dict[str, str]] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts[:6]:
                if isinstance(opt, dict):
                    lbl = str(opt.get("label") or opt.get("value") or "").strip()[:60]
                    desc = str(opt.get("description") or "").strip()[:120]
                else:
                    lbl = str(opt or "").strip()[:60]
                    desc = ""
                if lbl:
                    clean_opts.append({"label": lbl, "description": desc})
        if question_txt and clean_opts:
            normalized.append(
                {
                    "id": qid,
                    "header": header or f"规格 {idx + 1}",
                    "question": question_txt,
                    "multi_select": multi_select,
                    "options": clean_opts,
                }
            )
    return normalized


async def ui_action(
    ctx: RunContext[AgentDeps],
    kind: Literal[
        "focus_viewport",
        "suggest_replies",
        "ask_specs",
        "present_deliverables",
        "compare_candidates",
        "download_zip",
        "open_preview",
        "open_settings",
    ],
    targets: list[str] | None = None,
    options: list[str] | None = None,
    questions: list[dict[str, Any]] | None = None,
    label: str = "",
    highlight: bool = True,
) -> str:
    """客户端轻量交互：
    - focus_viewport: 将发起人当前标签页平滑聚焦到指定节点/分组（受 3 秒操作保护规则约束）
    - suggest_replies: 在本轮回复末尾展示 2~3 个一键可点快捷选项（options）
    - ask_specs: 在昂贵批量生成前展示结构化规格确认卡片（questions，最多 4 题，
      每题含 {id, header, question, multi_select, options:[{label, description}]}）
    - compare_candidates: 展示多方案 A/B 比稿选片卡片（targets 支持候选节点或分组别名自动展开，
      options 可附各方案看点简述）
    - present_deliverables: 展示最终核心成片交付画廊卡片（targets，1~6 个成品节点别名）
    - download_zip / open_preview / open_settings: 在消息下方附带可点击的动作按钮
    """
    deps = ctx.deps
    _check_loop_breaker(deps, "ui_action", {"kind": kind})
    resolved_ids = [nid for tok in _as_str_list(targets) if (nid := deps.aliases.resolve(tok))]
    if kind == "focus_viewport":
        if not resolved_ids:
            return "未指定有效的聚焦目标。"
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.viewport",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={
                    "requester_user_id": deps.requester_user_id,
                    "client_id": deps.client_id,
                    "node_ids": resolved_ids,
                    "highlight": highlight,
                    "label": label or "查看目标节点",
                },
            ),
        )
        return f"已向发起人发送视口聚焦建议（{len(resolved_ids)} 个目标）。"

    if kind == "suggest_replies":
        clean_opts = [str(o).strip()[:40] for o in _as_str_list(options) if str(o).strip()][:4]
        if not clean_opts:
            return "快捷选项为空，已忽略。"
        deps.suggestions = clean_opts
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.client_action",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={
                    "run_id": deps.run_id,
                    "action": "suggest_replies",
                    "options": clean_opts,
                },
            ),
        )
        return f"已附加 {len(clean_opts)} 个快捷回复芯片。"

    if kind == "ask_specs":
        normalized_questions = _normalize_spec_questions(questions)
        if not normalized_questions:
            return "规格确认问题列表为空或格式无效，已忽略。"
        spec_payload: dict[str, Any] = {
            "run_id": deps.run_id,
            "action": "ask_specs",
            "node_ids": [],
            "label": label or "确认创作规格",
            "questions": normalized_questions,
        }
        deps.client_actions = [
            a for a in deps.client_actions if a.get("action") != "ask_specs"
        ]
        deps.client_actions.append(spec_payload)
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.client_action",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=spec_payload,
            ),
        )
        return f"已展示结构化规格确认卡片（共 {len(normalized_questions)} 项待确认规格）。"

    if kind == "compare_candidates":
        cand_ids: list[str] = []
        if resolved_ids and deps.db is not None:
            rows = list(
                (
                    await deps.db.scalars(
                        select(CanvasNode)
                        .where(
                            CanvasNode.canvas_id == deps.canvas_id,
                            CanvasNode.id.in_(resolved_ids),
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            by_nid = {n.id: n for n in rows}
            for nid in resolved_ids:
                nd = by_nid.get(nid)
                if nd is None:
                    continue
                if is_group_node(nd):
                    for mid in list((nd.config or {}).get("member_node_ids") or []):
                        ms = str(mid or "").strip()
                        if ms and ms not in cand_ids:
                            cand_ids.append(ms)
                elif nid not in cand_ids:
                    cand_ids.append(nid)
        elif resolved_ids:
            cand_ids = list(dict.fromkeys(resolved_ids))
        cand_ids = cand_ids[:6]
        if len(cand_ids) < 1:
            return "未指定有效的候选方案节点，已忽略。"

        clean_notes = [str(o).strip()[:80] for o in _as_str_list(options) if str(o).strip()][:6]
        cmp_payload: dict[str, Any] = {
            "run_id": deps.run_id,
            "action": "compare_candidates",
            "node_ids": cand_ids,
            "label": label or "多方案比稿选片",
            **({"options": clean_notes} if clean_notes else {}),
        }
        deps.client_actions = [
            a for a in deps.client_actions if a.get("action") != "compare_candidates"
        ]
        deps.client_actions.append(cmp_payload)
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.client_action",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=cmp_payload,
            ),
        )
        return f"已展示多方案比稿选片卡片（共 {len(cand_ids)} 项候选方案）。"

    if kind == "present_deliverables":
        deliv_ids = list(dict.fromkeys(resolved_ids))[:6]
        if not deliv_ids:
            return "未指定有效的最终成片交付节点，已忽略。"
        deliv_payload: dict[str, Any] = {
            "run_id": deps.run_id,
            "action": "present_deliverables",
            "node_ids": deliv_ids,
            "label": label or "最终成片交付",
        }
        deps.client_actions = [
            a for a in deps.client_actions if a.get("action") != "present_deliverables"
        ]
        deps.client_actions.append(deliv_payload)
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.client_action",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=deliv_payload,
            ),
        )
        return f"已展示最终成片交付卡片（共 {len(deliv_ids)} 项成果）。"

    act_payload = {
        "run_id": deps.run_id,
        "action": kind,
        "node_ids": resolved_ids,
        "label": label
        or {
            "download_zip": "打包下载选中作品",
            "open_preview": "全屏预览作品",
            "open_settings": "打开个人设置",
        }.get(kind, kind),
    }
    if not any(
        a.get("action") == kind and list(a.get("node_ids") or []) == resolved_ids
        for a in deps.client_actions
    ):
        deps.client_actions.append(act_payload)
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.client_action",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=act_payload,
            ),
        )
    return f"已在界面添加操作卡片「{act_payload['label']}」。"
