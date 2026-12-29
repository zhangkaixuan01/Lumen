"""3-Tier scoped memory persistence (`user` / `project` / `canvas`) and prior-Run revert tools."""

from __future__ import annotations

import re
from typing import Literal

from pydantic_ai import RunContext
from sqlalchemy import select

from app.agents.canvas_ops import revert_run_changeset
from app.agents.deps import AgentDeps
from app.agents.memory import MemoryScope, persist_scoped_memory
from app.agents.tool_lease import STALE_TURN, owned_edit
from app.agents.tools.common import (
    _check_loop_breaker,
    check_mid_turn_probe_write_block,
    emit_step,
)
from app.models.canvas import Canvas
from app.models.task import AgentRun

_EXPLICIT_REMEMBER_KEYWORDS = (
    "记住",
    "记下",
    "记一下",
    "以后都",
    "以后默认",
    "以后统一",
    "默认都",
    "默认使用",
    "默认用",
    "每次都",
    "永远",
    "全局偏好",
    "个人记忆",
    "长期记忆",
    "全局记忆",
    "remember",
    "always use",
    "from now on",
)

_SCOPE_STEP_VERB: dict[str, str] = {
    "user": "记录个人记忆",
    "project": "记录项目共享记忆",
    "canvas": "记录画布记忆",
}

_SCOPE_NOUN: dict[str, str] = {
    "user": "个人记忆",
    "project": "项目共享记忆",
    "canvas": "画布记忆",
}

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


