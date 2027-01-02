"""Operator commands must not infer a fresh installation from missing or partial evidence."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.core.installation import InstallationError, migration_heads
from app.core.runtime_identity import PREFIX, RuntimeHeartbeat, identity
from app.storage import preflight
from app.storage.local import LocalStorageProvider
from scripts import lumen_check, lumen_init, lumen_local, lumen_monitor, lumen_trial
from scripts import lumen_dependencies as checks
from scripts.lumen_media_check import probe_storage
from scripts.lumen_monitor import queue_snapshot


@pytest.fixture
def clean(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.lower() in Settings.model_fields or name.upper().startswith("COMPOSE_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(lumen_init, "available", lambda port: True)
    monkeypatch.setattr(lumen_init, "compose_status", lambda root, **opts: "fresh")
    (tmp_path / "backend").mkdir()
    return tmp_path


@pytest.fixture
def settings(clean):
    return Settings(
        _env_file=None,
        app_env="production",
        jwt_secret_key=secrets.token_hex(32),
        storage_local_root=str(clean / "storage"),
        database_url=f"sqlite+aiosqlite:///{clean}/db.sqlite",
        git_commit_sha="a" * 40,
        lumen_instance_id="fixture",
    )


def test_template_covers_active_settings_only():
    template = (lumen_local.ROOT / ".env.example").read_text()
    names = re.findall(r"^([A-Z_0-9]+)=", template, re.M)
    assert sorted(names) == sorted(k.upper() for k in Settings.model_fields)
    assert "BOOTSTRAP_ADMIN_PASSWORD=\n" in template


def test_private_init_and_roundtrip(clean):
    pw = "T'\\op # 雨水 🌿"
    lumen_init.initialize(clean, pw)
    env = clean / ".env"
    assert env.stat().st_mode & 0o077 == 0
    original = env.read_bytes()
    current = Settings(_env_file=env)
    assert current.bootstrap_admin_password == pw and len(current.jwt_secret_key) >= 48
    assert current.lumen_instance_id
    with pytest.raises(InstallationError):
        lumen_init.initialize(clean, "different")
    assert env.read_bytes() == original
    other = clean / "next"
    other.mkdir()
    lumen_init.initialize(other, "")
    blank = Settings(_env_file=other / ".env")
    assert not blank.bootstrap_admin_password and blank.jwt_secret_key != current.jwt_secret_key
    assert blank.lumen_instance_id != current.lumen_instance_id


@pytest.mark.parametrize(
    "case",
    ["media", "sqlite", "sqlite3", "link", "volumes", "env", "permissions", "port", "password", "race"],
)
def test_init_refuses_ambiguous_or_existing_target(case, clean, monkeypatch):
    target = clean / ".env"
    if case == "media":
        folder = clean / "backend" / "data"
        folder.mkdir()
        (folder / "asset").touch()
    elif case in {"sqlite", "sqlite3"}:
        folder = clean if case == "sqlite" else clean / "backend"
        (folder / f"lumen.{case}").touch()
    elif case == "link":
        target.symlink_to(clean / "gone")
    elif case == "volumes":
        monkeypatch.setattr(lumen_init, "compose_status", lambda root, **opts: "existing")
    elif case == "env":
        monkeypatch.setenv("DATABASE_URL", "never-print-this")
    elif case == "permissions":
        monkeypatch.setattr(lumen_init, "writable", lambda path: False)
    elif case == "port":
        monkeypatch.setattr(lumen_init, "available", lambda port: False)
    elif case == "race":
        link = os.link

        def compete(tmp, dst):
            target.write_text("protected")
            link(tmp, dst)

        monkeypatch.setattr(os, "link", compete)
    with pytest.raises((InstallationError, FileExistsError)) as exc:
        lumen_init.initialize(clean, " testpw" if case == "password" else "testpw")
    assert "never-print-this" not in str(exc.value)
    assert not list(clean.glob(".lumen-init-*"))
    if case == "race":
        assert target.read_text() == "protected"
    else:
        assert not target.exists()


def test_ports_and_compose_ownership(clean, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        assert not lumen_local.available(sock.getsockname()[1])
    config = {
        "name": "lumen",
        "services": {"api": {"container_name": "lumen-pg"}},
        "volumes": {"db": {"name": "pg_data"}},
    }
    replies = {"compose": json.dumps(config), "volume": "pg_data", "ps": "", "inspect": '[{"Config":{}}]'}
    monkeypatch.setattr(lumen_local, "_docker", lambda root, cmd, *rest: replies[cmd])
    assert lumen_local.compose_status(clean) == "existing"
    replies["ps"] = "lumen-pg"
    assert lumen_local.compose_status(clean) == "foreign_containers"
    replies["ps"] = ""
    config["volumes"]["redis"] = {"name": "redis_data"}
    replies["compose"] = json.dumps(config)
    assert lumen_local.compose_status(clean) == "partial_volumes"
    (clean / ".env").touch()
    assert ("compose.partial_volumes", False) in {(name, ok) for name, ok, _ in lumen_local.local_checks(clean)}
    replies["volume"] += "\nredis_data"
    assert lumen_local.compose_status(clean) == "existing"
    replies["compose"] = "bad"
    assert lumen_local.compose_status(clean) == "docker_unknown"


async def test_readonly_database_current_missing_outdated_and_unknown(clean, settings):
    path = clean / "db.sqlite"
    with pytest.raises(FileNotFoundError):
        await checks.database_checks(settings)
    assert not path.exists()
    with sqlite3.connect(path) as conn:
        result = await checks.database_checks(settings)
        assert result[0].blocking and "none" in result[0].action
        assert not conn.execute("SELECT * FROM sqlite_master").fetchall()
        conn.execute("CREATE TABLE alembic_version (version_num text)")
        for value in ("0015_detach_receipts", "sensitive-test-value"):
            conn.execute("DELETE FROM alembic_version")
            conn.execute("INSERT INTO alembic_version VALUES (?)", (value,))
            conn.commit()
            result = await checks.database_checks(settings)
            assert result[0].code == "revision_mismatch" and "sensitive-test-value" not in str(result)
            assert ("unknown" if value.startswith("sensitive") else value) in result[0].action
        conn.execute("UPDATE alembic_version SET version_num=?", (next(iter(migration_heads())),))
        conn.commit()
        result = await checks.bounded("database", 2, checks.database_checks(settings))
        assert result[0].blocking and result[0].code == "unavailable"
    engine = checks.readonly_engine(settings)
    try:
        async with engine.connect() as db:
            from sqlalchemy.exc import OperationalError

            with pytest.raises(OperationalError):
                await db.execute(text("DROP TABLE alembic_version"))
    finally:
        await engine.dispose()


async def test_no_write_or_external_access_when_dependencies_fail(clean, monkeypatch):
    env = clean / ".env"
    data = "sensitive-test-value"
    env.write_text(f"JWT_SECRET_KEY={data}\nDATABASE_URL=sqlite+aiosqlite:///{clean}/missing.db\n")
    monkeypatch.setenv("JWT_SECRET_KEY", data * 3)
    monkeypatch.setenv("REDIS_URL", f"redis://:{data}@127.0.0.1:1/13")
    monkeypatch.setenv("STORAGE_LOCAL_ROOT", str(clean / "not-created"))
    monkeypatch.setattr(lumen_check, "media_check", lambda: "encoded")
    monkeypatch.setattr(lumen_check, "build_storage_provider", lambda s: pytest.fail("provider instantiated"))
    source, details = await lumen_check.run(lumen_check.arguments(["--timeout", "1", "--probe-storage"]), env)
    assert source["overridden"] == ["JWT_SECRET_KEY"]
    assert {"database", "redis"} <= {c.scope for c in details if c.blocking}
    assert not (clean / "not-created").exists() and not (clean / "missing.db").exists()
    assert data not in str((source, details))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", data)
    _, details = await lumen_check.run(lumen_check.arguments([]), env)
    assert details[0].scope == "config" and data not in str(details)


@pytest.mark.parametrize("driver", ["tos", "oss", "s3"])
def test_only_selected_driver_and_sdk(driver, settings, monkeypatch):
    settings.storage_provider = driver
    module, extra, fields = preflight.DRIVERS[driver]

    def missing(name):
        assert name == module
        raise ImportError("sensitive-test-value")

    monkeypatch.setattr(preflight.importlib, "import_module", missing)
    issues = preflight.storage_issues(settings)
    assert f"{driver.upper()}_BUCKET" in issues
    assert f"uv sync --locked --extra dev --extra {extra}" in issues
    assert "sensitive-test-value" not in str(issues)
    with pytest.raises(InstallationError):
        preflight.require_cloud_storage(settings)
    monkeypatch.setattr(preflight.importlib, "import_module", lambda name: object())
    for field in fields:
        setattr(settings, f"{driver}_{field}", "example.test" if field == "endpoint" else "fixture")
    assert preflight.storage_issues(settings) == []
    setattr(settings, f"{driver}_cdn_domain", "//example.test/static/")
    assert preflight.storage_issues(settings) == []
    setattr(settings, f"{driver}_cdn_domain", "https://example.test/path?signature=secret")
    assert preflight.storage_issues(settings) == [f"{driver.upper()}_CDN_DOMAIN"]
    settings.storage_provider = "local"
    assert not preflight.storage_issues(settings)


async def test_media_probe_reads_compares_and_cleans_only_new_object(settings, monkeypatch):
    root = Path(settings.storage_local_root)
    monkeypatch.setattr(lumen_check, "media_check", lambda: "encoded")
    assert not lumen_check.media_checks(settings)[0].blocking and not root.exists()
    provider = LocalStorageProvider(settings)
    (root / "keep").write_bytes(b"keep")
    assert await probe_storage(provider, settings, 1) == ("verified", None)
    assert not list((root / "lumen-check").iterdir())
    monkeypatch.setattr(provider, "get_bytes", AsyncMock(return_value=b"unexpected"))
    assert await probe_storage(provider, settings, 1) == ("read_mismatch", None)
    assert not list((root / "lumen-check").iterdir())
    monkeypatch.setattr(provider, "delete", AsyncMock(side_effect=PermissionError))
    result, key = await probe_storage(provider, settings, 1)
    assert result == "read_mismatch" and key.startswith("lumen-check/")
    assert (root / key).is_file() and (root / "keep").read_bytes() == b"keep"
    root.chmod(0o555)
    try:
        assert lumen_check.media_checks(settings)[0].blocking
    finally:
        root.chmod(0o755)


async def test_frontend_build_requires_evidence(clean, settings):
    manifest = clean / "lumen-release.json"
    for commit, code in ((None, "unversioned"), ("b" * 40, "build_mismatch"), ("a" * 40, "matching_build")):
        manifest.write_text(json.dumps({"commit": commit}))
        report = await checks.frontend_check(settings, str(manifest), 1)
        assert report[0].code == code and report[0].blocking == (commit != settings.git_commit_sha)


class RedisFixture:
    def __init__(self):
        self.rows = {}
        self.jobs = []
        self.pending = []

    async def scan_iter(self, **kwargs):
        for k in self.rows:
            yield k

    def pipeline(self, transaction):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, k):
        self.pending.append(self.rows[k][0])
        return self

    def ttl(self, k):
        self.pending.append(self.rows[k][1])
        return self

    async def execute(self):
        data, self.pending = self.pending, []
        return data

    async def set(self, k, value, ex):
        self.rows[k] = (value, ex)

    async def delete(self, k):
        self.rows.pop(k, None)

    async def zcount(self, *args):
        return 0

    async def zcard(self, *args):
        return len(self.jobs)

    async def zrangebyscore(self, *args, **kwargs):
        return self.jobs[: kwargs["num"]]

    def exists(self, key):
        self.pending.append(1)
        return self


async def test_stamps_require_live_matching_workers_and_addressed_api(settings, monkeypatch):
    redis = RedisFixture()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    api = RuntimeHeartbeat("api", settings)
    worker = RuntimeHeartbeat("worker", settings)
    api.start()
    worker.start()
    try:
        await asyncio.sleep(0)
        assert len(redis.rows) == 2 and settings.jwt_secret_key not in str(redis.rows)
        assert settings.storage_local_root not in str(redis.rows)
        assert all(not r.blocking for r in await checks.inspect_runtime(redis, settings, True, api.id))
        assert (await checks.inspect_runtime(redis, settings, True, "wrong"))[0].blocking
        stale = f"{PREFIX}worker:{'a' * 32}"
        redis.rows[stale] = (json.dumps({**identity(settings), "commit": "b" * 40}), 30)
        assert (await checks.inspect_runtime(redis, settings, True, api.id))[1].code == "mixed_runtime"
        redis.rows[stale] = (worker.value, -1)
        assert (await checks.inspect_runtime(redis, settings, True, api.id))[0].blocking
        redis.rows[stale] = (worker.value, -2)
        assert not any(c.blocking for c in await checks.inspect_runtime(redis, settings, True, api.id))
        redis.jobs = [(str(n), 1000) for n in range(257)]
        report = await queue_snapshot(redis)
        assert report["queue_wait_s"] == 0 and report["queued_total"] == 257 and report["running_sampled"] == 256
    finally:
        await worker.close()
        await api.close()
    assert not redis.rows.get(api.key) and not redis.rows.get(worker.key)
    assert all(c.status == "unknown" and c.blocking for c in await checks.inspect_runtime(redis, settings, True, None))


async def test_delayed_storage_write_requires_cleanup_review(settings, monkeypatch):
    provider = LocalStorageProvider(settings)

    async def delayed(*args, **kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(provider, "put_bytes", delayed)
    result, key = await probe_storage(provider, settings, 0.01)
    assert result == "write_timeout" and key.startswith("lumen-check/")


def test_cli_handles_bad_config_without_echoing_values(clean, monkeypatch, capsys):
    sensitive = "never-print-this"
    monkeypatch.setenv("JWT_SECRET_KEY", sensitive)
    monkeypatch.setenv("APP_ENV", "production")
    assert lumen_check.main(["--json"]) == 1
    text = capsys.readouterr().out
    assert sensitive not in text and json.loads(text)["checks"][0]["scope"] == "config"
    monkeypatch.setenv("CORS_ORIGINS", sensitive)
    assert lumen_check.main(["--json"]) == 1
    text = capsys.readouterr().out
    assert sensitive not in text and "CORS_ORIGINS" in text


@pytest.mark.parametrize(
    "secret",
    ["", "JWT_SECRET_KEY=", "JWT_SECRET_KEY", "JWT_SECRET_KEY=change-this-secret-in-production-at-least-32-chars"],
)
async def test_incomplete_existing_env_blocks_diagnostics_and_probes(clean, monkeypatch, secret):
    env = clean / ".env"
    env.write_text("APP_ENV=development\n" + secret + "\n")

    async def good(*_args):
        return []

    monkeypatch.setattr(lumen_check, "database_checks", good)
    monkeypatch.setattr(lumen_check, "service_checks", good)
    monkeypatch.setattr(lumen_check, "media_checks", lambda settings, **kwargs: [])
    monkeypatch.setattr(lumen_check, "build_storage_provider", lambda s: pytest.fail("unexpected write"))
    _, result = await lumen_check.run(lumen_check.arguments(["--probe-storage"]), env)
    assert any(c.blocking and c.scope == "config" for c in result)
    assert any(c.status == "skipped" and c.scope == "storage_write" for c in result)


@pytest.mark.parametrize("wait", [0, 30])
async def test_release_rechecks_shared_heartbeat_before_any_storage_probe(clean, settings, monkeypatch, wait):
    # ARQ clears its shared health key when a peer shuts down. A runtime
    # stamp from the remaining Worker does not by itself prove readiness.
    missing = checks.Check("arq", "unknown", "no_recent_heartbeat", blocking=True, retryable=True)
    live = checks.success("arq", "heartbeat")
    services = AsyncMock(side_effect=[[missing], [live]])
    probe = AsyncMock(return_value=("verified", None))
    manifest = clean / "release.json"
    manifest.write_text(json.dumps({"commit": settings.git_commit_sha}))
    for field in (
        "app_env",
        "jwt_secret_key",
        "database_url",
        "git_commit_sha",
        "lumen_instance_id",
        "storage_local_root",
    ):
        monkeypatch.setenv(field.upper(), getattr(settings, field))
    monkeypatch.setattr(lumen_check, "media_check", lambda: "encoded")
    monkeypatch.setattr(lumen_check, "database_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(lumen_check, "service_checks", services)
    monkeypatch.setattr(lumen_check, "probe_storage", probe)
    args = lumen_check.arguments(
        ["--release", "--wait", str(wait), "--probe-storage", "--frontend-manifest", str(manifest)]
    )
    _, report = await lumen_check.run(args, clean / ".env")
    assert services.await_count == (2 if wait else 1)
    assert [item for item in report if item.scope == "arq"] == [live if wait else missing]
    assert any(item.blocking for item in report) == (wait == 0)
    assert probe.await_count == (1 if wait else 0)


async def test_worker_reports_actual_queue_and_connection(settings, monkeypatch):
    from arq.constants import default_queue_name

    from app.core.runtime_identity import start_runtime
    from app.workers import arq_worker

    settings.app_env = "test"
    app_pool = RedisFixture()
    worker_pool = RedisFixture()
    worker_pool.default_queue_name = "different-queue"
    monkeypatch.setattr("app.core.redis.get_redis", lambda: app_pool)
    monkeypatch.setattr(arq_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(arq_worker, "acquire_leader_lock", AsyncMock(return_value=False))
    ctx = {"redis": worker_pool}
    await arq_worker.on_worker_startup(ctx)
    heartbeat = ctx["runtime_heartbeat"]
    try:
        await asyncio.sleep(0)
        assert heartbeat.key in worker_pool.rows and not app_pool.rows
        result = (await checks.inspect_runtime(worker_pool, settings, True, None))[1]
        assert result.blocking and result.code == "mixed_runtime" and "queue" in result.action
    finally:
        await heartbeat.close()
    assert not worker_pool.rows
    worker_pool.default_queue_name = default_queue_name
    settings.git_commit_sha = ""
    settings.lumen_instance_id = ""
    settings.app_env = "production"
    # An unmarked new Worker sharing Redis must not be hidden behind a second, correctly configured one.
    missing = start_runtime("worker", settings, worker_pool=worker_pool)
    assert missing
    try:
        await asyncio.sleep(0)
        assert missing.key in worker_pool.rows
    finally:
        await missing.close()


def test_runtime_database_uses_effective_target_without_credentials(settings):
    settings.database_url = "postgresql+asyncpg://user:private@localhost:5432/main"
    base = identity(settings)
    settings.database_url += "?host=other&database=test2"
    assert identity(settings)["database"] != base["database"]
    settings.database_url = "postgresql+asyncpg://user:another@other:5432/test2"
    assert "another" not in str(identity(settings))
    settings.app_env = "staging"
    assert identity(settings)["environment"] != base["environment"]


async def test_empty_live_stamp_is_not_ignored(settings):
    redis = RedisFixture()
    redis.rows[PREFIX + "worker:" + "c" * 32] = ("", 30)
    result = await checks.inspect_runtime(redis, settings, True, None)
    assert any(c.code == "invalid_stamp" and c.blocking for c in result)


def test_broken_encoder_blocks_release_only(settings, monkeypatch):
    monkeypatch.setattr(lumen_check, "media_check", lambda: "ffmpeg_failed")
    assert not any(c.blocking for c in lumen_check.media_checks(settings))
    assert any(c.scope == "media" and c.blocking for c in lumen_check.media_checks(settings, strict=True))


async def test_unversioned_trial_still_requires_every_live_identity(settings):
    redis = RedisFixture()
    settings.git_commit_sha = ""
    api = RuntimeHeartbeat("api", settings)
    worker = RuntimeHeartbeat("worker", settings)
    redis.rows = {api.key: (api.value, 30), worker.key: (worker.value, 30)}

    async def blocked(api_id, *, archive=True):
        report = await checks.inspect_runtime(redis, settings, True, api_id, trial_archive=archive)
        return {row.scope for row in report if row.blocking}

    assert not await blocked(api.id)
    assert await blocked(api.id, archive=False) == {"api", "worker"}
    assert await blocked("other") == {"api"}
    redis.rows[worker.key] = (json.dumps({**identity(settings), "commit": "b" * 40}), 30)
    assert await blocked(api.id) == {"worker"}
    del redis.rows[worker.key]
    assert await blocked(api.id) == {"worker"}


async def test_trial_archive_only_relaxes_missing_revision(clean, settings, monkeypatch):
    manifest = clean / "lumen-release.json"
    manifest.write_text('{"commit": null}')
    settings.git_commit_sha = ""
    for key in ("app_env", "jwt_secret_key", "lumen_instance_id", "database_url", "storage_local_root"):
        monkeypatch.setenv(key.upper(), getattr(settings, key))
    monkeypatch.setattr(lumen_check, "media_check", lambda: "ffmpeg_failed")
    monkeypatch.setattr(lumen_check, "database_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        lumen_monitor,
        "readiness",
        AsyncMock(
            return_value={
                "ready": True,
                "runtime": "instance",
                "redis": "ok",
                "worker": "ok",
                "database": "ok",
            }
        ),
    )
    redis = AsyncMock(return_value=[])
    monkeypatch.setattr(lumen_check, "redis_checks", redis)
    argv = ["--ready-url", "http://web/api/v1/ready", "--frontend-manifest", str(manifest)]
    args = lumen_check.arguments(argv, trial_archive=True)
    _, report = await lumen_check.run(args, clean / ".env")
    redis.assert_awaited_once_with(settings, True, "instance", trial_archive=True)
    assert [c.scope for c in report if c.blocking] == ["media"]
    assert any(c.code == "source_archive" for c in report)
    for raw in ("{}", '{"commit":"abcdef1"}', '{"commit":null,"unexpected":true}'):
        manifest.write_text(raw)
        assert (await checks.frontend_check(settings, str(manifest), 1, trial_archive=True))[0].blocking
    with pytest.raises(SystemExit):
        lumen_check.arguments(["--release", *argv], trial_archive=True)


@pytest.mark.parametrize("revision", ["", "a" * 40])
def test_trial_checker_requires_manifest_and_runtime_in_both_modes(clean, monkeypatch, revision):
    monkeypatch.setenv("GIT_COMMIT_SHA", revision)
    monkeypatch.setattr(lumen_check, "main", lumen_check.arguments)
    args = lumen_trial.check()
    assert args.strict and args.release == bool(revision) and args.trial_archive != args.release
    assert args.ready_url == "http://web/api/v1/ready"
    assert args.frontend_manifest == "http://web/lumen-release.json"


async def test_monitor_and_release_default_to_the_configured_api_port(settings, monkeypatch):
    settings.lumen_api_port = 15203
    monkeypatch.setattr(lumen_monitor, "get_settings", lambda: settings)
    response = lumen_monitor.httpx.Response(200, json={"status": "ok", "worker": "ok", "database": "ok", "redis": "ok"})
    get = AsyncMock(return_value=response)
    monkeypatch.setattr(lumen_monitor.httpx.AsyncClient, "get", get)
    monkeypatch.setattr(lumen_check, "redis_checks", AsyncMock(return_value=[]))
    await lumen_monitor.readiness(None)
    await lumen_check.service_checks(settings, lumen_check.arguments(["--release"]))
    await lumen_monitor.readiness("http://web/api/v1/ready")
    assert [call.args[0] for call in get.await_args_list] == [
        "http://127.0.0.1:15203/api/v1/ready",
        "http://127.0.0.1:15203/api/v1/ready",
        "http://web/api/v1/ready",
    ]
