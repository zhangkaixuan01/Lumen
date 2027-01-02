"""Bind expensive generation approvals and serialize changing task reservations."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import RunCostTracker
from app.core.model_catalog import DEFAULT_NODE_MODELS, normalize_node_model_spec
from app.core.video_audio import video_audio_params
from app.models.audit import UsageAuditLog
from app.models.task import AgentRun, TaskItem
from app.services.run_costs import refresh_run_cost

# Restrict the snapshot to metering inputs. Never persist reference URLs or text
# again in an approval receipt. Non-billable edits (e.g. seed) remain possible.
_METER_KEYS = frozenset(
    """
    duration duration_sec duration_ms video_mode resolution size generate_audio sound
    draft is_draft draft_task_id kling_mode mode omni_reference_task_type video_input
    reference_video_duration reference_video_url reference_video_urls reference_videos
    audio_drive_duration audio_duration audio_task_type input_duration upstream_duration
    estimated_duration estimated_stems stem_count stems voice_clone_id purpose dubbing_config
    n image_count layer_decomposition layer_decomposition_options layer_max_images max_images
    enable_sequential sequential_count sequential_image_generation sequential_image_generation_options
    """.split()
)


def approval_quote(modality: str, model: str | None, params: dict[str, Any], amount: float) -> dict[str, Any]:
    normalized, error = normalize_node_model_spec(modality, model)
    effective = model if error else normalized or DEFAULT_NODE_MODELS.get(modality)
    if modality == "video":
        params = video_audio_params(effective, params)
    inputs = {k: v for k, v in params.items() if k in _METER_KEYS and v is not None}
    packed = json.dumps(inputs, sort_keys=True, separators=(",", ":"), default=str)
    return {
        "model": effective,
        "amount_cny": round(amount, 6),
        "meter_digest": hashlib.sha256(packed.encode()).hexdigest(),
    }


async def lock_submission(db: AsyncSession, run_id: str, task_id: str) -> tuple[AgentRun | None, TaskItem | None]:
    """Same order as approval/cancellation. Caller commits before provider I/O."""
    with db.no_autoflush:
        parent = await db.scalar(
            select(AgentRun).where(AgentRun.id == run_id).with_for_update().execution_options(populate_existing=True)
        )
        task = await db.scalar(
            select(TaskItem)
            .where(TaskItem.id == task_id, TaskItem.run_id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    return parent, task


async def replace_reservation(db: AsyncSession, parent: AgentRun, task_id: str, amount: float) -> RunCostTracker | None:
    """Return the pre-quote balance only on denial. The caller holds both locks.

    Count all previous calls, including failed-but-billed attempts, while
    replacing only this task's pending reservation. Do not subtract its stale
    estimate from the aggregate: a settled task may have no reservation.
    """
    state = dict(parent.state or {})
    cost = RunCostTracker.from_run_state(state)
    if cost.budget_cny is None:
        return None
    await refresh_run_cost(db, parent.id, cost, replacing_task_id=task_id)
    if not cost.can_spend(amount):
        return cost
    cost.reserved_cny = round(cost.reserved_cny + amount, 6)
    parent.state = {**state, "cost": cost.to_dict()}
    return None


async def accepted_model(db: AsyncSession, task: TaskItem, payload: dict[str, Any]) -> str | None:
    """Recover a pre-snapshot route from its original audit, never the edited canvas."""
    snapshot = payload.get("_video_poll_snapshot")
    if isinstance(snapshot, dict) and snapshot.get("provider") and snapshot.get("model_id"):
        if snapshot.get("task_id") != payload.get("provider_task_id"):
            return None
        return f"{snapshot['provider']}:{snapshot['model_id']}"
    # Legacy retries used to overwrite model_spec when claiming a job. Use
    # the original task's audit when it is available, even for a nonempty spec.
    row = (
        await db.execute(
            select(UsageAuditLog.provider, UsageAuditLog.model_id)
            .where(
                UsageAuditLog.task_item_id == task.id,
                UsageAuditLog.vendor_task_id == str(payload["provider_task_id"]).strip()[:128],
            )
            .order_by(UsageAuditLog.started_at.desc())
            .limit(1)
        )
    ).first()
    if row and row.provider and row.model_id:
        return f"{row.provider}:{row.model_id}"
    return str(payload.get("model_spec") or "").strip() or None