async def save_memory(
    ctx: RunContext[AgentDeps],
    text: str,
    scope: Literal["canvas", "project", "user"] = "canvas",
    category: Literal["style", "character", "workflow", "constraint", "general"] = "general",
    replaces: str | None = None,
) -> str:
    """保存跨轮可复用的创作记忆（<=120字）。scope: "canvas"仅本画布生效、\
"project"同项目文件夹多画布共享(角色/世界观/品牌)、"user"跨所有项目的个人长期偏好；\
category: style/character/workflow/constraint/general；冲突时传 replaces=<旧ID> 替换。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    from app.agents.execution_scope import current_scope

    instruction = current_scope(deps)
    if instruction.read_only or instruction.temporary or instruction.frame_only or instruction.clarify:
        return instruction.clarify or "本次限定只读、取帧或临时要求，不写入长期记忆。"
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
    norm_scope: MemoryScope = scope if scope in ("canvas", "project", "user") else "canvas"
    call_sig = (norm_scope, str(text or ""), str(category or ""), str(replaces or ""))
    sig_cache: dict[str, tuple[str, str, str, str]] = getattr(deps, "_save_memory_call_sigs", None)
    if sig_cache is None:
        sig_cache = {}
        deps._save_memory_call_sigs = sig_cache  # type: ignore[attr-defined]
    if tc_id and tc_id in deps.executed_tool_calls:
        prev_sig = sig_cache.get(tc_id)
        if prev_sig is None or prev_sig == call_sig:
            return deps.executed_tool_calls[tc_id]
    breaker = _check_loop_breaker(
        deps,
        "save_memory",
        {"text": text, "scope": norm_scope, "category": category, "replaces": replaces},
    )
    if breaker:
        return breaker

    def _record_result(result_msg: str) -> str:
        if tc_id:
            deps.executed_tool_calls[tc_id] = result_msg
            sig_cache[tc_id] = call_sig
        return result_msg

    user_txt_lower = (deps.latest_user_text or "").lower()
    has_explicit_remember = any(k in user_txt_lower for k in _EXPLICIT_REMEMBER_KEYWORDS)
    if not deps.learn_from_generations and norm_scope == "user" and not has_explicit_remember:
        return _record_result(
            "用户已在偏好设置中关闭「学习创作习惯」，未自动写入个人全局记忆"
            "（若仅本画布需要设定，请改用 scope='canvas'；仅当用户明确说「记住…」时才写入个人记忆）。"
        )

    if norm_scope == "user" and not deps.requester_user_id:
        return _record_result("当前会话缺少关联用户身份，无法写入个人全局记忆（请改用 scope='canvas'）。")

    cleaned_check = re.sub(r"\s+", " ", (text or "").strip())
    stripped_meaningful = re.sub(r"[\s，。！？、：；,.!?:;\"'“”‘’（）()\[\]【】]+", "", cleaned_check)
    min_len = 2 if _CJK_CHAR_RE.search(cleaned_check) else 3
    if len(cleaned_check) < 2 or not stripped_meaningful:
        return _record_result("记忆内容过短（至少需要 2 个有效字符），未保存。")
    if len(cleaned_check) < min_len:
        return _record_result("记忆内容过短（非中文记忆至少需要 3 个字符），未保存。")

    allow_reenable = bool((replaces and replaces.strip()) or has_explicit_remember)
    async with deps.op_lock, owned_edit(deps) as allowed:
        if not allowed:
            return STALE_TURN
        canvas = (
            await deps.db.scalar(
                select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
            )
            if deps.canvas_id
            else None
        )
        try:
            res = await persist_scoped_memory(
                deps.db,
                canvas,
                run_id=deps.run_id,
                thread_id=deps.thread_id,
                memory_text=text,
                scope=norm_scope,
                category=category,
                replaces_id=replaces,
                requester_user_id=deps.requester_user_id,
                allow_reenable=allow_reenable,
            )
        except ValueError as exc:
            return _record_result(f"无法保存记忆：{exc}")
        except Exception as exc:
            try:
                await deps.db.rollback()
            except Exception:
                pass
            return _record_result(f"保存记忆失败（数据库已安全回滚）：{exc}")

        if res is None:
            eff_dup_scope = (
                "canvas" if norm_scope == "project" and (canvas is None or canvas.folder_id is None) else norm_scope
            )
            return _record_result(f"该偏好已存在于{_SCOPE_NOUN[eff_dup_scope]}中，无需重复保存。")

        if res.get("paused_duplicate"):
            return _record_result("该记忆已被用户手动暂停，未自动重新启用（仅当用户明确要求「记住…」时才恢复启用）。")

        eff_scope = str(res.get("effective_scope") or norm_scope)
        if res.get("duplicate_replaced"):
            rep_id = str(res.get("replaced_id") or replaces or "").strip()
            proj_mems = getattr(deps, "project_memories", None)
            if isinstance(proj_mems, list) and rep_id:
                proj_mems[:] = [m for m in proj_mems if not (isinstance(m, dict) and str(m.get("id") or "") == rep_id)]
            noun = _SCOPE_NOUN.get(eff_scope, "画布记忆")
            await emit_step(
                deps,
                tool="save_memory",
                summary=f"清理旧冲突记忆 [{rep_id}]",
                tool_call_id=tc_id,
            )
            return _record_result(f"该偏好已存在于{noun}中，已同步清理旧冲突记忆 [{rep_id}]。")

        saved = res["memory"]
        proj_mems = getattr(deps, "project_memories", None)
        if isinstance(proj_mems, list):
            if replaces and replaces.strip():
                rep_id = replaces.strip()
                proj_mems[:] = [m for m in proj_mems if not (isinstance(m, dict) and str(m.get("id") or "") == rep_id)]
            saved_id = str(saved.get("id") or "")
            if not any(isinstance(m, dict) and str(m.get("id") or "") == saved_id for m in proj_mems):
                proj_mems.append(dict(saved))
        step_prefix = _SCOPE_STEP_VERB.get(eff_scope, "记录画布记忆")
        txt = str(saved.get("text") or "")
        mem_preview = txt[:24].rstrip("，,、；;：:_- ") + ("…" if len(txt) > 24 else "")
        await emit_step(
            deps,
            tool="save_memory",
            summary=f"{step_prefix}「{mem_preview}」",
            tool_call_id=tc_id,
        )
        fallback_suffix = ""
        if res.get("fallback_note"):
            if res.get("fallback_reason") == "no_permission":
                fallback_suffix = "（当前无该项目文件夹编辑权限，已自动存入本画布记忆）"
            else:
                fallback_suffix = "（当前画布未归属项目文件夹，已自动存入本画布记忆）"
        noun = _SCOPE_NOUN.get(eff_scope, "画布记忆")
        return _record_result(f"已保存{noun} [{saved['id']}] ({saved['category']})：{saved['text']}{fallback_suffix}")


async def revert_run(ctx: RunContext[AgentDeps], run_id: str | None = None) -> str:
    """当用户说「撤销刚才的操作」时，撤销本会话上一个已完成 Run 的画布变更（自动跳过之后被用户手改过的节点）。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    from app.agents.execution_scope import current_scope

    scope = current_scope(deps)
    if scope.read_only or scope.clarify or scope.frame_only:
        return scope.clarify or "用户限定只读或取帧，不撤销画布或记忆。"
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
    reminder = _check_loop_breaker(deps, "revert_run", {"run_id": run_id}, is_mutating=False)
    if deps.loop_breaker_triggered and reminder:
        return reminder

    def _with_reminder(body: str) -> str:
        return f"{body}\n\n{reminder}" if reminder else body

    async with deps.op_lock, owned_edit(deps) as allowed:
        if not allowed:
            return STALE_TURN
        db = deps.db
        target_run: AgentRun | None = None
        if run_id:
            cand = await db.get(AgentRun, run_id)
            if cand is not None and cand.canvas_id == deps.canvas_id:
                target_run = cand
        elif deps.thread_id:
            target_run = await db.scalar(
                select(AgentRun)
                .where(
                    AgentRun.canvas_id == deps.canvas_id,
                    AgentRun.thread_id == deps.thread_id,
                    AgentRun.id != deps.run_id,
                    AgentRun.status.in_(("completed", "failed", "cancelled")),
                )
                .order_by(AgentRun.created_at.desc())
            )
        if target_run is None or target_run.canvas_id != deps.canvas_id:
            return _with_reminder("未找到可撤销的上一次操作记录。")
        try:
            res = await revert_run_changeset(db=db, run=target_run, actor_user_id=deps.requester_user_id)
        except (PermissionError, RuntimeError) as exc:
            return _with_reminder(str(exc))
        except Exception as exc:
            try:
                await db.rollback()
            except Exception:
                pass
            return _with_reminder(f"撤销操作失败（数据库已安全回滚）：{exc}")
        await emit_step(
            deps,
            tool="revert_run",
            summary=f"撤销上一次操作（恢复 {res['reverted']} 项）",
            tool_call_id=tc_id,
        )
    skipped = list(res.get("skipped") or [])
    skip_str = "；已跳过用户随后手动改过的节点：" + "、".join(f"[{s['title']}]" for s in skipped) if skipped else ""
    return _with_reminder(f"已撤销上一次操作，共恢复 {res['reverted']} 项变更{skip_str}。")
