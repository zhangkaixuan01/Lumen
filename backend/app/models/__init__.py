"""Export all ORM models for Alembic autogenerate discovery."""

from app.models.asset import Asset
from app.models.audit import UsageAuditLog
from app.models.base import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.collaboration import (
    EditPermissionGrant,
    EditPermissionRequest,
    UserNotification,
)
from app.models.direct_job import DirectJob
from app.models.evals import (
    AgentSpecVersion,
    EvalCase,
    EvalHumanReview,
    EvalRun,
    EvalSettings,
    EvalTrialResult,
)
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.mcp_connector import UserMcpConnector
from app.models.pg_indexes import register_pg_indexes
from app.models.style_card import UserStyleCard
from app.models.task import AgentRun, TaskItem
from app.models.team import Team, TeamMember
from app.models.thread import Message, Thread
from app.models.user import User
from app.models.voice_clone import UserVoiceClone

register_pg_indexes(Base.metadata)

__all__ = [
    "AgentRun",
    "AgentSpecVersion",
    "Asset",
    "Base",
    "Canvas",
    "CanvasEdge",
    "CanvasFolder",
    "CanvasNode",
    "DirectJob",
    "EditPermissionGrant",
    "EditPermissionRequest",
    "EvalCase",
    "EvalHumanReview",
    "EvalRun",
    "EvalSettings",
    "EvalTrialResult",
    "Message",
    "TaskItem",
    "Team",
    "TeamMember",
    "Thread",
    "UsageAuditLog",
    "User",
    "UserMcpConnector",
    "UserNotification",
    "UserStyleCard",
    "UserVoiceClone",
    "WorkflowTemplate",
]
