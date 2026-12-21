"""Invariant Zone-1 `mcp_call` bridge tool for personal BYOK Remote HTTP MCP Connectors.

Preserves 100% DeepSeek KV prefix-cache hit rate across users & turns by keeping a single static
meta-tool in Zone 1 while injecting per-user enabled connector summaries in Zone 4 (0 tokens when
no connectors are enabled).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from typing import Any, Literal

from pydantic_ai import RunContext
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.agents.tools.common import (
    _check_loop_breaker,
    _drain_steers_suffix,
    _safe_publish,
    check_mid_turn_probe_write_block,
    emit_step,
)
from app.agents.tools.search_tools import _escape_external_content, _persist_tool_run_state
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.mcp.client import MCPToolExecutionResult, execute_mcp_tool_call, validate_tool_call_arguments
from app.mcp.security import (
    MAX_ENABLED_CONNECTORS_PER_USER,
    MAX_MCP_TOOL_CALLS_PER_RUN,
    TOOL_NAME_RE,
    MCPSecurityError,
)
from app.models.mcp_connector import UserMcpConnector

_CLEAN_TITLE_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")

ZONE4_MCP_DIRECTORY_HEADER = (
    "已启用个人外部 MCP 连接器（仅当用户明确需要拉取外部文档/网页/设计稿或回写归档时按需使用；"
    '调用前先用 `mcp_call(action="inspect_tools", connector="标识")` 查看参数 Schema）：'
)


def _clean_inline_label(text: str, *, max_len: int = 40) -> str:
    cleaned = _CLEAN_TITLE_RE.sub(" ", str(text or "")).strip()
    cleaned = _escape_external_content(cleaned)
    return cleaned[:max_len]


async def load_active_user_mcp_connectors(
    db: AsyncSession | None,
    requester_user_id: str | None,
    *,
    connector_ids_filter: Sequence[str] | None = None,
) -> list[UserMcpConnector]:
    """Load enabled personal MCP connectors strictly belonging to `requester_user_id`."""
    uid = (requester_user_id or "").strip()
    if db is None or not uid:
        return []
    rows = list(
        (
            await db.scalars(
                select(UserMcpConnector)
                .where(
                    UserMcpConnector.user_id == uid,
                    UserMcpConnector.is_enabled.is_(True),
                )
                .order_by(UserMcpConnector.created_at.asc())
                .limit(MAX_ENABLED_CONNECTORS_PER_USER)
            )
        ).all()
    )
    if connector_ids_filter is not None:
        allowed_exact = {str(x).strip() for x in connector_ids_filter if str(x or "").strip()}
        allowed_lower = {x.lower() for x in allowed_exact}
        rows = [
            r
            for r in rows
            if r.id in allowed_exact or (r.slug or "").lower() in allowed_lower
        ]
    return rows


def render_zone4_mcp_connectors_block(connectors: Sequence[UserMcpConnector]) -> str:
    """Render compact Zone-4 directory for enabled MCP connectors (returns `""` when empty)."""
    if not connectors:
        return ""

    mode_labels = {
        "read_only": "只读",
        "confirm_writes": "读取自动/写入需确认",
        "auto": "读写自动",
    }
    lines: list[str] = []
    for conn in connectors:
        tools_by_name = {
            str(t.get("name")): t
            for t in list(conn.tools_snapshot or [])
            if isinstance(t, dict) and TOOL_NAME_RE.fullmatch(str(t.get("name") or ""))
        }
        enabled_names = [
            str(nm)
            for nm in list(conn.enabled_tool_names or [])
            if str(nm) in tools_by_name
        ]
        if conn.permission_mode == "read_only":
            enabled_names = [
                nm for nm in enabled_names if tools_by_name[nm].get("access_kind") == "read"
            ]
        safe_name = _clean_inline_label(conn.name, max_len=40)
        mode_badge = mode_labels.get(conn.permission_mode, "读取自动/写入需确认")
        if not enabled_names:
            lines.append(f"- {conn.slug}「{safe_name}」[{mode_badge}] (暂未启用具体工具)")
            continue
        formatted_tools: list[str] = []
        for nm in enabled_names[:20]:
            is_write = tools_by_name[nm].get("access_kind") != "read"
            if is_write and conn.permission_mode == "confirm_writes":
                formatted_tools.append(f"{nm}(需确认)")
            else:
                formatted_tools.append(nm)
        more_sfx = f" 等 {len(enabled_names)} 个" if len(enabled_names) > 20 else ""
        lines.append(
            f"- {conn.slug}「{safe_name}」[{mode_badge}] 可用工具: "
            + ", ".join(formatted_tools)
            + more_sfx
        )

    if not lines:
        return ""
    return f"{ZONE4_MCP_DIRECTORY_HEADER}\n" + "\n".join(lines)


def _snapshot_connector(conn: UserMcpConnector) -> UserMcpConnector:
    """Create a detached transient value copy of `UserMcpConnector` safe for lock-free Phase-2 I/O."""
    return UserMcpConnector(
        id=conn.id,
        user_id=conn.user_id,
        slug=conn.slug,
        name=conn.name,
        preset_key=conn.preset_key,
        transport=conn.transport,
        endpoint_url=conn.endpoint_url,
        auth_type=conn.auth_type,
        auth_header_name=conn.auth_header_name,
        auth_token_encrypted=conn.auth_token_encrypted,
        custom_headers_encrypted=conn.custom_headers_encrypted,
        permission_mode=conn.permission_mode,
        is_enabled=conn.is_enabled,
        tools_snapshot=list(conn.tools_snapshot or []),
        enabled_tool_names=list(conn.enabled_tool_names or []),
    )


async def mcp_call_tool(
    ctx: RunContext[AgentDeps],
    action: Literal["inspect_tools", "call_tool"],
    connector: str,
    tool: str = "",
    arguments: dict[str, Any] | None = None,
) -> str:
    """调用当前用户已启用的个人远端 MCP 连接器（如飞书、Notion、Figma、Firecrawl 或自定义 HTTPS MCP）。
    - `action="inspect_tools"`：零网络开销查看指定 `connector`（可附 `tool` 过滤）已启用工具的参数 JSON Schema；
    - `action="call_tool"`：执行指定 `connector` 的 `tool`（传入 `arguments` 字典）；\
