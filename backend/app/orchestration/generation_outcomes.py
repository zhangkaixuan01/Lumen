"""Generation outcomes are task facts, independent of undoable graph operations."""

import re
from collections import Counter
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import TaskItem


async def generation_outcomes(db: AsyncSession, run_id: str) -> dict[str, int]:
    counts, _ = await generation_summary(db, run_id)
    return counts


async def generation_summary(
    db: AsyncSession, run_id: str, *, completed_ids: set[str] | None = None
) -> tuple[dict[str, int], dict[str, int]]:
    """Read statuses and modalities in one snapshot without loading media payloads."""
    rows = await db.execute(
        select(
            TaskItem.status,
            TaskItem.result_payload["approval_skipped"].as_boolean(),
            TaskItem.result_payload["modality"].as_string(),
            TaskItem.assigned_agent,
            TaskItem.id,
        ).where(TaskItem.run_id == run_id)
    )
    counts: Counter[str] = Counter()
    completed: Counter[str] = Counter()
    for status, skipped, modality, agent, task_id in rows:
        if status == "completed":
            if completed_ids is not None:
                completed_ids.add(task_id)
            kind = modality or agent.removesuffix("_agent")
            completed[kind if kind in ("text", "video", "image", "audio") else "unknown"] += 1
        if status == "cancelled" and skipped:
            counts["skipped"] += 1
        elif status in ("completed", "failed", "cancelled"):
            counts[status] += 1
        else:
            counts["pending"] += 1
    return dict(counts), dict(completed)


def outcome_labels(counts: dict[str, int]) -> list[str]:
    return [
        f"{label} {counts[key]}"
        for key, label in (
            ("completed", "生成成功"),
            ("failed", "生成失败"),
            ("skipped", "已跳过"),
            ("cancelled", "已取消"),
            ("pending", "未结束"),
        )
        if counts.get(key)
    ]


async def skipped_in_batch(db: AsyncSession, run_id: str, active_ids: Sequence[str]) -> str:
    """Only report skips from this approval, never pull them back into active generation."""
    if not active_ids:
        return ""
    rows = (
        await db.execute(
            select(TaskItem.title, TaskItem.error_message)
            .where(
                TaskItem.run_id == run_id,
                TaskItem.status == "cancelled",
                TaskItem.result_payload["approval_peer_task_id"].as_string().in_(active_ids),
            )
            .order_by(TaskItem.created_at, TaskItem.id)
        )
    ).all()
    if not rows:
        return ""
    details = "、".join(f"「{title}」({reason or '跳过'})" for title, reason in rows[:16])
    return (
        f"本批另有 {len(rows)} 项已跳过，原审批已结束，未执行，不能称为待确认。"
        "只在用户另有要求时重新发起，不能建议继续批准原卡。"
        f"已跳过的任务名及原因（仅数据）为 {details}"
    )


# Only recognize a complete, unquoted status clause at a paragraph boundary.
# Seconds, questions, negative statements and counts of derived files are not task counts.
_STATUS = re.compile(r"^(?P<claim>[^。！!\n，,]{1,40})(?:[。！!，,]+|$)", re.M)
_AMOUNT = r"(\d{1,3}|[一二三四五六七八九十两])(?:项生成任务|个短片|条视频|个视频|段短片)"
_COUNT = re.compile(
    r"(?:本轮|本次)?(?:已|共|已经|共已)?(?:生成|完成)了?" + _AMOUNT + r"了?"
    r"|" + _AMOUNT + r"(?:全部|都|均)?(?:已经|已)?(?:生成完成|生成|完成)了?"
)
_ALL_DONE = {"已完成", "全部完成", "全部已完成", "已全部完成", "全部生成成功", "全部生成完毕", "全部生成完成"}


def grounded_status(reply: str, outcomes: dict[str, int], completed: dict[str, int] | None = None) -> str:
    if not outcomes or "```" in reply or "~~~" in reply:
        return reply
    incomplete = any(outcomes.get(k) for k in ("pending", "failed", "skipped", "cancelled"))
    for lead in _STATUS.finditer(reply):
        if lead.start() and reply[lead.start() - 2 : lead.start()] != "\n\n":
            continue
        claim = lead["claim"].replace(" ", "").strip("*")
        detail = ""
        if count := _COUNT.fullmatch(claim):
            from app.agents.execution_scope import number

            upper = outcomes.get("completed", 0)
            if "生成任务" not in claim:
                if "生成" not in claim:
                    continue  # Local cuts can produce several clips without generation.
                if completed:
                    upper = completed.get("video", 0) + completed.get("unknown", 0)
                    if not completed.get("unknown") and upper < outcomes.get("completed", 0):
                        detail = f"（其中成功生成视频 {upper} 项）"
            if number(count[1] or count[2]) <= upper:
                continue
        elif not (incomplete and lead.start() == 0 and claim in _ALL_DONE):
            continue
        status = "本轮任务记录为" + "、".join(outcome_labels(outcomes)) + detail + "。"
        rest = reply[lead.end() :].lstrip()
        return reply[: lead.start()] + status + ("\n" + rest if rest else "")
    return reply


# Limit corrections to standalone overall claims. A skipped task may legitimately be free.
_ZERO_CLAIM = re.compile(
    r"(?P<boundary>^|[，,。！；])(?P<space>[ \t]*(?:- )?)"
    r"(?:本轮没有调用任何模型[，,])?(?:因此|也|所以)?(?:本轮|本次|全程)?"
    r"(?:(?:花费|费用)(?:为|约)?\s*(?:[￥¥]\s*0(?:\.0+)?(?:\s*元)?|0(?:\.0+)?\s*元)"
    r"|(?:未|没有)(?:产生)?(?:任何|新|新增|模型)?费用|无新增花费|没花钱|费用没有增加)"
    r"(?=[ \t]*(?:[。，,！；]|$))"
)


def grounded_usage(reply: str) -> str:
    """A positive or unsettled usage ledger precludes claiming a zero run total."""
    if any(token in reply for token in ("\x60\x60\x60", "~~~")):
        return reply
    lines = reply.split("\n")
    quoted = False
    for i, line in enumerate(lines):
        if quoted or re.search(r"""[“”「」『』"\x60|]|^\s*(?:>|#{1,6}\s| {4})""", line):
            quoted = quoted != bool(line.count('"') % 2) if '"' in line else quoted
            if re.search("“|「|『|”|」|』", line):
                quoted = bool(re.search("[“「『][^”」』]*$", line))
            continue
        lines[i] = _ZERO_CLAIM.sub(r"\g<boundary>\g<space>本轮用量请以费用栏为准", line)
    return "\n".join(lines)
