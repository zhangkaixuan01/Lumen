"""ORM models for Agent Spec Governance and Agent Evals control plane."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.user import User


class AgentSpecVersion(TimestampMixin, Base):
    """Immutable snapshot of the Agent prompt, skills, tools, and routing specification."""

    __tablename__ = "agent_spec_versions"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("spc")
    )
    seq: Mapped[int] = mapped_column(Integer, unique=True, index=True, nullable=False)
    version_tag: Mapped[str] = mapped_column(String(64), nullable=False)
    git_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    spec_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    parent_version_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
        nullable=True,
    )

    prompt_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    skills_hashes_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    tools_hashes_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    routing_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)

    snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    diff_summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )

    changelog_md: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # auto | git_yaml | cli | manual_ui
    changelog_source: Mapped[str] = mapped_column(String(32), default="auto", nullable=False)
    changelog_updated_by: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    changelog_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    changelog_updated_by_user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[changelog_updated_by],
        lazy="raise",
        passive_deletes=True,
    )


class EvalSettings(TimestampMixin, Base):
    """Singleton super-admin configuration for dedicated eval API keys and execution guardrails."""

    __tablename__ = "eval_settings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    encrypted_secrets_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    endpoints_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    default_candidate_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    default_judge_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    default_concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_cost_cny_per_run: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    max_total_tokens_per_run: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trial_timeout_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    judge_timeout_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)

    updated_by: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    updated_by_user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[updated_by],
        lazy="raise",
        passive_deletes=True,
    )


class EvalCase(TimestampMixin, Base):
    """Evaluation test case synced from Git YAML baselines, production audits, or manual edits."""

    __tablename__ = "eval_cases"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("evc")
    )
    case_key: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    suite: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)

    tags_json: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    # critical | normal | low
    severity: Mapped[str] = mapped_column(String(32), default="normal", nullable=False)
    # mock_media | live_media
    execution_mode: Mapped[str] = mapped_column(String(32), default="mock_media", nullable=False)
    default_trials: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    run_config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    initial_canvas_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    turns_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, default=list, nullable=False
    )
    lifecycle_hooks_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    code_checks_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    judge_rubric_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )

    # git_yaml | prod_audit | manual
    source: Mapped[str] = mapped_column(String(32), default="git_yaml", index=True, nullable=False)
    source_audit_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    source_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    yaml_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    yaml_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    ui_active_override: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    created_by: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_by_user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[created_by],
        lazy="raise",
        passive_deletes=True,
    )


class EvalRun(TimestampMixin, Base):
    """Execution record for a single Agent evaluation batch against a specific AgentSpecVersion."""

    __tablename__ = "eval_runs"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("evr")
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    spec_version_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    baseline_run_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("eval_runs.id", ondelete="SET NULL"), nullable=True
    )

    suites_json: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    case_keys_json: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    candidate_model_spec: Mapped[str] = mapped_column(String(128), nullable=False)
    judge_model_spec: Mapped[str | None] = mapped_column(String(128), nullable=True)
    enable_judge: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(32), default="mock_media", nullable=False)
    trials_per_case: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    concurrency: Mapped[int] = mapped_column(Integer, default=4, nullable=False)
    max_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), default=Decimal("20.0000"), nullable=False
    )
    max_total_tokens: Mapped[int] = mapped_column(Integer, default=2_000_000, nullable=False)

    # queued | running | cancelling | completed | budget_stopped | failed | cancelled
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    total_trials: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completed_trials: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    passed_trials: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_trials: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    judge_error_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    has_unpriced_cost: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    summary_metrics_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    candidate_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0"), nullable=False
    )
    judge_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0"), nullable=False
    )
    total_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0"), nullable=False
    )

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    spec_version: Mapped[AgentSpecVersion | None] = relationship(
        "AgentSpecVersion",
        foreign_keys=[spec_version_id],
        lazy="raise",
        passive_deletes=True,
    )
    created_by_user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[created_by],
        lazy="raise",
        passive_deletes=True,
    )


class EvalTrialResult(TimestampMixin, Base):
    """Per-trial trajectory, L1 code assertions, L2 judge verdict, and telemetry."""

    __tablename__ = "eval_trial_results"
    __table_args__ = (
        Index("ix_eval_trial_run_case_idx", "eval_run_id", "case_key_snapshot", "trial_index"),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("evt")
    )
    eval_run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("eval_runs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    case_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("eval_cases.id", ondelete="SET NULL"), index=True, nullable=True
    )
    case_key_snapshot: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    suite_snapshot: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    trial_index: Mapped[int] = mapped_column(Integer, nullable=False)

    # completed | failed | timeout | cancelled
    status: Mapped[str] = mapped_column(String(32), default="completed", nullable=False)
    turn_intent_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    final_run_status: Mapped[str | None] = mapped_column(String(32), nullable=True)

    code_passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    code_assertions_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, default=list, nullable=False
    )

    # passed | failed | skipped | unknown | error
    judge_status: Mapped[str] = mapped_column(String(32), default="skipped", nullable=False)
    judge_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    judge_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    judge_detail_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )

    overall_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    trajectory_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )
    raw_reply: Mapped[str] = mapped_column(Text, default="", nullable=False)
    final_reply: Mapped[str] = mapped_column(Text, default="", nullable=False)
    outcome_canvas_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=dict, nullable=False
    )

    steps_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tool_error_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ttft_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    candidate_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0"), nullable=False
    )

    judge_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    judge_output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    judge_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0"), nullable=False
    )
    has_unpriced_cost: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    eval_run: Mapped[EvalRun] = relationship(
        "EvalRun",
        foreign_keys=[eval_run_id],
        lazy="raise",
        passive_deletes=True,
    )
    case: Mapped[EvalCase | None] = relationship(
        "EvalCase",
        foreign_keys=[case_id],
        lazy="raise",
        passive_deletes=True,
    )


class EvalHumanReview(TimestampMixin, Base):
    """Inline or side-by-side human review verdict on an evaluation case comparison."""

    __tablename__ = "eval_human_reviews"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("evh")
    )
    case_key: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    baseline_run_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("eval_runs.id", ondelete="SET NULL"), nullable=True
    )
    candidate_run_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("eval_runs.id", ondelete="SET NULL"), nullable=True
    )
    left_trial_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    right_trial_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # left_better | right_better | tie | both_bad | pass | fail | note
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    human_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    reviewer_user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    baseline_run: Mapped[EvalRun | None] = relationship(
        "EvalRun",
        foreign_keys=[baseline_run_id],
        lazy="raise",
        passive_deletes=True,
    )
    candidate_run: Mapped[EvalRun | None] = relationship(
        "EvalRun",
        foreign_keys=[candidate_run_id],
        lazy="raise",
        passive_deletes=True,
    )
    reviewer_user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[reviewer_user_id],
        lazy="raise",
        passive_deletes=True,
    )