若工具返回外部图片/音频会自动转存为可直接放入 `canvas_ops` `create_node` 的画布媒体 URL，\
写入类工具在确认模式下会自动弹出用户确认卡。
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
    clean_action = (action or "").strip().lower()
    clean_conn = (connector or "").strip().lower()
    clean_tool = (tool or "").strip()
    loop_args = {
        "action": clean_action,
        "connector": clean_conn,
        "tool": clean_tool,
        "arguments": arguments or {},
    }

    reminder: str | None = None
    loop_checked = False

    def _ensure_loop_breaker(*, is_mutating: bool) -> str | None:
        nonlocal reminder, loop_checked
        if not loop_checked:
            loop_checked = True
            reminder = _check_loop_breaker(
                deps,
                "mcp_call",
                loop_args,
                is_mutating=is_mutating,
            )
        return reminder

    def _with_reminder(msg: str) -> str:
        return f"{msg}\n\n{reminder}" if reminder else msg

    # --- Phase 1: serialize DB & AgentDeps mutations under `deps.op_lock` ---
    async with deps.op_lock:
        if clean_action == "call_tool" and tc_id and tc_id in deps.executed_tool_calls:
            return deps.executed_tool_calls[tc_id]

        if clean_action not in ("inspect_tools", "call_tool"):
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder('不支持的 action，请传入 "inspect_tools" 或 "call_tool"。')

        uid = (deps.requester_user_id or "").strip()
        if not uid or deps.db is None:
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder("当前运行上下文未绑定个人账号，无法调用个人外部 MCP 连接器。")

        if not clean_conn:
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder("请指定目标连接器标识（connector）。")

        conn = await deps.db.scalar(
            select(UserMcpConnector).where(
                UserMcpConnector.user_id == uid,
                or_(
                    func.lower(UserMcpConnector.slug) == clean_conn,
                    UserMcpConnector.id == (connector or "").strip(),
                ),
            )
        )
        if conn is None:
            conn = await deps.db.scalar(
                select(UserMcpConnector)
                .where(
                    UserMcpConnector.user_id == uid,
                    func.lower(UserMcpConnector.name) == clean_conn,
                )
                .order_by(
                    UserMcpConnector.is_enabled.desc(),
                    UserMcpConnector.created_at.asc(),
                )
                .limit(1)
            )
        safe_req_conn = _clean_inline_label(connector)
        if conn is None:
            active_list = await load_active_user_mcp_connectors(
                deps.db, uid, connector_ids_filter=deps.mcp_connector_ids
            )
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            if not active_list:
                return _with_reminder(
                    f"未找到连接器「{safe_req_conn}」，且当前账号尚未启用任何外部 MCP 连接器"
                    "（可引导用户在「设置 → 连接器」添加启用）。"
                )
            avail = ", ".join(f"{c.slug}({_clean_inline_label(c.name)})" for c in active_list)
            return _with_reminder(
                f"未找到连接器「{safe_req_conn}」；当前已启用的连接器有：{avail}。"
            )

        conn_label = _clean_inline_label(conn.name)
        allowed_exact = (
            {str(x).strip() for x in deps.mcp_connector_ids if str(x or "").strip()}
            if deps.mcp_connector_ids is not None
            else None
        )
        allowed_lower = {x.lower() for x in allowed_exact} if allowed_exact is not None else None
        if not conn.is_enabled or (
            allowed_exact is not None
            and allowed_lower is not None
            and conn.id not in allowed_exact
            and (conn.slug or "").lower() not in allowed_lower
        ):
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder(
                f"连接器「{conn_label}」({conn.slug}) 当前处于关闭状态，请提示用户开启后再调用。"
            )

        tools_by_name: dict[str, dict[str, Any]] = {}
        for raw_t in list(conn.tools_snapshot or []):
            if not isinstance(raw_t, dict):
                continue
            t_nm = str(raw_t.get("name") or "").strip()
            if TOOL_NAME_RE.fullmatch(t_nm):
                tools_by_name[t_nm] = raw_t

        enabled_names = [
            str(nm)
            for nm in list(conn.enabled_tool_names or [])
            if str(nm) in tools_by_name
        ]
        if conn.permission_mode == "read_only":
            enabled_names = [
                nm for nm in enabled_names if tools_by_name[nm].get("access_kind") == "read"
            ]

        if not enabled_names:
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder(
                f"连接器「{conn_label}」当前没有已启用且符合权限策略的工具，"
                "请提示用户在「设置 → 连接器」同步并勾选工具。"
            )

        # --- Branch 1: inspect_tools (0 outbound network calls) ---
        if clean_action == "inspect_tools":
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            target_names = (
                [nm for nm in enabled_names if nm == clean_tool]
                if clean_tool
                else enabled_names
            )
            if not target_names:
                return _with_reminder(
                    f"连接器「{conn_label}」中未启用工具 `{clean_tool}`；"
                    f"可用工具：{', '.join(enabled_names)}。"
                )
            schema_entries: list[str] = []
            for nm in target_names:
                t_meta = tools_by_name[nm]
                ak = "read" if t_meta.get("access_kind") == "read" else "write"
                policy_tag = (
                    "只读自动"
                    if ak == "read"
                    else (
                        "写入需用户卡片确认"
                        if conn.permission_mode == "confirm_writes"
                        else "写入自动"
                    )
                )
                desc = _escape_external_content(str(t_meta.get("description") or ""))
                schema_str = _escape_external_content(
                    json.dumps(t_meta.get("input_schema") or {}, ensure_ascii=False)
                )
                schema_entries.append(
                    f"- tool: {nm} [{policy_tag}]\n"
                    f"  description: {desc or '(无描述)'}\n"
                    f"  input_schema: {schema_str}"
                )
            body = "\n".join(schema_entries)
            out = (
                f"<external_content type='mcp_schema' source='mcp:{conn.slug}' untrusted='true'>\n"
                f"连接器「{conn_label}」({conn.slug}) 工具参数定义：\n"
                f"{body}\n"
                f"</external_content>"
            )
            steers = await _drain_steers_suffix(deps)
            return f"{_with_reminder(out)}{steers}"

        # --- Branch 2: call_tool ---
        if not clean_tool:
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder(
                f"调用 `call_tool` 必须传入目标 `tool` 名称；"
                f"连接器「{conn_label}」可用工具：{', '.join(enabled_names)}。"
            )
        if not TOOL_NAME_RE.fullmatch(clean_tool):
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder("目标工具名称包含非法字符。")

        if clean_tool not in tools_by_name:
            brk = _ensure_loop_breaker(is_mutating=False)
            if deps.loop_breaker_triggered and brk:
                return brk
            return _with_reminder(
                f"连接器「{conn_label}」不存在工具 `{clean_tool}`；"
                f"可用工具：{', '.join(enabled_names)}。"
            )

        t_meta = tools_by_name[clean_tool]
        access_kind = "read" if t_meta.get("access_kind") == "read" else "write"
        brk = _ensure_loop_breaker(
            is_mutating=(clean_action == "call_tool" and access_kind != "read")
        )
        if deps.loop_breaker_triggered and brk:
            return brk

        if conn.permission_mode == "read_only" and access_kind != "read":
            return _with_reminder(
                f"安全拦截：连接器「{conn_label}」处于只读沙箱模式，"
                f"不允许调用写入/变更类工具 `{clean_tool}`。"
            )
        if clean_tool not in enabled_names:
            return _with_reminder(
                f"工具 `{clean_tool}` 未在连接器「{conn_label}」的启用白名单中；"
                f"当前已启用：{', '.join(enabled_names)}。"
            )

        try:
            clean_args = validate_tool_call_arguments(arguments)
        except MCPSecurityError as exc:
            return _with_reminder(f"参数校验未通过：{exc}")

        total_mcp_calls = deps.mcp_tool_calls_count + sum(
            1
            for c in deps.pending_confirmations
            if isinstance(c, dict)
            and c.get("kind") == "mcp_tool_call"
            and c.get("status") != "cancelled"
        )
        if total_mcp_calls >= MAX_MCP_TOOL_CALLS_PER_RUN:
            return _with_reminder(
                f"本轮对话调用外部 MCP 连接器次数已达上限（{MAX_MCP_TOOL_CALLS_PER_RUN} 次），"
                "请基于已有结果整理交付。"
            )

        # L5 HITL Egress Gate: suspend external write inside `pending_confirmations` without network I/O
        if conn.permission_mode == "confirm_writes" and access_kind == "write":
            canonical_args = json.dumps(clean_args, ensure_ascii=False, sort_keys=True)
            existing_cfm = next(
                (
                    c
                    for c in deps.pending_confirmations
                    if isinstance(c, dict)
                    and c.get("kind") == "mcp_tool_call"
                    and c.get("status") == "pending"
                    and c.get("connector_id") == conn.id
                    and c.get("tool_name") == clean_tool
                    and json.dumps(c.get("arguments") or {}, ensure_ascii=False, sort_keys=True)
                    == canonical_args
                ),
                None,
            )
            out_msg = (
                f"已向用户发起外部连接器写入确认卡片（连接器：「{conn_label}」，工具：`{clean_tool}`）。"
                "目前尚未向外部发送请求，请简要提示用户在聊天确认卡片点击「确认执行」，切勿在同一轮重复发起。"
            )
            if tc_id:
                deps.executed_tool_calls[tc_id] = out_msg
            if existing_cfm is None:
                req_id = f"cfm_mcp_{uuid.uuid4().hex[:12]}"
                pretty_args = json.dumps(clean_args, ensure_ascii=False, indent=2)
                if len(pretty_args) > 1200:
                    pretty_args = pretty_args[:1200] + "\n..."
                title_label = f"{conn_label} · {clean_tool}"
                cfm_payload: dict[str, Any] = {
                    "request_id": req_id,
                    "kind": "mcp_tool_call",
                    "requester_user_id": uid,
                    "connector_id": conn.id,
                    "connector_slug": conn.slug,
                    "connector_name": conn_label,
                    "tool_name": clean_tool,
                    "arguments": clean_args,
                    "arguments_preview": pretty_args,
                    "node_ids": [],
                    "titles": [title_label],
                    "items": [
                        {
                            "id": conn.id,
                            "title": title_label,
                            "subtitle": "外部写入",
                            "scope": "personal",
                        }
                    ],
                    "message": f"确认通过「{conn_label}」调用外部工具 {clean_tool}？",
                    "status": "pending",
                }
                deps.pending_confirmations.append(cfm_payload)
                await emit_step(
                    deps,
                    tool="mcp_call",
                    summary=f"等待确认外部写入：{conn_label} · {clean_tool}",
                    status="done",
                    tool_call_id=tc_id,
                )
                await _persist_tool_run_state(deps)
                await _safe_publish(
                    deps.canvas_id,
                    CanvasEvent(
                        type="agent.confirm.request",
                        canvas_id=deps.canvas_id,
                        run_id=deps.run_id or None,
                        thread_id=deps.thread_id,
                        data={
                            "run_id": deps.run_id,
                            "thread_id": deps.thread_id,
                            **cfm_payload,
                        },
                    ),
                )
            elif tc_id:
                await _persist_tool_run_state(deps)
            steers = await _drain_steers_suffix(deps)
            return f"{_with_reminder(out_msg)}{steers}"

        # Direct authorized execution (`read` tool or `permission_mode == "auto"`)
        deps.mcp_tool_calls_count += 1
        conn_snap = _snapshot_connector(conn)
        step_id = await emit_step(
            deps,
            tool="mcp_call",
            summary=f"正在调用 {conn_label} · {clean_tool}...",
            status="running",
            tool_call_id=tc_id,
        )
        await release_readonly_tx(deps.db)

    # --- Phase 2: outbound HTTP MCP call OUTSIDE `deps.op_lock` (concurrent & cancellable) ---
    exec_res: MCPToolExecutionResult | None = None
    exec_err_text: str | None = None
    try:
        exec_res = await execute_mcp_tool_call(
            connector=conn_snap,
            tool_name=clean_tool,
            arguments=clean_args,
            canvas_id=deps.canvas_id,
            storage=deps.storage,
        )
    except MCPSecurityError as exc:
        exec_err_text = str(exc)

    # --- Phase 3: re-acquire `deps.op_lock` to persist idempotency, step status & steers ---
    async with deps.op_lock:
        if exec_err_text is not None or exec_res is None:
            err_msg = exec_err_text or "未知调用错误"
            await emit_step(
                deps,
                tool="mcp_call",
                summary=f"调用 {conn_label} · {clean_tool} 失败：{err_msg[:80]}",
                status="error",
                step_id=step_id,
                tool_call_id=tc_id,
            )
            await _persist_tool_run_state(deps)
            steers = await _drain_steers_suffix(deps)
            return (
                f"{_with_reminder(f'外部 MCP 调用失败（{conn_label} · {clean_tool}）：{err_msg}')}"
                f"{steers}"
            )

        final_out = exec_res.formatted_output
        if tc_id:
            deps.executed_tool_calls[tc_id] = final_out

        media_note = (
            f"（已转存 {len(exec_res.materialized_media)} 个媒体附件）"
            if exec_res.materialized_media
            else ""
        )
        step_status = "error" if exec_res.is_error else "done"
        step_verb = "调用返回报错" if exec_res.is_error else "已完成调用"
        await emit_step(
            deps,
            tool="mcp_call",
            summary=f"{step_verb} {conn_label} · {clean_tool}{media_note}",
            status=step_status,
            step_id=step_id,
            tool_call_id=tc_id,
        )
        await _persist_tool_run_state(deps)
        steers = await _drain_steers_suffix(deps)
        return f"{_with_reminder(final_out)}{steers}"
