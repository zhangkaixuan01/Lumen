"""Shared tool runtime helpers: dynamic facade lookups, steer draining, loop breaker & DAG check."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    import app.agents.canvas_agent as _ca

    try:
        await _ca.publish_canvas_event(canvas_id, event)
    except Exception:
        pass


async def emit_step(
    deps: AgentDeps,
    *,
    tool: str,
    summary: str,
    node_ids: list[str] | None = None,
    status: str = "done",
    cursor_pos: dict[str, float] | None = None,
    step_id: int | None = None,
    tool_call_id: str | None = None,
) -> int:
    import app.agents.canvas_agent as _ca

    return await _ca._emit_step(
        deps,
        tool=tool,
        summary=summary,
        node_ids=node_ids,
        status=status,
        cursor_pos=cursor_pos,
        step_id=step_id,
        tool_call_id=tool_call_id,
    )


async def _emit_cost(deps: AgentDeps) -> None:
    await _safe_publish(
        deps.canvas_id,
        CanvasEvent(
            type="run.cost",
            canvas_id=deps.canvas_id,
            run_id=deps.run_id or None,
            thread_id=deps.thread_id,
            data={"run_id": deps.run_id, **deps.cost.to_dict()},
        ),
    )


async def _drain_steers_suffix(deps: AgentDeps) -> str:
    """Atomically drain live mid-run user steer messages (FOR UPDATE session on PG; caller session on SQLite)."""
    import app.agents.canvas_agent as _ca

    if not deps.run_id:
        return ""
    try:
        is_pg = (
            deps.db.bind is not None and getattr(deps.db.bind.dialect, "name", "") == "postgresql"
        )
        if is_pg:
            factory = _ca.get_session_factory()
            async with factory() as sdb:
                stmt = (
                    select(AgentRun)
                    .where(AgentRun.id == deps.run_id)
                    .execution_options(populate_existing=True)
                    .with_for_update()
                )
                run = await sdb.scalar(stmt)
                if run is None:
                    return ""
                state = dict(run.state or {})
                steers: list[dict[str, Any]] = list(state.get("queued_steers") or [])
                if not steers:
                    return ""
                state["queued_steers"] = []
                run.state = state
                flag_modified(run, "state")
                await sdb.commit()
        else:
            run = await deps.db.scalar(
                select(AgentRun)
                .where(AgentRun.id == deps.run_id)
                .execution_options(populate_existing=True)
            )
            if run is None:
                return ""
            state = dict(run.state or {})
            steers = list(state.get("queued_steers") or [])
            if not steers:
                return ""
            state["queued_steers"] = []
            run.state = state
            flag_modified(run, "state")
            await deps.db.commit()
    except Exception:
        return ""
    extra_node_ids: set[str] = set()
    for s in steers:
        for sid in list(s.get("selected_node_ids") or []):
            if sid:
                extra_node_ids.add(str(sid))
        for a in list(s.get("attachments") or []):
            if isinstance(a, dict) and a.get("node_id"):
                extra_node_ids.add(str(a["node_id"]))
    missing_ids = [nid for nid in extra_node_ids if nid not in deps.aliases.id_to_alias]
    if missing_ids and deps.db is not None and deps.canvas_id:
        try:
            new_nds = list(
                (
                    await deps.db.scalars(
                        select(CanvasNode)
                        .where(
                            CanvasNode.canvas_id == deps.canvas_id,
                            CanvasNode.id.in_(missing_ids),
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for n in new_nds:
                deps.aliases.register_node(n)
        except Exception:
            pass

    lines: list[str] = []
    for s in steers:
        txt = str(s.get("content") or "").strip()
        if txt:
            deps.latest_user_text = f"{deps.latest_user_text}\n{txt}".strip()[-4000:]
        sel_labels: list[str] = []
        for raw_sid in list(s.get("selected_node_ids") or []):
            sid_s = str(raw_sid or "").strip()
            if not sid_s:
                continue
            if sid_s not in deps.selected_node_ids:
                deps.selected_node_ids.append(sid_s)
            al = deps.aliases.alias_of(sid_s)
            t_name = deps.aliases.id_to_title.get(sid_s, "")
            sel_labels.append(f"{al}「{t_name}」" if t_name else al)

        att_labels: list[str] = []
        for a in list(s.get("attachments") or [])[:6]:
            if not isinstance(a, dict):
                continue
            deps.attachments.append(a)
            att_idx = len(deps.attachments) - 1
            a_name = str(a.get("name") or a.get("title") or "图片")
            a_mime = str(a.get("mime_type") or "image")
            a_nid = str(a.get("node_id") or "").strip()
            if a_nid and a_nid in deps.aliases.id_to_alias:
                if a_nid not in deps.selected_node_ids:
                    deps.selected_node_ids.append(a_nid)
                al = deps.aliases.alias_of(a_nid)
                nd_title = deps.aliases.id_to_title.get(a_nid, a_name)
                att_labels.append(
                    f"附件 #{att_idx}: {a_name} → 已在画布创建参考节点 {al}「{nd_title}」（无需重复调用 create_node）"
                )
            else:
                att_labels.append(
                    f"附件 #{att_idx}: {a_name} ({a_mime}) → 可用 create_node(attachment_index={att_idx}) 落到画布"
                )

        seg_bits: list[str] = []
        s_anns = [a for a in list(s.get("annotations") or [])[:8] if isinstance(a, dict)]
        if s_anns:
            deps.spatial_annotations.extend(s_anns)
            seg_bits.append(f"附带空间圈选标注 {len(s_anns)} 处")
        if txt:
            seg_bits.append(txt)
        if sel_labels:
            seg_bits.append("新选中节点: " + "、".join(sel_labels))
        if att_labels:
            seg_bits.append("附带文件: " + "；".join(att_labels))
        if seg_bits:
            lines.append("- " + " | ".join(seg_bits))

    if not lines:
        return ""
    reset_loop_breaker(deps)
    return "\n\n【用户中途插话（请立即优先响应并在下一步调整）】\n" + "\n".join(lines)


TRANSPARENT_LOOP_TOOLS: frozenset[str] = frozenset({"ui_action", "save_memory"})
LOOP_REMINDER_THRESHOLDS: tuple[int, int, int] = (3, 5, 8)
_ARGS_PREVIEW_CHARS = 500


def reset_loop_breaker(deps: AgentDeps) -> None:
    """Reset the consecutive repeat-tool chain (e.g. on user steer or generation wakeup)."""
    deps.repeat_tool_key = ""
    deps.repeat_tool_count = 0
    deps.recent_op_signatures.clear()


def _sort_json_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_sort_json_value(v) for v in value]
    if isinstance(value, tuple):
        return [_sort_json_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _sort_json_value(value[k]) for k in sorted(value.keys(), key=str)}
    return value


def canonicalize_tool_args(args_payload: Any) -> str:
    """Canonicalize tool arguments via recursive key sorting."""
    return json.dumps(
        _sort_json_value(args_payload),
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _preview_canonical_args(canonical: str, cap: int = _ARGS_PREVIEW_CHARS) -> str:
    if len(canonical) <= cap:
        return canonical
    return f"{canonical[:cap]}… (+{len(canonical) - cap} more chars)"


def _build_detailed_repeat_warning(tool_name: str, count: int, canonical: str) -> str:
    preview = _preview_canonical_args(canonical)
    return (
        "【系统升级警告：检测到连续重复工具调用】\n"
        f"- tool: {tool_name}\n"
        f"- consecutive_calls: {count}\n"
        f"- arguments: {preview}\n"
        "重复相同调用未产生新进展。请勿继续使用完全相同的参数调用该工具；"
        "请仔细核对最新返回结果与画布状态，改换参数/方案，或直接向用户总结交付。"
    )


def _check_loop_breaker(
    deps: AgentDeps,
    tool_name: str,
    args_payload: Any,
    *,
    is_mutating: bool = True,
) -> str | None:
    """`[3, 5, 8]` escalating repeat-tool guard ported from `deepseek-harness`:
    - `ui_action` & `save_memory` are transparent (neither increment nor reset the chain).
    - Counts 3 and 5 NEVER set `deps.loop_breaker_triggered` so the model gets turns to self-correct.
    - Count `>= 8` sets `deps.loop_breaker_triggered = True` to conclude the run safely.
    """
    if tool_name in TRANSPARENT_LOOP_TOOLS:
        return None

    canonical = canonicalize_tool_args(args_payload)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    sig = f"{tool_name}:{digest}"
    deps.recent_op_signatures.append(sig)
    if len(deps.recent_op_signatures) > 10:
        deps.recent_op_signatures = deps.recent_op_signatures[-10:]

    chain_key = json.dumps([tool_name, canonical], ensure_ascii=False)
    if deps.repeat_tool_key == chain_key:
        deps.repeat_tool_count += 1
    else:
        deps.repeat_tool_key = chain_key
        deps.repeat_tool_count = 1

    count = deps.repeat_tool_count
    t_gentle, t_detailed, t_break = LOOP_REMINDER_THRESHOLDS

    if count >= t_break:
        deps.loop_breaker_triggered = True
        return (
            f"检测到连续 {count} 次完全相同的重复调用，已自动熔断停止。\n"
            + _build_detailed_repeat_warning(tool_name, count, canonical)
        )

    if count >= t_detailed:
        if is_mutating or count == t_detailed:
            return _build_detailed_repeat_warning(tool_name, count, canonical)
        return None

    if count >= t_gentle:
        gentle_msg = (
            "【系统提醒：你已连续 3 次使用完全相同的参数调用该工具。"
            "请仔细分析上一步返回结果，换一种参数/思路或直接总结交付，切勿原地重复调用。】"
        )
        if is_mutating or count == t_gentle:
            return gentle_msg
        return None

    return None


def _has_dag_cycle(tasks: list[TaskItem]) -> bool:
    batch_ids = {t.id for t in tasks}
    indeg: dict[str, int] = {t.id: 0 for t in tasks}
    adj: dict[str, list[str]] = defaultdict(list)
    for t in tasks:
        for dep in list(t.depends_on or []):
            if dep in batch_ids:
                adj[dep].append(t.id)
                indeg[t.id] += 1
    q: deque[str] = deque([tid for tid, d in indeg.items() if d == 0])
    visited = 0
    while q:
        cur = q.popleft()
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    return visited != len(tasks)
