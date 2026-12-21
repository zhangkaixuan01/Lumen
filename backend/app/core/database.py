"""Async SQLAlchemy 2.0 database engine & session management."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session
from sqlalchemy.orm.session import SessionTransactionOrigin

from app.core.config import get_settings
from app.models import Base

logger = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.database_url
        kwargs: dict[str, Any] = {"echo": False, "pool_pre_ping": True}
        is_sqlite = url.startswith("sqlite")
        is_sqlite_file = False
        if is_sqlite:
            # Ensure parent directory exists for local SQLite file
            if ":///" in url:
                raw_path = url.split(":///", 1)[1].split("?", 1)[0]
                if raw_path and raw_path != ":memory:" and "mode=memory" not in url:
                    is_sqlite_file = True
                    Path(raw_path).resolve().parent.mkdir(parents=True, exist_ok=True)
        else:
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 10
            kwargs["pool_recycle"] = 1800
        _engine = create_async_engine(url, **kwargs)
        if is_sqlite:

            @event.listens_for(_engine.sync_engine, "connect")
            def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                if is_sqlite_file:
                    cursor.execute("PRAGMA busy_timeout=5000")
                    cursor.execute("PRAGMA journal_mode=WAL")
                cursor.close()

    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    if sb_mod is not None:
        override = sb_mod.eval_session_factory_override.get()
        if override is not None:
            return override
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


_TX_WRITE_TRACKER_INSTALLED = False


def _install_tx_write_tracker() -> None:
    """Track per-transaction writes/locks on all Sessions so `release_readonly_tx` never commits dirty work."""
    global _TX_WRITE_TRACKER_INSTALLED
    if _TX_WRITE_TRACKER_INSTALLED:
        return
    _TX_WRITE_TRACKER_INSTALLED = True

    @event.listens_for(Session, "after_flush")
    def _mark_tx_dirty_on_flush(session: Session, _flush_context: Any) -> None:
        session.info["_tx_has_writes"] = True

    @event.listens_for(Session, "do_orm_execute")
    def _mark_tx_dirty_on_execute(execute_state: Any) -> None:
        if (
            execute_state.is_insert
            or execute_state.is_update
            or execute_state.is_delete
            or not execute_state.is_select
            or getattr(execute_state.statement, "_for_update_arg", None) is not None
        ):
            execute_state.session.info["_tx_has_writes"] = True

    @event.listens_for(Session, "after_transaction_end")
    def _clear_tx_dirty_on_root_end(session: Session, transaction: Any) -> None:
        if getattr(transaction, "parent", None) is None and not session.in_transaction():
            session.info["_tx_has_writes"] = False


_install_tx_write_tracker()


async def release_readonly_tx(db: AsyncSession | None) -> bool:
    """Release an idle read-only transaction before external I/O without expiring ORM state."""
    if db is None or not callable(getattr(db, "in_transaction", None)):
        return False
    if (
        db.in_transaction()
        and getattr(db, "is_active", True)
        and not bool((getattr(db, "info", None) or {}).get("_tx_has_writes"))
        and not (db.new or db.dirty or db.deleted or db.in_nested_transaction())
    ):
        sync_sess = getattr(db, "sync_session", None)
        if sync_sess is not None:
            if getattr(sync_sess, "expire_on_commit", False):
                return False
            if getattr(sync_sess, "_trans_context_manager", None) is not None:
                return False
            tx = sync_sess.get_transaction()
            if (
                tx is None
                or getattr(tx, "origin", None) is not SessionTransactionOrigin.AUTOBEGIN
            ):
                return False
        await db.commit()
        return True
    return False


async def init_db_tables() -> None:
    """Ensure all ORM tables exist (used in local dev & SQLite test suites; production uses Alembic)."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        dialect_name = conn.dialect.name
        if dialect_name == "postgresql":
            await conn.execute(
                text(
                    "ALTER TABLE canvas_folders ADD COLUMN IF NOT EXISTS "
                    "settings JSONB NOT NULL DEFAULT '{}'::jsonb"
                )
            )
            await conn.execute(
                text("ALTER TABLE teams ADD COLUMN IF NOT EXISTS invite_code VARCHAR(64)")
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_teams_invite_code "
                    "ON teams (invite_code)"
                )
            )
            has_is_admin_col = (
                await conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'users' AND column_name = 'is_admin'"
                    )
                )
            ).scalar() is not None
            await conn.execute(
                text(
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                    "is_admin BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                    "must_change_password BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            if not has_is_admin_col:
                await conn.execute(
                    text(
                        "UPDATE users SET is_admin = TRUE "
                        "WHERE lower(username) = 'admin' "
                        "AND NOT EXISTS (SELECT 1 FROM users WHERE is_admin = TRUE)"
                    )
                )
            await conn.execute(
                text(
                    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS "
                    "agent_spec_version_id VARCHAR(64) "
                    "REFERENCES agent_spec_versions(id) ON DELETE SET NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_agent_runs_agent_spec_version_id "
                    "ON agent_runs (agent_spec_version_id)"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE usage_audit_logs ADD COLUMN IF NOT EXISTS "
                    "agent_spec_version_id VARCHAR(64) "
                    "REFERENCES agent_spec_versions(id) ON DELETE SET NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_usage_audit_logs_agent_spec_version_id "
                    "ON usage_audit_logs (agent_spec_version_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_runs_single_active "
                    "ON eval_runs ((1)) "
                    "WHERE status IN ('queued', 'running', 'cancelling')"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_spec_single_baseline "
                    "ON agent_spec_versions ((1)) "
                    "WHERE is_baseline IS TRUE"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_cases_source_audit_id "
                    "ON eval_cases (source_audit_id) "
                    "WHERE source_audit_id IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_lower_username "
                    "ON users (lower(username))"
                )
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_assets_object_key ON assets (object_key)")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_assets_lower_object_key "
                    "ON assets (lower(object_key))"
                )
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_assets_created_at ON assets (created_at)")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_assets_meta_user_created "
                    "ON assets ((meta->>'user_id'), created_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_assets_meta_team_created "
                    "ON assets ((meta->>'team_id'), created_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_edges_source_node_id "
                    "ON canvas_edges (source_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_edges_target_node_id "
                    "ON canvas_edges (target_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_threads_bound_node_id "
                    "ON threads (bound_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_task_items_target_node_id "
                    "ON task_items (target_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_messages_thread_created "
                    "ON messages (thread_id, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_agent_runs_canvas_created "
                    "ON agent_runs (canvas_id, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_user_notifications_recipient_read_created "
                    "ON user_notifications (recipient_user_id, is_read, created_at DESC)"
                )
            )
            # --- 0008 performance indexes (PostgreSQL) ---
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_nodes_generating_partial "
                    "ON canvas_nodes (updated_at) WHERE status = 'generating'"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_usage_audit_logs_running_partial "
                    "ON usage_audit_logs (started_at) WHERE status = 'running'"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_usage_audit_logs_folder_started "
                    "ON usage_audit_logs (folder_id, started_at DESC, id DESC) "
                    "WHERE folder_id IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_agent_runs_active_partial "
                    "ON agent_runs (status, canvas_id, updated_at DESC) "
                    "WHERE status IN ('planning','running','waiting_generation','waiting_approval','queued')"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_agent_runs_thread_status_created "
                    "ON agent_runs (thread_id, status, created_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_task_items_active_partial "
                    "ON task_items (status, assigned_agent, updated_at) "
                    "WHERE status IN ('pending','ready','running')"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_task_items_run_created "
                    "ON task_items (run_id, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_task_items_running_requester_agent "
                    "ON task_items ((result_payload->>'requester_user_id'), assigned_agent) "
                    "WHERE status = 'running'"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvases_user_space_updated "
                    "ON canvases (user_id, space_type, updated_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvases_team_space_updated "
                    "ON canvases (team_id, space_type, updated_at DESC) "
                    "WHERE team_id IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvases_folder_updated_id "
                    "ON canvases (folder_id, updated_at DESC, id DESC) "
                    "WHERE folder_id IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_edges_canvas_created_id "
                    "ON canvas_edges (canvas_id, created_at, id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_edit_perm_req_pending_lookup "
                    "ON edit_permission_requests (requester_user_id, resource_type, resource_id, created_at DESC) "
                    "WHERE status = 'pending'"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_user_notifications_recipient_created "
                    "ON user_notifications (recipient_user_id, created_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_user_notifications_edit_req_id "
                    "ON user_notifications ((payload->>'request_id')) "
                    "WHERE kind = 'edit_request'"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_workflow_templates_team_created "
                    "ON workflow_templates ((graph_data->>'team_id'), created_at DESC) "
                    "WHERE space_type = 'team'"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_workflow_templates_space_created "
                    "ON workflow_templates (space_type, created_at DESC)"
                )
            )
        elif dialect_name == "sqlite":
            pragma_rows = (await conn.execute(text("PRAGMA table_info(canvas_folders)"))).fetchall()
            col_names = {str(row[1]) for row in pragma_rows}
            if pragma_rows and "settings" not in col_names:
                await conn.execute(
                    text("ALTER TABLE canvas_folders ADD COLUMN settings JSON NOT NULL DEFAULT '{}'")
                )
            user_rows = (await conn.execute(text("PRAGMA table_info(users)"))).fetchall()
            user_cols = {str(row[1]) for row in user_rows}
            if user_rows and "is_admin" not in user_cols:
                await conn.execute(
                    text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0")
                )
                await conn.execute(
                    text(
                        "UPDATE users SET is_admin = 1 "
                        "WHERE lower(username) = 'admin' "
                        "AND NOT EXISTS (SELECT 1 FROM users WHERE is_admin = 1)"
                    )
                )
            if user_rows and "must_change_password" not in user_cols:
                await conn.execute(
                    text(
                        "ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 0"
                    )
                )
            team_pragma = (await conn.execute(text("PRAGMA table_info(teams)"))).fetchall()
            team_cols = {str(row[1]) for row in team_pragma}
            if team_pragma and "invite_code" not in team_cols:
                await conn.execute(text("ALTER TABLE teams ADD COLUMN invite_code VARCHAR(64)"))
                await conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS ix_teams_invite_code "
                        "ON teams (invite_code)"
                    )
                )
            run_pragma = (await conn.execute(text("PRAGMA table_info(agent_runs)"))).fetchall()
            run_cols = {str(row[1]) for row in run_pragma}
            if run_pragma and "agent_spec_version_id" not in run_cols:
                await conn.execute(
                    text(
                        "ALTER TABLE agent_runs ADD COLUMN agent_spec_version_id VARCHAR(64) "
                        "REFERENCES agent_spec_versions(id) ON DELETE SET NULL"
                    )
                )
                await conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_agent_runs_agent_spec_version_id "
                        "ON agent_runs (agent_spec_version_id)"
                    )
                )
            audit_pragma = (
                await conn.execute(text("PRAGMA table_info(usage_audit_logs)"))
            ).fetchall()
            audit_cols = {str(row[1]) for row in audit_pragma}
            if audit_pragma and "agent_spec_version_id" not in audit_cols:
                await conn.execute(
                    text(
                        "ALTER TABLE usage_audit_logs ADD COLUMN agent_spec_version_id VARCHAR(64) "
                        "REFERENCES agent_spec_versions(id) ON DELETE SET NULL"
                    )
                )
                await conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_usage_audit_logs_agent_spec_version_id "
                        "ON usage_audit_logs (agent_spec_version_id)"
                    )
                )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_runs_single_active "
                    "ON eval_runs ((1)) "
                    "WHERE status IN ('queued', 'running', 'cancelling')"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_spec_single_baseline "
                    "ON agent_spec_versions ((1)) "
                    "WHERE is_baseline = 1"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_cases_source_audit_id "
                    "ON eval_cases (source_audit_id) "
                    "WHERE source_audit_id IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_lower_username "
                    "ON users (lower(username))"
                )
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_assets_object_key ON assets (object_key)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_assets_created_at ON assets (created_at)")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_edges_source_node_id "
                    "ON canvas_edges (source_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_edges_target_node_id "
                    "ON canvas_edges (target_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_threads_bound_node_id "
                    "ON threads (bound_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_task_items_target_node_id "
                    "ON task_items (target_node_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_messages_thread_created "
                    "ON messages (thread_id, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_agent_runs_canvas_created "
                    "ON agent_runs (canvas_id, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_user_notifications_recipient_read_created "
                    "ON user_notifications (recipient_user_id, is_read, created_at DESC)"
                )
            )
            # --- 0008 portable B-tree performance indexes (SQLite) ---
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_agent_runs_thread_status_created "
                    "ON agent_runs (thread_id, status, created_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_task_items_run_created "
                    "ON task_items (run_id, created_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvases_user_space_updated "
                    "ON canvases (user_id, space_type, updated_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_canvas_edges_canvas_created_id "
                    "ON canvas_edges (canvas_id, created_at, id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_user_notifications_recipient_created "
                    "ON user_notifications (recipient_user_id, created_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_workflow_templates_space_created "
                    "ON workflow_templates (space_type, created_at DESC)"
                )
            )


