from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.schema import CreateIndex

from alembic import context
from app.core.config import get_settings
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    return get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    def include_object(obj, name, type_, reflected, compare_to):
        # Alembic does not apply Index.ddl_if when comparing metadata.
        if type_ == "index" and connection.dialect.name != "postgresql" and obj.info.get("postgresql_only"):
            return False
        if connection.dialect.name != "sqlite":
            return True
        # SQLite reflection drops DESC on index expressions. Only skip an exact DDL match.
        if type_ == "index" and compare_to is not None and not reflected:
            stored = connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)
            ).scalar()
            return stored != str(CreateIndex(obj).compile(dialect=connection.dialect))
        # SQLite's inspector loses the ON DELETE action on inline REFERENCES added by 0006.
        # Check both the model and SQLite itself before suppressing a spurious drop/recreate.
        if type_ == "foreign_key_constraint" and obj.table.name in ("agent_runs", "usage_audit_logs"):
            if (
                list(obj.column_keys) != ["agent_spec_version_id"]
                or obj.elements[0].target_fullname != "agent_spec_versions.id"
            ):
                return True
            column = target_metadata.tables[obj.table.name].c.agent_spec_version_id
            model = next(iter(column.foreign_keys), None)
            if not model or model.target_fullname != obj.elements[0].target_fullname or model.ondelete != "SET NULL":
                return True
            if model.onupdate or model.deferrable or model.initially or model.name:
                return True
            keys = connection.exec_driver_sql(
                'SELECT "table", "to", on_update, on_delete FROM pragma_foreign_key_list(?) WHERE "from"=?',
                (obj.table.name, column.name),
            ).all()
            return keys != [("agent_spec_versions", "id", "NO ACTION", "SET NULL")]
        return True

    context.configure(
        include_object=include_object,
        connection=connection,
        target_metadata=target_metadata,
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = get_url()
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
