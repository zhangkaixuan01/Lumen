"""Unified Canvas Event Protocol streamed over single-channel SSE / Redis Streams."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

EventType = Literal[
    "canvas.patch",
    "canvas.remove",
    "canvas.renamed",
    "node.status",
    "node.output",
    "reception.thinking.delta",
    "reception.message.delta",
    "reception.message.reset_step",
    "reception.message.done",
    "thread.compacted",
    "agent.step",
    "agent.viewport",
    "agent.client_action",
    "agent.confirm.request",
    "agent.confirm.resolved",
    "agent.confirm.updated",
    "task.plan.created",
    "task.item.updated",
    "run.started",
    "run.waiting_generation",
    "run.waiting_approval",
    "run.cost",
    "run.steer.queued",
    "run.steer.consumed",
    "run.steer.removed",
    "run.completed",
    "run.failed",
    "run.stopped",
    "run.reverted",
    "memory.saved",
    "canvas.character_cards.updated",
    "library.assets.updated",
    "library.templates.updated",
    "canvas.comments.updated",
    "canvas.settings.updated",
    "collab.presence",
    "collab.spotlight",
    "canvas.permission.updated",
    "canvas.access.revoked",
    "timeline.render_progress",
    "notification.created",
    "heartbeat",
]


class CanvasEvent(BaseModel):
    type: EventType
    canvas_id: str
    run_id: str | None = None
    thread_id: str | None = None
    node_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
