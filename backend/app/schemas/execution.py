"""Schemas for Main Conversation orchestration runs and Node direct execution."""

from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.services.audio_clip import NodeAudioClipRequest
from app.services.video_clip import NodeVideoClipRequest, VideoClipSegmentSpec

__all__ = [
    "NodeAudioClipRequest",
    "NodeDirectExecuteRequest",
    "NodeExecuteResponse",
    "NodePolishPromptRequest",
    "NodePolishPromptResponse",
    "NodeVideoClipRequest",
    "ReceptionPromptRequest",
    "ReceptionRunResponse",
    "RunBatchApproveRequest",
    "RunConfirmRequest",
    "RunRevertResponse",
    "RunRevertSkippedItem",
    "ThreadCompactResponse",
    "VideoClipSegmentSpec",
]


_COMMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_STYLE_CARD_ID_PATTERN = re.compile(r"^(?:(?!stl_)[a-z0-9_]{3,48}|stl_[A-Za-z0-9_-]{4,56})$")


class ReceptionPromptRequest(BaseModel):
    retry_of_run_id: str | None = Field(default=None, min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=50000)
    thread_id: str | None = Field(default=None, max_length=64)
    selected_node_ids: list[str] = Field(default_factory=list, max_length=200)
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    model: str | None = Field(default=None, max_length=64)
    thinking_effort: (
        Literal[
            "auto",
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "off",
            "fast",
            "expert",
        ]
        | None
    ) = None
    web_search: bool | None = None
    mcp_connector_ids: list[str] | None = Field(
        default=None,
        max_length=10,
        description="Optional filter of personal MCP connector IDs/slugs (None uses globally enabled connectors).",
    )
    generation_mode: Literal["manual", "smart", "auto"] | None = None
    media_tier: Literal["auto", "economy", "quality"] | None = None
    point_anchor: dict[str, float] | None = Field(
        default=None,
        description="Optional empty-canvas target coordinates when pointing while talking.",
    )
    annotations: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=50,
        description="Optional Circle-to-Agent spatial markup annotations sent with the task.",
    )
    comment_ids: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Optional explicit canvas review comment IDs assigned to the agent.",
    )
    viewport_rect: dict[str, float] | None = Field(
        default=None,
        description="Optional live visible canvas flow bounds {x, y, w, h, zoom}.",
    )
    character_ids: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Optional explicit character card IDs referenced via @Character.",
    )
    style_card_ids: list[str] = Field(
        default_factory=list,
        max_length=3,
        description="Optional explicit official or custom style/format card IDs attached for this turn.",
    )
    client_id: str | None = Field(
        default=None,
        max_length=128,
        description="Tab-scoped client ID (from sessionStorage) for targeted viewport suggestions.",
    )

    @field_validator("comment_ids")
    @classmethod
    def validate_comment_ids(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in v:
            if not isinstance(raw, str):
                raise ValueError("Invalid comment_id type")
            s = raw.strip()
            if not s:
                continue
            if not _COMMENT_ID_PATTERN.fullmatch(s):
                raise ValueError(f"Invalid comment_id format: {s[:32]}")
            if s not in seen:
                seen.add(s)
                cleaned.append(s)
                if len(cleaned) >= 50:
                    break
        return cleaned

    @field_validator("style_card_ids", mode="before")
    @classmethod
    def validate_style_card_ids(cls, v: Any) -> list[str]:
        if not isinstance(v, (list, tuple)):
            raise ValueError("style_card_ids must be a list")
        if len(v) > 20:
            raise ValueError("Too many style_card_ids (max 20)")
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in v:
            if not isinstance(raw, str):
                raise ValueError("Invalid style_card_id type")
            s = raw.strip()
            if not s:
                continue
            if not _STYLE_CARD_ID_PATTERN.fullmatch(s):
                raise ValueError(f"Invalid style_card_id format: {s[:32]}")
            if s not in seen:
                seen.add(s)
                cleaned.append(s)
        return cleaned[:3]

    @field_validator("point_anchor", "viewport_rect")
    @classmethod
    def validate_finite_coords(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        if v is None:
            return None
        for k, num in v.items():
            if not math.isfinite(float(num)):
                raise ValueError(f"Invalid non-finite coordinate {k}")
        return v


class ReviewedTask(BaseModel):
    generate_audio: bool | None = Field(default=None, strict=True)
    model_spec: str | None = None
    depends_on: list[str] | None = None
    target_node_id: str | None = None
    estimated_cny: float = Field(ge=0, allow_inf_nan=False)
    prompt: str | None = None
    ratio: str | None = None
    resolution: str | None = None
    duration: float | None = Field(default=None, allow_inf_nan=False)


class RunBatchApproveRequest(BaseModel):
    reviewed_tasks: dict[str, ReviewedTask] | None = Field(default=None, min_length=1, max_length=200)
    approved_task_ids: list[str] | None = Field(default=None, max_length=200)
    skipped_task_ids: list[str] | None = Field(default=None, max_length=200)
    task_models: dict[str, str] | None = Field(
        default=None,
        description="Optional per-task `<provider>:<model_id>` overrides chosen on the approval card.",
    )
    task_params: dict[str, dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Optional per-task parameter overrides (`size`, `resolution`, `ratio`, `duration`) "
            "chosen on the approval card."
        ),
    )


class RunConfirmRequest(BaseModel):
    request_id: str = Field(..., min_length=1, max_length=128)
    approve: bool = True


class RunRevertSkippedItem(BaseModel):
    node_id: str
    title: str
    reason: str


class RunRevertResponse(BaseModel):
    finished: bool | None = None
    revert_summary: dict[str, Any] | None = None
    run_id: str
    reverted: int
    skipped: list[RunRevertSkippedItem] = Field(default_factory=list)


class ThreadCompactResponse(BaseModel):
    thread_id: str
    before_tokens: int
    after_tokens: int
    compacted: bool
    system_tokens: int = 0
    tools_tokens: int = 0
    message_tokens: int = 0
    context_window: int = 1_048_576
    limit_tokens: int = 160_000
    precompact_tokens: int = 120_000
    compacted_count: int = 0
    summary_preview: str = ""
    summary: str = ""
    message_id: str | None = None


class ReceptionRunResponse(BaseModel):
    run_id: str
    canvas_id: str
    thread_id: str
    thread_title: str | None = None
    message_id: str | None = None
    status: str


class NodeDirectExecuteRequest(BaseModel):
    group_plan_id: str | None = Field(default=None, max_length=96, pattern=r"^grp_[a-zA-Z0-9_-]+$")
    parent_requests: dict[str, str] = Field(default_factory=dict, max_length=512)
    request_id: str | None = Field(default=None, min_length=1, max_length=96, pattern=r"^[a-zA-Z0-9_-]+$")
    prompt: str = Field(default="", max_length=50000)
    model: str | None = Field(
        default=None,
        max_length=128,
        description='Optional model spec "<provider>:<model_id>"; falls back to modality default.',
    )
    params: dict[str, Any] = Field(default_factory=dict)


class NodeExecuteResponse(BaseModel):
    node_id: str
    job_id: str
    mode: Literal["manual"]
    status: str


class NodePolishPromptRequest(BaseModel):
    prompt: str = Field(default="", max_length=10000)
    modality: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=128)
    audio_task_type: str | None = Field(default=None, max_length=32)
    params: dict[str, Any] | None = None


class NodePolishPromptResponse(BaseModel):
    polished_prompt: str
    provider: str
    model_id: str
