"""Global pytest configuration for strict SQLite foreign-key enforcement & state hygiene.

Enabling ``PRAGMA foreign_keys=ON`` on every SQLite test connection ensures that:
1. ``passive_deletes=True`` cascades behave identically to production PostgreSQL.
2. ORM Unit-of-Work flush ordering bugs (e.g. missing child->parent relationships)
   fail immediately in CI rather than surfacing only on PostgreSQL.
3. Process-wide caches such as ``cached_spec_version_id`` never leak across tests.
"""

from __future__ import annotations

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.evals.sandbox_context import set_cached_spec_version_id
from app.services.usage_audit import (
    clear_spec_version_existence_cache,
    set_audit_session_factory,
)


@event.listens_for(Engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    module_name = type(dbapi_connection).__module__
    if "sqlite" not in module_name.lower():
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


@pytest.fixture(autouse=True)
def _reset_process_caches():
    set_cached_spec_version_id(None)
    set_audit_session_factory(None)
    clear_spec_version_existence_cache()
    yield
    set_cached_spec_version_id(None)
    set_audit_session_factory(None)
    clear_spec_version_existence_cache()
