"""Decide whether a *new* dispatch would repeat settled or uncertain work."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import or_, select

from app.agents.deps import AgentDeps
from app.models.canvas import CanvasNode
from app.models.task import TaskItem

_STOP_LOCAL_FAILURE = re.compile(
    r"(?:取不到|做不到|没取到|失败|无法(?:完成|提取)|不能保证).{0,12}(?:说明|明说|说一声|告诉我|直接说|停止|停下|即停|就停|别再|不要再)"
    r"|(?:不要|不用|禁止|请勿|别)(?:再|自动)?(?:重试|重抽|补做|重做)"
    r"|\b(?:no retries|(?:do not|don['’]t)\s+retry)\b",
    re.I,
)


def instruction_key(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def stop_on_failure(text: str) -> bool:
    return bool(
        _STOP_LOCAL_FAILURE.search(text)
        or re.search(
            r"(?:不要|不用|禁止|请勿|别)(?:再|自动)?(?:重新生成|重生成|再生成)|\b(?:do not|don['’]t)\s+regenerate\b",
            text,
            re.I,
        )
    )


def rework_decision(
    previous: Sequence[TaskItem], requests: Sequence[tuple[CanvasNode, str]], text: str
) -> tuple[bool, str]:
    """Unrelated new shots can proceed. A new run starts with an empty history."""
    approval = False
    requested_again = bool(
        re.search(r"(?:再|重新|继续|允许|同意|现在)(?:次|来|执行)?(?:生成|做|配音|重试|提交)|\bretry\b", text, re.I)
        and not re.search(
            r"(?:不|别|禁止|无需).{0,6}(?:生成|做|配音|重试|提交)|\b(?:no|not|don['’]t)\s+retry\b", text, re.I
        )
    )
    for node, prompt in requests:
        attempts = []
        for task in previous:
            payload = task.result_payload or {}
            same_target = task.target_node_id == node.id
            same_input = bool(
                prompt.strip()
                and task.instruction
                and task.instruction.strip() == prompt.strip()
                and (payload.get("modality") or task.assigned_agent.removesuffix("_agent")) == node.node_type
            )
            if not same_target and not same_input:
                continue
            if task.status == "failed" and payload.get("submission_uncertain"):
                return False, "供应商受理或结算状态待核实，请先核对原任务回执，禁止再次派发。"
            # Multiple independent candidates can legitimately share a prompt.
            if same_target or task.status in ("failed", "cancelled"):
                attempts.append(task)
        if not attempts:
            continue
        last = attempts[-1]
        if any(t.status in ("pending", "ready", "running") for t in attempts):
            return False, "原任务仍在途，请等待原任务，不要再次派发。"
        prior_key = (last.result_payload or {}).get("instruction_key")
        authorized_again = requested_again and prior_key and prior_key != instruction_key(text)
        if last.status == "cancelled" and (last.result_payload or {}).get("approval_skipped") and not authorized_again:
            return False, "该项已被用户跳过，保留现有版本，等用户重新指定后再生成。"
        if stop_on_failure(text):
            return False, "按用户要求停止返工，保留已有版本，说明结果和未达标项。"
        same_goal = [t for t in attempts if t.target_node_id == last.target_node_id]
        if (
            len(same_goal) >= 2
            and last.status == same_goal[-2].status == "failed"
            and (last.error_message or "").strip() == (same_goal[-2].error_message or "").strip()
        ):
            return False, "同一目标重复出现相同错误，请停止，保留已有版本并说明如何修正输入。"
        approval = True
    return approval, ""


async def check_rework(deps: AgentDeps, requests: list[tuple[CanvasNode, str]], text: str) -> tuple[bool, str]:
    if not deps.run_id:
        return False, ""
    rows = list(
        await deps.db.scalars(
            select(TaskItem)
            .where(
                TaskItem.run_id == deps.run_id,
                TaskItem.canvas_id == deps.canvas_id,
                or_(
                    TaskItem.target_node_id.in_([n.id for n, _ in requests]),
                    TaskItem.status.in_(("failed", "cancelled")),
                ),
            )
            .order_by(TaskItem.created_at, TaskItem.id)
            .execution_options(populate_existing=True)
        )
    )
    return rework_decision(rows, requests, text)


def stop_after_local_failure(deps: AgentDeps, ops: list[dict[str, Any]], response: dict[str, Any]) -> None:
    if response.get("ok") and not response.get("failed_count"):
        return
    from app.agents.execution_scope import current_scope

    text = current_scope(deps).text
    if not _STOP_LOCAL_FAILURE.search(text):
        return
    failed = response.get("failed_op_indices")
    for index, op in enumerate(ops):
        if not isinstance(op, dict) or (failed is not None and index not in failed):
            continue
        name = str(op.get("op") or op.get("type") or "").strip().lower()
        if name in ("extract_video_frame", "image_process", "video_clip", "audio_clip", "edit_timeline"):
            deps.failed_edit_instruction = instruction_key(text)
            return
