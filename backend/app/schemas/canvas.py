"""Pydantic v2 API schemas for Folders, Canvases, Nodes, Edges, and Threads."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NodeType = Literal["text", "image", "video", "audio"]
NodeStatus = Literal["idle", "queued", "planning", "generating", "needs_review", "done", "failed"]
ExecutionMode = Literal["manual", "agent"]
SpaceType = Literal["personal", "team"]
AccessRole = Literal["owner", "editor", "viewer"]

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


class TeamCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)


class TeamUpdate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)


class TeamRead(BaseModel):
    id: str
    name: str
    owner_id: str
    is_default: bool
    role: Literal["owner", "member"] = "owner"
    member_count: int = 1
    invite_code: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FolderCreate(BaseModel):
    name: str = Field(default="未命名文件夹", min_length=1, max_length=200)
    space_type: SpaceType = "personal"
    team_id: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("文件夹名称不能为空")
        return cleaned


class FolderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: dict[str, Any] | None = None


class FolderRead(BaseModel):
    id: str
    name: str
    space_type: SpaceType
    team_id: str | None = None
    canvas_count: int = 0
    preview_covers: list[str | None] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)
    owner_id: str | None = None
    owner_name: str = ""
    can_edit: bool = True
    access_role: AccessRole = "owner"
    pending_request_id: str | None = None
    created_at: datetime
    updated_at: datetime


class TimelineSplit(BaseModel):
    node_id: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1, strict=True)
    version_id: str | None = Field(default=None, max_length=256)
    rendered_revision: int | None = Field(default=None, ge=0, strict=True)


class NodeCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    id: str | None = None
    node_type: NodeType
    timeline_split: TimelineSplit | None = None
    title: str = Field(default="", max_length=200)
    status: NodeStatus = "idle"
    execution_mode: ExecutionMode = "manual"
    position_x: float = 0.0
    position_y: float = 0.0
    width: float | None = None
    height: float | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not _CLIENT_ID_RE.fullmatch(v):
            raise ValueError("Invalid client node id format")
        return v


class NodeUpdate(BaseModel):
    expected: dict[str, Any] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    model_config = ConfigDict(allow_inf_nan=False)

    title: str | None = Field(default=None, max_length=200)
    status: NodeStatus | None = None
    execution_mode: ExecutionMode | None = None
    position_x: float | None = None
    position_y: float | None = None
    width: float | None = None
    height: float | None = None
    config: dict[str, Any] | None = None
    output: dict[str, Any] | None = None
    summary: str | None = None


class BatchNodePatchItem(NodeUpdate):
    id: str = Field(..., min_length=1, max_length=64)


class BatchNodePatchRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    nodes: list[BatchNodePatchItem] = Field(..., min_length=1, max_length=5000)
    layout_expected: dict[str, dict[str, Any]] | None = Field(default=None, max_length=5000)

    @model_validator(mode="after")
    def check_batch(self) -> BatchNodePatchRequest:
        if self.layout_expected is None:
            if len(self.nodes) > 500:
                raise ValueError("A normal batch is limited to 500 nodes")
            return self
        # Large layouts must be atomic. Keep the larger limit exclusive to geometry.
        allowed = {"id", "position_x", "position_y", "width", "height", "expected"}
        if len({n.id for n in self.nodes}) != len(self.nodes) or any(
            not self.layout_expected.get(item.id)
            or not item.model_fields_set <= allowed
            or not (item.model_fields_set & {"position_x", "position_y", "width", "height"})
            for item in self.nodes
        ):
            raise ValueError("Layout updates require a baseline and geometry fields only")
        return self


class BatchNodePatchResponse(BaseModel):
    updated: list[NodeRead] = Field(default_factory=list)


class RestoreNodesRequest(BaseModel):
    operation_ids: list[str] = Field(min_length=1, max_length=100)


class DeletionBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    purpose: Literal["delete", "cleanup", "history"]
    nodes: dict[str, dict[str, Any]]
    groups: dict[str, list[str]]
    edges: dict[str, tuple[str, str, str | None]]


class BatchNodeDeleteRequest(BaseModel):
    operation_id: str | None = Field(default=None, min_length=8, max_length=64)
    node_ids: list[str] = Field(..., min_length=1, max_length=5000)
    force: bool = False
    expected: DeletionBaseline | None = None

    @model_validator(mode="after")
    def validate_baseline(self) -> BatchNodeDeleteRequest:
        if self.expected is None:
            if len(self.node_ids) > 500:
                raise ValueError("单次批量删除最多 500 个节点")
        elif (
            self.force
            or set(self.node_ids) != set(self.expected.nodes)
            or any(not nid or nid.strip() != nid for nid in self.node_ids)
        ):
            raise ValueError("删除条件必须与所选节点一致，且不可强制执行")
        return self


class BatchNodeDeleteResponse(BaseModel):
    deleted_ids: list[str] = Field(default_factory=list)
    skipped_locked_ids: list[str] = Field(default_factory=list)


class NodeRead(BaseModel):
    id: str
    canvas_id: str
    node_type: NodeType
    title: str
    status: NodeStatus
    execution_mode: ExecutionMode
    position_x: float
    position_y: float
    width: float | None = None
    height: float | None = None
    config: dict[str, Any]
    output: dict[str, Any]
    summary: str
    version: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class EdgeSlotChange(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    expected_slot: str | None
    expected: dict[str, Any] | None = None
    slot: str


class ConnectionConfigChange(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    expected: dict[str, Any]
    config: dict[str, Any]


class ConnectionChanges(BaseModel):
    slot_changes: list[EdgeSlotChange] = Field(default_factory=list, max_length=500)
    node_changes: list[ConnectionConfigChange] = Field(default_factory=list, max_length=2)


class EdgeCreate(ConnectionChanges):
    id: str | None = Field(default=None, max_length=64)
    source_node_id: str = Field(..., min_length=1, max_length=64)
    target_node_id: str = Field(..., min_length=1, max_length=64)
    source_handle: str | None = Field(default=None, max_length=64)
    target_handle: str | None = Field(default=None, max_length=64)
    edge_meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_edge_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not _CLIENT_ID_RE.fullmatch(v):
            raise ValueError("Invalid client edge id format")
        return v


class EdgeUpdate(ConnectionChanges):
    source_node_id: str | None = None
    target_node_id: str | None = None
    expected: dict[str, Any] | None = None
    source_handle: str | None = Field(default=None, max_length=64)
    target_handle: str | None = Field(default=None, max_length=64)
    edge_meta: dict[str, Any] | None = None


class EdgeRead(BaseModel):
    id: str
    canvas_id: str
    source_node_id: str
    target_node_id: str
    source_handle: str | None
    target_handle: str | None
    edge_meta: dict[str, Any]
    created_at: datetime | None = None

    model_config = {"from_attributes": True}


class ThreadCreate(BaseModel):
    title: str | None = Field(default=None, max_length=200)


class ThreadUpdate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


class ThreadRead(BaseModel):
    id: str
    canvas_id: str
    role: str
    title: str
    bound_node_id: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class MessageRead(BaseModel):
    id: str
    thread_id: str
    sender_role: str
    content: str
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    model_config = {"from_attributes": True}


class CanvasCreate(BaseModel):
    title: str = Field(default="未命名画布", min_length=1, max_length=200)
    description: str = ""
    space_type: SpaceType = "personal"
    team_id: str | None = None
    folder_id: str | None = None
    seed_starter_node: bool = False

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("画布名称不能为空")
        return cleaned


class CreativeSpecsGuard(BaseModel):
    expected: dict[str, Any] | None
    # Omit keys only when restoring the original canvas overrides.
    keys: list[Literal["default_ratio", "visual_style", "negative_constraints", "audio_pacing"]] | None = Field(
        default=None, min_length=1, max_length=4
    )


class CanvasUpdate(BaseModel):
    specs_guard: CreativeSpecsGuard | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    cover_url: str | None = None
    space_type: SpaceType | None = None
    team_id: str | None = None
    folder_id: str | None = None
    viewport: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("画布名称不能为空")
        return cleaned

    @field_validator("viewport")
    @classmethod
    def validate_viewport(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return None
        for k, val in v.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if not math.isfinite(float(val)):
                    raise ValueError(f"Invalid non-finite viewport coordinate: {k}")
        return v


class CanvasBatchActionRequest(BaseModel):
    canvas_ids: list[str] = Field(..., min_length=1, max_length=200)
    action: Literal["move_to_folder", "move_to_space", "delete"]
    expected_titles: dict[str, str] | None = Field(default=None, max_length=200)
    source_team_id: str | None = None
    target_folder_id: str | None = None
    target_space_type: SpaceType | None = None
    target_team_id: str | None = None


class PresencePayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0
    spotlight: bool = False
    viewport_w: float | None = None
    viewport_h: float | None = None
    client_id: str | None = Field(default=None, max_length=64)
    active_node_ids: list[str] = Field(default_factory=list, max_length=2000)
    editing_node_id: str | None = Field(default=None, max_length=64)
    editing_node_title: str | None = Field(default=None, max_length=120)

    @field_validator("active_node_ids", mode="after")
    @classmethod
    def clamp_active_node_ids(cls, v: list[str]) -> list[str]:
        return v[:64]


class CanvasRead(BaseModel):
    previous_production_bible: dict[str, Any] | None = Field(default=None, exclude_if=lambda v: v is None)
    id: str
    title: str
    description: str
    space_type: SpaceType = "personal"
    team_id: str | None = None
    folder_id: str | None = None
    cover_url: str | None = None
    viewport: dict[str, Any]
    settings: dict[str, Any] = Field(default_factory=dict)
    owner_id: str | None = None
    owner_name: str = ""
    can_edit: bool = True
    access_role: AccessRole = "owner"
    pending_request_id: str | None = None
    nodes: list[NodeRead] = Field(default_factory=list)
    edges: list[EdgeRead] = Field(default_factory=list)
    threads: list[ThreadRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
