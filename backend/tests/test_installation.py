"""New installs, existing data and deployment checks must have distinct outcomes."""

import asyncio
import os
import secrets
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import database
from app.core.config import Settings
from app.models import Base
from app.models.team import Team
from app.models.user import User


@pytest.fixture
async def installation(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/install.db",
        app_env="production",
        jwt_secret_key=secrets.token_hex(32),
        bootstrap_admin_password="",
        storage_provider="local",
    )
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    postgres = os.getenv("LUMEN_TEST_POSTGRES") == "1"
    schema = "test_install_" + secrets.token_hex(8)
    if postgres:
        settings.database_url = os.environ["DATABASE_URL"]
        assert settings.database_url.startswith("postgresql+asyncpg://")
        engine = create_async_engine(settings.database_url, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    head = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_current_head()
    async with engine.begin() as conn:
        if postgres:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE TABLE alembic_version(version_num VARCHAR(64) NOT NULL)"))
        await conn.execute(text("INSERT INTO alembic_version VALUES (:head)"), {"head": head})
    try:
        yield settings, factory
    finally:
        if postgres:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def counts(factory):
    async with factory() as db:
        return (await db.scalar(select(func.count(User.id))), await db.scalar(select(func.count(Team.id))))


@pytest.mark.parametrize("env", ["production", "staging"])
@pytest.mark.parametrize("raw", ["admin", "  ", " short123", "short123 ", "abcde", "a" * 129, "a\nbbbbbb"])
async def test_invalid_initial_password_never_seeds(installation, env, raw):
    settings, factory = installation
    settings.app_env, settings.bootstrap_admin_password = env, raw
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_PASSWORD"):
        await database.ensure_default_admin_user(factory)
    assert await counts(factory) == (0, 0)


async def test_skip_existing_and_concurrent(installation):
    settings, factory = installation
    assert not await database.ensure_default_admin_user(factory)
    assert await counts(factory) == (0, 0)
    settings.bootstrap_admin_password = "😃" * 128
    created = await asyncio.gather(*(database.ensure_default_admin_user(factory) for _ in range(2)))
    assert sorted(created) == [False, True]
    assert await counts(factory) == (1, 1)
    from app.core.security import verify_password

    async with factory() as db:
        user = await db.scalar(select(User))
        assert user.is_admin and user.must_change_password and verify_password("😃" * 128, user.password_hash)
        user.is_admin = False
        await db.commit()
    settings.bootstrap_admin_password = "admin"
    assert not await database.ensure_default_admin_user(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        assert not user.is_admin and verify_password("😃" * 128, user.password_hash)


async def test_unmigrated_database_does_not_bootstrap(installation):
    settings, factory = installation
    settings.bootstrap_admin_password = "not-a-default"
    async with factory.begin() as db:
        await db.execute(text("UPDATE alembic_version SET version_num='old'"))
    with pytest.raises(RuntimeError, match="alembic"):
        await database.ensure_default_admin_user(factory)
    assert await counts(factory) == (0, 0)


async def test_real_startup_rejects_unsafe_new_install(installation, monkeypatch):
    from app import main

    settings, factory = installation
    settings.bootstrap_admin_password = "admin"
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(database, "get_session_factory", lambda: factory)

    async def noop():
        pass

    monkeypatch.setattr("app.evals.spec_registry.ensure_current_agent_spec_version", noop)
    monkeypatch.setattr("app.evals.dataset_loader.sync_git_eval_cases", noop)
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_PASSWORD"):
        async with main.lifespan(main.app):
            pytest.fail("unsafe installation started")
    assert await counts(factory) == (0, 0)


async def test_credential_recovery_and_stale_writes(installation, monkeypatch):
    from fastapi import HTTPException

    from app.api.v1.settings import ProviderSettingsUpdate, _build_state, update_my_provider_settings
    from app.core import crypto
    from app.core.user_credentials import apply_user_credentials_patch, read_user_credentials

    settings, factory = installation
    original = settings.jwt_secret_key

    def switch(key):
        settings.jwt_secret_key = key
        crypto._fernet.cache_clear()

    monkeypatch.setattr(crypto, "get_settings", lambda: settings)
    try:
        switch(original)
        async with factory.begin() as db:
            user = User(username="recovery", nickname="test", password_hash="unused")
            apply_user_credentials_patch(user, {"deepseek_api_key": "private-original", "kling_api_key": "old-key"})
            db.add(user)
        raw = dict(user.provider_credentials)
        initial = _build_state(user)
        switch(secrets.token_hex(32))
        broken = _build_state(user)
        assert broken.revision != initial.revision
        assert not broken.deepseek_enabled and broken.fields["deepseek_api_key"].unreadable
        assert not broken.fields["minimax_api_key"].unreadable
        assert not read_user_credentials(user)
        assert not any(secret in broken.model_dump_json() for secret in [*raw.values(), "private-original"])

        async def put(**kwargs):
            async with factory() as db:
                return await update_my_provider_settings(ProviderSettingsUpdate(**kwargs), user, db)

        for change in [
            dict(deepseek_api_key=""),
            dict(deepseek_api_key="abc"),
            dict(kling_access_key="ak", kling_secret_key="sk"),
            dict(deepseek_api_key="", confirm_unreadable=["deepseek_api_key"]),
        ]:
            with pytest.raises(HTTPException) as e:
                await put(**change)
            assert e.value.status_code == 409
        next_state = await put(
            deepseek_api_key="   ", kling_api_key="••••", minimax_api_key="other", expected_revision=broken.revision
        )
        assert next_state.minimax_enabled
        async with factory() as db:
            saved = await db.get(User, user.id)
            assert raw.items() <= saved.provider_credentials.items()
        switch(original)
        assert read_user_credentials(saved) == {"deepseek_api_key": "private-original", "kling_api_key": "old-key"}
        with pytest.raises(HTTPException) as e:
            await put(
                deepseek_api_key="", expected_revision=next_state.revision, confirm_unreadable=["deepseek_api_key"]
            )
        assert e.value.status_code == 409
        switch(secrets.token_hex(32))
        rev = _build_state(saved).revision
        replaced = await put(
            deepseek_api_key="replacement", expected_revision=rev, confirm_unreadable=["deepseek_api_key"]
        )
        assert replaced.deepseek_enabled
        cleared = await put(
            kling_access_key="ak",
            kling_secret_key="sk",
            expected_revision=replaced.revision,
            confirm_unreadable=["kling_api_key"],
        )
        assert cleared.kling_enabled and not cleared.fields["kling_api_key"].unreadable
        last = await put(minimax_api_key="", expected_revision=cleared.revision, confirm_unreadable=["minimax_api_key"])
        assert not last.fields["minimax_api_key"].unreadable
        results = await asyncio.gather(
            put(expected_revision=last.revision, deepseek_api_key="first"),
            put(expected_revision=last.revision, deepseek_api_key="second"),
            return_exceptions=True,
        )
        assert sum(isinstance(r, HTTPException) and r.status_code == 409 for r in results) == 1
        assert sum(hasattr(r, "revision") for r in results) == 1
    finally:
        crypto._fernet.cache_clear()


async def test_team_failure_rolls_back_and_allows_retry(installation):
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError

    settings, factory = installation
    settings.bootstrap_admin_password = "unique-pw"

    def fail(*_args):
        raise IntegrityError("test", {}, ValueError("sensitive-test-value"))

    event.listen(Team, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="constraints") as exc:
            await database.ensure_default_admin_user(factory)
        assert "sensitive-test-value" not in str(exc.value)
        assert await counts(factory) == (0, 0)
    finally:
        event.remove(Team, "before_insert", fail)
    assert await database.ensure_default_admin_user(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        team = await db.scalar(select(Team))
        assert team.owner_id == user.id and team.is_default and user.must_change_password


async def test_worker_refuses_damaged_current_schema_before_recovery(installation, monkeypatch):
    from unittest.mock import AsyncMock

    from app.core.installation import InstallationError
    from app.workers import arq_worker

    settings, factory = installation
    settings.bootstrap_admin_password = "unique-pw"
    async with factory.begin() as db:
        await db.execute(text("ALTER TABLE teams RENAME COLUMN name TO missing_column"))
    recover = AsyncMock()
    monkeypatch.setattr(arq_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(arq_worker, "get_session_factory", lambda: factory)
    monkeypatch.setattr(arq_worker, "_recover_jobs", recover)
    with pytest.raises(InstallationError, match="worker database"):
        await arq_worker.on_worker_startup({})
    recover.assert_not_awaited()
    assert await counts(factory) == (0, 0)


async def test_partial_corruption_masks_and_unrelated_legacy_writes(installation):
    from app.api.v1.settings import ProviderSettingsUpdate, update_my_provider_settings
    from app.core.user_credentials import apply_user_credentials_patch

    _, factory = installation
    async with factory.begin() as db:
        user = User(username="badtoken", nickname="test", password_hash="unused")
        apply_user_credentials_patch(user, {"deepseek_api_key": "some-long-value"})
        user.provider_credentials.update({"volcengine_ark_api_key": "碎片", "volcengine_speech_app_id": 42})
        db.add(user)
    before = dict(user.provider_credentials)
    async with factory() as db:
        state = await update_my_provider_settings(
            ProviderSettingsUpdate(
                deepseek_api_key="some••••alue",
                volcengine_ark_api_key="••",
                volcengine_speech_app_id=None,
                minimax_api_key="new-key",
            ),
            user,
            db,
        )
        assert state.deepseek_enabled and state.minimax_enabled and not state.ark_enabled
        assert state.fields["volcengine_ark_api_key"].unreadable
        assert state.fields["volcengine_speech_app_id"].unreadable
        saved = await db.get(User, user.id)
        assert before.items() <= saved.provider_credentials.items()


def test_new_password_rules_preserve_existing_login_values():
    from pydantic import ValidationError

    from app.core.installation import bootstrap_password
    from app.schemas.auth import LoginRequest, RegisterRequest

    pending = Settings(
        _env_file=None,
        app_env="production",
        jwt_secret_key=secrets.token_hex(32),
        bootstrap_admin_password="六位密码🌿字",
    )
    assert bootstrap_password(pending) == pending.bootstrap_admin_password
    pending.bootstrap_admin_password = "sensitive\x00value"
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_PASSWORD"):
        bootstrap_password(pending)
    for pw in ("     ", "      ", "🌿" * 5, "🌿" * 129):
        with pytest.raises(ValidationError):
            RegisterRequest(username="someone", nickname="New", password=pw)
    assert LoginRequest(username="existing", password="admin").password == "admin"


@pytest.mark.parametrize("malformed", ["broken-record", ["broken-record"], []])
async def test_unreadable_credential_record_cannot_be_replaced(installation, malformed):
    from fastapi import HTTPException

    from app.api.v1.settings import ProviderSettingsUpdate, get_my_provider_settings, update_my_provider_settings
    from app.core.user_credentials import read_user_credentials

    _, factory = installation
    async with factory.begin() as db:
        user = User(username="invalidrecord", nickname="test", password_hash="unused", provider_credentials=malformed)
        db.add(user)
    assert read_user_credentials(user) == {}
    with pytest.raises(HTTPException) as error:
        await get_my_provider_settings(user)
    assert error.value.status_code == 409
    assert "broken-record" not in str(error.value.detail)
    async with factory() as db:
        with pytest.raises(HTTPException) as error:
            await update_my_provider_settings(ProviderSettingsUpdate(minimax_api_key="new-only"), user, db)
        assert error.value.status_code == 409
    async with factory() as db:
        saved = await db.get(User, user.id)
        assert saved.provider_credentials == malformed


@pytest.mark.parametrize("api_mode", [True, False])
async def test_masked_legacy_kling_mode_switch_does_not_clear_saved_auth(installation, api_mode):
    from app.api.v1.settings import ProviderSettingsUpdate, update_my_provider_settings
    from app.core.user_credentials import apply_user_credentials_patch

    _, factory = installation
    single = {"kling_api_key": "old-key"}
    pair = {"kling_access_key": "old-ak", "kling_secret_key": "old-sk"}
    previous, switching = (pair, single) if api_mode else (single, pair)
    async with factory.begin() as db:
        user = User(username="legacycredentials", nickname="test", password_hash="unused")
        apply_user_credentials_patch(user, previous)
        db.add(user)
    before = dict(user.provider_credentials)
    payload = ProviderSettingsUpdate(
        **{k: "••••" for k in switching}, **{k: "" for k in previous}, minimax_api_key="unrelated"
    )
    async with factory() as db:
        state = await update_my_provider_settings(payload, user, db)
        assert state.minimax_enabled and state.kling_enabled
        saved = await db.get(User, user.id)
        assert before.items() <= saved.provider_credentials.items()


async def test_worker_never_recovers_jobs_with_lagging_local_migrations(installation, monkeypatch):
    from unittest.mock import AsyncMock

    from app.core.installation import InstallationError
    from app.workers import arq_worker

    settings, factory = installation
    settings.app_env = "development"
    async with factory.begin() as db:
        await db.execute(text("UPDATE alembic_version SET version_num='0015_detach_receipts'"))
    recover = AsyncMock()
    snapshot = AsyncMock()
    monkeypatch.setattr(arq_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(arq_worker, "get_session_factory", lambda: factory)
    monkeypatch.setattr(arq_worker, "_recover_jobs", recover)
    monkeypatch.setattr(arq_worker, "acquire_leader_lock", AsyncMock(return_value=True))
    monkeypatch.setattr("app.evals.spec_registry.ensure_current_agent_spec_version", snapshot)
    with pytest.raises(InstallationError, match="alembic"):
        await arq_worker.on_worker_startup({})
    recover.assert_not_awaited()
    snapshot.assert_not_awaited()


async def test_migrated_dev_restart_never_runs_ddl_during_worker_checks(installation, monkeypatch):
    """Schema reads on users/teams must not compete with legacy ALTER TABLE on restart."""
    from sqlalchemy import event

    _, factory = installation
    engine = factory.kw["bind"]
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    attempted = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_ddl(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("CREATE ", "ALTER ", "DROP ", "UPDATE ")):
            attempted.append(statement.split()[0])
            raise AssertionError("Migrated database received runtime DDL")

    try:
        async with factory() as worker:
            await worker.execute(select(User).limit(0))
            await asyncio.wait_for(database.init_db_tables(), timeout=10)
            await worker.execute(select(Team).limit(0))
        assert not attempted
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record_ddl)