async def ensure_default_admin_user(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> bool:
    """Seed default superadmin `admin` ONLY on a brand-new completely empty `users` table.

    Rules:
    - If ANY user already exists in `users`: NEVER auto-create `admin/admin` and NEVER
      auto-re-promote an existing/revoked `admin`. If no superadmin exists, log a warning
      instructing the operator to run `python -m app.cli admin grant <username>`.
    - Only when `users` is completely empty: create `admin` with password from
      `BOOTSTRAP_ADMIN_PASSWORD` (default `admin`), `is_admin=True`, `must_change_password=True`,
      and a default Team inside an `IntegrityError`-guarded transaction (safe under multi-worker races).
    Returns True if a new default admin was created.
    """
    from app.core.security import hash_password
    from app.models.team import Team
    from app.models.user import User

    factory = session_factory or get_session_factory()
    async with factory() as db:
        has_any_user = await db.scalar(select(User.id).limit(1))
        if has_any_user is not None:
            has_any_admin = await db.scalar(
                select(User.id).where(User.is_admin.is_(True)).limit(1)
            )
            if has_any_admin is None:
                logger.warning(
                    "No superadmin user exists; run `python -m app.cli admin grant <username>` to promote one."
                )
            return False

        settings = get_settings()
        initial_pw = (settings.bootstrap_admin_password or "").strip()
        if not initial_pw:
            logger.info(
                "BOOTSTRAP_ADMIN_PASSWORD is empty; skipping automatic default admin creation. "
                "Run `python -m app.cli admin grant <username>` after registering a user."
            )
            return False
        if settings.app_env not in ("development", "dev", "local", "test") and (
            settings.bootstrap_admin_password == "admin" or initial_pw == "admin"
        ):
            logger.warning(
                "Bootstrapping default superadmin 'admin' with default password 'admin' in %s environment! "
                "Sign in and change the password immediately or configure BOOTSTRAP_ADMIN_PASSWORD.",
                settings.app_env,
            )

        admin_user = User(
            username="admin",
            nickname="管理员",
            password_hash=hash_password(initial_pw),
            is_admin=True,
            must_change_password=True,
        )
        try:
            db.add(admin_user)
            await db.flush()
            db.add(
                Team(
                    owner_id=admin_user.id,
                    name="管理员的团队",
                    is_default=True,
                )
            )
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return False
        logger.warning(
            "Bootstrapped default superadmin 'admin' (must_change_password=True). "
            "Sign in and set a strong password immediately."
        )
        return True


async def get_db() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def close_db() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
