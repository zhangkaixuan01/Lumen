"""Generation outcomes are task facts, independent of undoable graph operations."""

from collections import Counter
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import TaskItem


async def generation_outcomes(db: AsyncSession, run_id: str) -> dict[str, int]:
    rows = await db.execute(
        select(TaskItem.status, TaskItem.result_payload["approval_skipped"].as_boolean()).where(
            TaskItem.run_id == run_id
        )
    )
    counts: Counter[str] = Counter()
    for status, skipped in rows:
        if status == "cancelled" and skipped:
            counts["skipped"] += 1
        elif status in ("completed", "failed", "cancelled"):
            counts[status] += 1
        else:
            counts["pending"] += 1
    return dict(counts)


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
