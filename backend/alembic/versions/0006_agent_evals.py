"""Add Agent Spec Governance & Agent Evals control-plane tables and spec_version_id FKs.

Revision ID: 0006_agent_evals
Revises: 0005_usage_audit_logs
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from alembic import op

revision: str = "0006_agent_evals"
down_revision: str | None = "0005_usage_audit_logs"
branch_labels: str | None = None
depends_on: str | None = None


def _json_type() -> sa.JSON:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _ensure_index(
    inspector: sa.Inspector,
    table_name: str,
    index_name: str,
    columns: list[str],
    *,
    unique: bool = False,
) -> None:
    existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name not in existing_indexes:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    # 1. agent_spec_versions
    if "agent_spec_versions" not in existing_tables:
        op.create_table(
            "agent_spec_versions",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("version_tag", sa.String(length=64), nullable=False),
            sa.Column("git_commit", sa.String(length=64), nullable=True),
            sa.Column("spec_hash", sa.String(length=64), nullable=False),
            sa.Column(
                "parent_version_id",
                sa.String(length=64),
                sa.ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("prompt_hash", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("skills_hashes_json", _json_type(), nullable=False),
            sa.Column("tools_hashes_json", _json_type(), nullable=False),
            sa.Column("routing_hash", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("snapshot_json", _json_type(), nullable=False),
            sa.Column("diff_summary_json", _json_type(), nullable=False),
            sa.Column("changelog_md", sa.Text(), nullable=False, server_default=""),
            sa.Column(
                "changelog_source", sa.String(length=32), nullable=False, server_default="auto"
            ),
            sa.Column(
                "changelog_updated_by",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("changelog_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_baseline", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(inspector, "agent_spec_versions", "ix_agent_spec_versions_seq", ["seq"], unique=True)
    _ensure_index(
        inspector,
        "agent_spec_versions",
        "ix_agent_spec_versions_spec_hash",
        ["spec_hash"],
        unique=True,
    )

    # 2. eval_settings (singleton id="default")
    if "eval_settings" not in existing_tables:
        op.create_table(
            "eval_settings",
            sa.Column("id", sa.String(length=32), primary_key=True, server_default="default"),
            sa.Column("encrypted_secrets_json", _json_type(), nullable=False),
            sa.Column("endpoints_json", _json_type(), nullable=False),
            sa.Column("default_candidate_model", sa.String(length=128), nullable=True),
            sa.Column("default_judge_model", sa.String(length=128), nullable=True),
            sa.Column("default_concurrency", sa.Integer(), nullable=True),
            sa.Column("max_cost_cny_per_run", sa.Numeric(12, 4), nullable=True),
            sa.Column("max_total_tokens_per_run", sa.Integer(), nullable=True),
            sa.Column("trial_timeout_sec", sa.Integer(), nullable=True),
            sa.Column("judge_timeout_sec", sa.Integer(), nullable=True),
            sa.Column(
                "updated_by",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    # 3. eval_cases
    if "eval_cases" not in existing_tables:
        op.create_table(
            "eval_cases",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("case_key", sa.String(length=128), nullable=False),
            sa.Column("suite", sa.String(length=64), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("tags_json", _json_type(), nullable=False),
            sa.Column("severity", sa.String(length=32), nullable=False, server_default="normal"),
            sa.Column(
                "execution_mode", sa.String(length=32), nullable=False, server_default="mock_media"
            ),
            sa.Column("default_trials", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("run_config_json", _json_type(), nullable=False),
            sa.Column("initial_canvas_json", _json_type(), nullable=False),
            sa.Column("turns_json", _json_type(), nullable=False),
            sa.Column("lifecycle_hooks_json", _json_type(), nullable=False),
            sa.Column("code_checks_json", _json_type(), nullable=False),
            sa.Column("judge_rubric_json", _json_type(), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=False, server_default="git_yaml"),
            sa.Column("source_audit_id", sa.String(length=64), nullable=True),
            sa.Column("source_run_id", sa.String(length=64), nullable=True),
            sa.Column("yaml_path", sa.String(length=255), nullable=True),
            sa.Column("yaml_content_hash", sa.String(length=64), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("ui_active_override", sa.Boolean(), nullable=True),
            sa.Column("is_archived", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column(
                "created_by",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(inspector, "eval_cases", "ix_eval_cases_case_key", ["case_key"], unique=True)
    _ensure_index(inspector, "eval_cases", "ix_eval_cases_suite", ["suite"])
    _ensure_index(inspector, "eval_cases", "ix_eval_cases_source", ["source"])
    _ensure_index(inspector, "eval_cases", "ix_eval_cases_source_audit_id", ["source_audit_id"])

    # 4. eval_runs
    if "eval_runs" not in existing_tables:
        op.create_table(
            "eval_runs",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column(
                "spec_version_id",
                sa.String(length=64),
                sa.ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "baseline_run_id",
                sa.String(length=64),
                sa.ForeignKey("eval_runs.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("suites_json", _json_type(), nullable=False),
            sa.Column("case_keys_json", _json_type(), nullable=False),
            sa.Column("candidate_model_spec", sa.String(length=128), nullable=False),
            sa.Column("judge_model_spec", sa.String(length=128), nullable=True),
            sa.Column("enable_judge", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "execution_mode", sa.String(length=32), nullable=False, server_default="mock_media"
            ),
            sa.Column("trials_per_case", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("concurrency", sa.Integer(), nullable=False, server_default="4"),
            sa.Column(
                "max_cost_cny", sa.Numeric(12, 4), nullable=False, server_default="20.0000"
            ),
            sa.Column("max_total_tokens", sa.Integer(), nullable=False, server_default="2000000"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="queued"),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("total_trials", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_trials", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("passed_trials", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_trials", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("judge_error_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column(
                "has_unpriced_cost", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column("summary_metrics_json", _json_type(), nullable=False),
            sa.Column(
                "candidate_cost_cny", sa.Numeric(12, 6), nullable=False, server_default="0.000000"
            ),
            sa.Column(
                "judge_cost_cny", sa.Numeric(12, 6), nullable=False, server_default="0.000000"
            ),
            sa.Column(
                "total_cost_cny", sa.Numeric(12, 6), nullable=False, server_default="0.000000"
            ),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_by",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(inspector, "eval_runs", "ix_eval_runs_spec_version_id", ["spec_version_id"])
    _ensure_index(inspector, "eval_runs", "ix_eval_runs_status", ["status"])

    # 5. eval_trial_results
    if "eval_trial_results" not in existing_tables:
        op.create_table(
            "eval_trial_results",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "eval_run_id",
                sa.String(length=64),
                sa.ForeignKey("eval_runs.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "case_id",
                sa.String(length=64),
                sa.ForeignKey("eval_cases.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("case_key_snapshot", sa.String(length=128), nullable=False),
            sa.Column("suite_snapshot", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("trial_index", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="completed"),
            sa.Column("turn_intent_json", _json_type(), nullable=False),
            sa.Column("final_run_status", sa.String(length=32), nullable=True),
            sa.Column("code_passed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("code_assertions_json", _json_type(), nullable=False),
            sa.Column(
                "judge_status", sa.String(length=32), nullable=False, server_default="skipped"
            ),
            sa.Column("judge_score", sa.Float(), nullable=True),
            sa.Column("judge_passed", sa.Boolean(), nullable=True),
            sa.Column("judge_detail_json", _json_type(), nullable=False),
            sa.Column("overall_passed", sa.Boolean(), nullable=True),
            sa.Column("trajectory_json", _json_type(), nullable=False),
            sa.Column("raw_reply", sa.Text(), nullable=False, server_default=""),
            sa.Column("final_reply", sa.Text(), nullable=False, server_default=""),
            sa.Column("outcome_canvas_json", _json_type(), nullable=False),
            sa.Column("steps_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tool_call_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tool_error_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("ttft_ms", sa.Integer(), nullable=True),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("reasoning_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column(
                "candidate_cost_cny", sa.Numeric(12, 6), nullable=False, server_default="0.000000"
            ),
            sa.Column("judge_input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("judge_output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column(
                "judge_cost_cny", sa.Numeric(12, 6), nullable=False, server_default="0.000000"
            ),
            sa.Column(
                "has_unpriced_cost", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(
        inspector, "eval_trial_results", "ix_eval_trial_results_eval_run_id", ["eval_run_id"]
    )
    _ensure_index(inspector, "eval_trial_results", "ix_eval_trial_results_case_id", ["case_id"])
    _ensure_index(
        inspector,
        "eval_trial_results",
        "ix_eval_trial_results_case_key_snapshot",
        ["case_key_snapshot"],
    )
    _ensure_index(
        inspector,
        "eval_trial_results",
        "ix_eval_trial_run_case_idx",
        ["eval_run_id", "case_key_snapshot", "trial_index"],
    )

    # 6. eval_human_reviews
    if "eval_human_reviews" not in existing_tables:
        op.create_table(
            "eval_human_reviews",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("case_key", sa.String(length=128), nullable=False),
            sa.Column(
                "baseline_run_id",
                sa.String(length=64),
                sa.ForeignKey("eval_runs.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "candidate_run_id",
                sa.String(length=64),
                sa.ForeignKey("eval_runs.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("left_trial_id", sa.String(length=64), nullable=True),
            sa.Column("right_trial_id", sa.String(length=64), nullable=True),
            sa.Column("verdict", sa.String(length=32), nullable=False),
            sa.Column("human_score", sa.Float(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=False, server_default=""),
            sa.Column(
                "reviewer_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(inspector, "eval_human_reviews", "ix_eval_human_reviews_case_key", ["case_key"])

    # 7. Extend existing agent_runs & usage_audit_logs with agent_spec_version_id
    is_sqlite = bind.dialect.name == "sqlite"
    for tbl, idx_name in (
        ("agent_runs", "ix_agent_runs_agent_spec_version_id"),
        ("usage_audit_logs", "ix_usage_audit_logs_agent_spec_version_id"),
    ):
        if tbl in existing_tables:
            cols = {c["name"] for c in inspector.get_columns(tbl)}
            if "agent_spec_version_id" not in cols:
                if is_sqlite:
                    # In-place ALTER TABLE ADD COLUMN: NEVER use batch_alter_table on SQLite
                    # because table rebuild runs DROP TABLE agent_runs, which cascade-deletes
                    # all task_items under PRAGMA foreign_keys=ON.
                    op.execute(
                        sa.text(
                            f"ALTER TABLE {tbl} ADD COLUMN agent_spec_version_id VARCHAR(64) "
                            "REFERENCES agent_spec_versions(id) ON DELETE SET NULL"
                        )
                    )
                else:
                    op.add_column(
                        tbl,
                        sa.Column(
                            "agent_spec_version_id",
                            sa.String(length=64),
                            sa.ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
                            nullable=True,
                        ),
                    )
            _ensure_index(inspector, tbl, idx_name, ["agent_spec_version_id"])

    # 8. Partial unique indexes for atomic single-active-run / single-baseline / dedup
    if is_pg or is_sqlite:
        baseline_pred = "is_baseline IS TRUE" if is_pg else "is_baseline = 1"
        op.execute(
            sa.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_runs_single_active "
                "ON eval_runs ((1)) "
                "WHERE status IN ('queued', 'running', 'cancelling')"
            )
        )
        op.execute(
            sa.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_spec_single_baseline "
                f"ON agent_spec_versions ((1)) WHERE {baseline_pred}"
            )
        )
        op.execute(
            sa.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_cases_source_audit_id "
                "ON eval_cases (source_audit_id) "
                "WHERE source_audit_id IS NOT NULL"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"
    is_sqlite = bind.dialect.name == "sqlite"

    # 1. Remove agent_spec_version_id from existing tables before dropping agent_spec_versions
    for tbl, idx_name in (
        ("usage_audit_logs", "ix_usage_audit_logs_agent_spec_version_id"),
        ("agent_runs", "ix_agent_runs_agent_spec_version_id"),
    ):
        if tbl not in existing_tables:
            continue
        indexes = {idx["name"] for idx in inspector.get_indexes(tbl)}
        if idx_name in indexes:
            op.drop_index(idx_name, table_name=tbl)
        cols = {c["name"] for c in inspector.get_columns(tbl)}
        if "agent_spec_version_id" in cols:
            if is_sqlite:
                # In-place DROP COLUMN (zero table rebuild; preserves all task_items under FK CASCADE).
                try:
                    op.execute(sa.text(f"ALTER TABLE {tbl} DROP COLUMN agent_spec_version_id"))
                except OperationalError as exc:
                    raise RuntimeError(
                        f"Cannot downgrade 0006_agent_evals in-place on SQLite table '{tbl}': "
                        "SQLite databases initialized via Base.metadata.create_all() define "
                        "agent_spec_version_id with a table-level FOREIGN KEY constraint, which "
                        "SQLite cannot drop via ALTER TABLE DROP COLUMN without recreating the "
                        "table (and table rebuild under PRAGMA foreign_keys=ON would cascade-delete "
                        "task_items). Databases upgraded via Alembic 0005 -> 0006 downgrade cleanly."
                    ) from exc
            else:
                op.drop_column(tbl, "agent_spec_version_id")

    # 2. Drop partial unique indexes
    if is_pg or is_sqlite:
        op.execute(sa.text("DROP INDEX IF EXISTS uq_eval_runs_single_active"))
        op.execute(sa.text("DROP INDEX IF EXISTS uq_agent_spec_single_baseline"))
        op.execute(sa.text("DROP INDEX IF EXISTS uq_eval_cases_source_audit_id"))

    # 3. Drop new tables in reverse FK dependency order
    for tbl in (
        "eval_human_reviews",
        "eval_trial_results",
        "eval_runs",
        "eval_cases",
        "eval_settings",
        "agent_spec_versions",
    ):
        if tbl in existing_tables:
            op.drop_table(tbl)
