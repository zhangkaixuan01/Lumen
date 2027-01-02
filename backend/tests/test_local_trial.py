"""Regression coverage for separate development projects and the container-only trial."""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from sqlalchemy import create_engine, text

from app.core.config import LocalPorts, Settings
from app.core.installation import InstallationError, migration_heads
from app.main import _omit_stream_query
from app.orchestration import generation_rules, media_processing, upstream_media
from app.storage.local import LocalStorageProvider
from scripts import lumen_check, lumen_dev, lumen_init, lumen_local, lumen_trial

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def clean_trial(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.lower() in Settings.model_fields or key.startswith(("COMPOSE_", "LUMEN_CONTAINER_")):
            monkeypatch.delenv(key)
    return tmp_path


def test_custom_init_uses_shared_ports_and_stable_project(clean_trial, monkeypatch):
    opts = [
        "--project",
        "second",
        "--postgres-port",
        "15432",
        "--redis-port",
        "16379",
        "--web-port",
        "15173",
        "--api-port",
        "18000",
    ]
    project, ports = lumen_local.local_options(lumen_check.arguments(["--local", *opts]), clean_trial)
    seen = []
    monkeypatch.setattr(lumen_init, "available", lambda port: not seen.append(port))
    monkeypatch.setattr(
        lumen_init, "compose_status", lambda root, project, web_port: "fresh" if project == "second" else "existing"
    )
    lumen_init.initialize(clean_trial, "", project=project, ports=ports)
    assert seen == [15432, 16379, 18000, 15173]
    path = clean_trial / ".env"
    settings = Settings(_env_file=path)
    assert settings.listeners() == tuple(seen)
    assert "@127.0.0.1:15432/" in settings.database_url and ":16379/" in settings.redis_url
    assert settings.storage_public_base_url == "http://127.0.0.1:15173/static/storage"
    assert settings.cors_origins == ["http://127.0.0.1:15173", "http://localhost:15173"]
    assert "COMPOSE_PROJECT_NAME=second\nLUMEN_CONTAINER_PREFIX=second" in path.read_text()
    with pytest.raises(InstallationError, match="Existing"):
        lumen_local.local_options(lumen_check.arguments(["--local", *opts]), clean_trial)


def test_explicit_services_and_old_projects_keep_their_addresses(clean_trial):
    legacy = Settings(_env_file=None)
    assert legacy.storage_public_base_url == "http://localhost:8000/static/storage"
    assert (
        Settings(_env_file=None, lumen_api_port=18000).storage_public_base_url == "http://localhost:5173/static/storage"
    )
    opts = dict(
        database_url="sqlite+aiosqlite:///db",
        redis_url="redis://cache/6",
        storage_public_base_url="https://media.example.test",
        cors_origins=["https://ui.example.test"],
    )
    settings = Settings(_env_file=None, lumen_web_port=15404, lumen_postgres_port=15000, lumen_redis_port=15100, **opts)
    assert settings.model_dump(include=set(opts)) == opts


@pytest.mark.parametrize(
    "option",
    [
        ["--api-port", "0"],
        ["--redis-port", "65536"],
        ["--web-port", "8000"],
        ["--project", "../existing"],
        ["--project", "x\nKEY=1"],
    ],
)
def test_bad_project_or_ports_do_not_write_config(clean_trial, option):
    with pytest.raises(InstallationError):
        lumen_local.local_options(lumen_check.arguments(["--local", *option]), clean_trial)
    assert not (clean_trial / ".env").exists()


def test_selected_ports_and_existing_volumes_fail_closed(clean_trial, monkeypatch):
    ports = LocalPorts(_env_file=None, lumen_api_port=18898)
    monkeypatch.setattr(lumen_init, "available", lambda port: port != 18898)
    monkeypatch.setattr(lumen_init, "compose_status", lambda root, **opts: "fresh")
    with pytest.raises(InstallationError, match="18898"):
        lumen_init.initialize(clean_trial, "", ports=ports)
    assert not (clean_trial / ".env").exists()
    config = {
        "name": "second",
        "services": {"pg": {"container_name": "second-postgres"}},
        "volumes": {"pg": {"name": "second_lumen_pg_data"}},
    }
    replies = {"compose": json.dumps(config), "volume": "old_lumen_pg_data", "ps": ""}
    monkeypatch.setattr(lumen_local, "_docker", lambda root, cmd, *args, **env: replies[cmd])
    assert lumen_local.compose_status(clean_trial) == "other_volumes"
    assert lumen_local.compose_status(clean_trial, project="second") == "fresh"
    replies.update(volume="second_lumen_pg_data", ps="second-postgres")
    info = {
        "Config": {
            "Labels": {
                "com.docker.compose.project": "second",
                "com.docker.compose.project.working_dir": str(clean_trial / "gone"),
            }
        },
        "Mounts": [{"Name": "second_lumen_pg_data"}],
    }
    replies["inspect"] = json.dumps([info])
    assert lumen_local.compose_status(clean_trial) == "relocated"
    (clean_trial / "gone").mkdir()
    assert lumen_local.compose_status(clean_trial) == "foreign_containers"


@pytest.mark.parametrize(("driver", "extra"), [("local", None), ("tos", "volcengine"), ("oss", "oss"), ("s3", "s3")])
def test_dependency_resync_preserves_dev_and_selected_sdk(driver, extra):
    cmd = ["uv", "sync", "--locked", "--extra", "dev"] + (["--extra", extra] if extra else [])
    assert lumen_dev.sync_args(driver) == cmd
    assert lumen_dev.sync_args(driver, reinstall=True) == [*cmd, "--reinstall"]


def test_compose_rejects_another_service_with_same_project_or_saved_origin(clean_trial, monkeypatch):
    config = {
        "name": "second",
        "services": {"postgres": {"container_name": "second-postgres"}},
        "volumes": {"pg": {"name": "second_lumen_pg_data"}},
    }
    replies = {"compose": json.dumps(config), "volume": "", "ps": "different-postgres-1\tsecond\t"}
    monkeypatch.setattr(lumen_local, "_docker", lambda root, cmd, *args, **env: replies[cmd])
    assert lumen_local.compose_status(clean_trial, project="second") == "foreign_containers"
    replies["ps"] = "old-postgres\told\t18333"
    assert lumen_local.compose_status(clean_trial, project="second", web_port=18333) == "reserved_web_port"
    assert lumen_local.compose_status(clean_trial, project="second", web_port=18334) == "fresh"
    replies.update(ps="", volume="lumen-trial-other_config\t18333")
    assert lumen_local.compose_status(clean_trial, project="second", web_port=18333) == "reserved_web_port"
    assert lumen_local.compose_status(clean_trial, project="second", web_port=18334) == "fresh"


@pytest.mark.parametrize("raw", ["08000", "12000.0", "1_200"])
def test_backend_rejects_ambiguous_port_formats_like_vite(clean_trial, monkeypatch, raw):
    monkeypatch.setenv("LUMEN_API_PORT", raw)
    with pytest.raises(InstallationError, match="ports"):
        lumen_local.local_options(lumen_check.arguments(["--local"]), clean_trial)


def test_trial_config_is_distinct_and_cannot_be_overwritten_or_misbound(clean_trial):
    first, second = clean_trial / "a", clean_trial / "b"
    first.mkdir()
    second.mkdir()
    rows = []
    for state, name, port in [(first, "a" * 32, 15511), (second, "b" * 32, 15512)]:
        with pytest.raises(InstallationError):
            lumen_trial.initialize(state, name, port, "admin")
        assert not list(state.iterdir())
        password = "test' #密碼🌿"
        lumen_trial.initialize(state, name, port, password)
        env = lumen_trial.environment(state, name, port)
        assert env["STORAGE_PUBLIC_BASE_URL"] == f"http://127.0.0.1:{port}/static/storage"
        assert env["BOOTSTRAP_ADMIN_PASSWORD"] == password
        assert env["LUMEN_INSTANCE_ID"] == name
        with pytest.raises(InstallationError):
            lumen_trial.initialize(state, name, port, secrets.token_hex(10))
        with pytest.raises(InstallationError):
            lumen_trial.environment(state, name, port + 1)
        with pytest.raises(InstallationError):
            lumen_trial.environment(state, "c" * 32, port)
        assert env == lumen_trial.environment(state, name, port)
        rows.append(env)
    assert all(rows[0][key] != rows[1][key] for key in ("JWT_SECRET_KEY", "DATABASE_URL", "STORAGE_PUBLIC_BASE_URL"))


def test_migration_gate_does_not_initialize_lost_or_existing_data():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        assert lumen_trial.needs_migration(conn, False)
        with pytest.raises(InstallationError):
            lumen_trial.needs_migration(conn, True)
        conn.execute(text("CREATE TABLE legacy(value integer)"))
        with pytest.raises(InstallationError):
            lumen_trial.needs_migration(conn, False)
        conn.execute(text("CREATE TABLE alembic_version(version_num varchar(64))"))
        conn.execute(text("INSERT INTO alembic_version VALUES ('old')"))
        with pytest.raises(InstallationError):
            lumen_trial.needs_migration(conn, True)
        conn.execute(text("UPDATE alembic_version SET version_num=:v"), {"v": next(iter(migration_heads()))})
        assert not lumen_trial.needs_migration(conn, True)
        assert not lumen_trial.needs_migration(conn, False)
    engine.dispose()


def test_stop_waits_for_deferred_and_active_user_jobs():
    client = Mock()
    client.zscan_iter.return_value = [(b"cron:cleanup:123", 0)]
    assert not lumen_trial.has_work(client)
    client.zscan_iter.return_value += [(b"direct:active", 0), (b"queued", 10**15)]
    assert lumen_trial.has_work(client)


def test_trial_topology_binds_only_web_and_keeps_data_separate():
    compose = yaml.safe_load((ROOT / "deploy/trial/compose.yml").read_text())
    services = compose["services"]
    assert [k for k, v in services.items() if v.get("ports")] == ["web"]
    assert services["web"]["ports"][0].startswith("127.0.0.1:")
    assert all("container_name" not in service for service in services.values())
    assert all(v.get("external") for v in compose["volumes"].values())
    assert services["api"]["image"] == services["worker"]["image"] == services["migrate"]["image"]
    assert services["api"]["volumes"] == services["worker"]["volumes"] == ["config:/state:ro", "media:/media/lumen"]
    assert "profiles" in services["migrate"]
    assert all("io.lumen.trial.id" in service["labels"] for service in services.values())


@pytest.mark.skipif(os.name != "posix", reason="The trial launcher requires a POSIX shell")
def test_concurrent_trial_names_cannot_claim_the_same_browser_port(clean_trial):
    # Hold the first init after its reservation check begins, without using the host Docker daemon.
    docker = clean_trial / "docker"
    docker.write_text(
        """#!/bin/sh
case "$1" in
    compose|info) exit 0 ;;
    volume)
        touch "$TMPDIR/checking"
        while [ ! -f "$TMPDIR/release" ]; do sleep 0.05; done
        echo existing-fixture
        ;;
    *) exit 2 ;;
esac
"""
    )
    docker.chmod(0o700)
    env = {"TMPDIR": str(clean_trial), "PATH": f"{clean_trial}:/usr/bin:/bin"}

    def command(name):
        return [str(ROOT / "lumen-trial"), "init", name, "18451", "--password-stdin"]

    with subprocess.Popen(command("first"), env=env, stderr=subprocess.PIPE, text=True) as first:
        try:
            deadline = time.monotonic() + 5
            while not (clean_trial / "checking").exists():
                assert first.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            second = subprocess.run(command("second"), env=env, capture_output=True, text=True, timeout=5)
            assert second.returncode != 0 and "Port 18451 is being reserved" in second.stderr
            assert first.poll() is None
        finally:
            (clean_trial / "release").touch()
            _, error = first.communicate(timeout=5)
    assert first.returncode != 0 and "belongs to a saved trial" in error
    assert not list(clean_trial.glob("*.lock"))


@pytest.mark.skipif(os.name != "posix", reason="The trial launcher requires a POSIX shell")
@pytest.mark.parametrize("nonempty", [False, True])
def test_failed_init_only_discards_tags_for_an_empty_trial(clean_trial, nonempty):
    docker = clean_trial / "docker"
    docker.write_text(
        """#!/bin/sh
echo "$@" >> "$TMPDIR/commands"
case "$1 $2" in
    "volume create") touch "$TMPDIR/created" ;;
    "volume inspect")
        [ -f "$TMPDIR/created" ] || exit 1
        echo "fixture $TRIAL_ID $TRIAL_PORT config" ;;
    "run --rm")
        case "$*" in
            *"init --password-stdin") exit 1 ;;
            *"--entrypoint python"*) exit "$NONEMPTY" ;;
        esac ;;
esac
"""
    )
    docker.chmod(0o700)
    env = {"TMPDIR": str(clean_trial), "PATH": f"{clean_trial}:/usr/bin:/bin", "NONEMPTY": str(int(nonempty))}
    result = subprocess.run(
        [str(ROOT / "lumen-trial"), "init", "fixture", "18451", "--password-stdin"],
        env=env,
        input="bad\n",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0 and "Initialization stopped" in result.stderr
    calls = (clean_trial / "commands").read_text().splitlines()
    removed = [cmd for cmd in calls if cmd.startswith(("volume rm ", "image rm "))]
    if nonempty:
        assert removed == []
    else:
        tags = [cmd.split(" -t ")[1].split()[0] for cmd in calls if cmd.startswith("build ")]
        assert len(tags) == 2 and all(t.startswith("lumen-trial-fixture-") for t in tags)
        assert removed == ["volume rm lumen-trial-fixture_config", "image rm " + " ".join(tags)]
    assert not list(clean_trial.glob("*.lock"))


def test_asr_request_logs_hide_queries_even_on_rejection():
    for suffix in ("403", "[accepted]"):
        record = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            "",
            1,
            '%s - "WebSocket %s" ' + suffix,
            ("peer", "/api/v1/asr/stream?audio_format=pcm&token=do-not-log"),
            None,
        )
        assert _omit_stream_query(record)
        assert record.getMessage() == 'peer - "WebSocket /api/v1/asr/stream" ' + suffix


@pytest.mark.parametrize("path", ["notifications/stream", "canvases/c1/events", "asr/stream/"])
def test_stream_filter_is_installed_without_changing_ordinary_access_logs(path):
    logger = logging.getLogger("uvicorn.access")
    target = f"/api/v1/{path}"
    original = "/api/v1/canvases?page=2"
    record = logger.makeRecord(
        logger.name, logging.INFO, "", 1, "%s %s", (target + "?last_event_id=1&token=do-not-log", original), None
    )
    assert logger.filter(record)
    assert record.getMessage() == f"{target} {original}"


async def test_seed_audio_limits_do_not_direct_users_to_make_buckets_public(monkeypatch):
    from app.providers.volcengine.audio import _assert_seed_audio_1_5_video_url

    with pytest.raises(ValueError, match="本机预览") as exc:
        _assert_seed_audio_1_5_video_url("http://127.0.0.1:5181/static/storage/clip.mp4", scene_label="参考视频")
    assert "公网对象存储" not in str(exc.value)
    monkeypatch.setattr(media_processing, "_convert_audio_bytes_to_wav_sync", lambda *_: b"sample")
    with pytest.raises(ValueError, match="缩短音频"):
        await media_processing._ensure_sa15_supported_audio_url("data:audio/ogg;base64,YWJj", max_inline_bytes=5)


async def test_loopback_preview_does_not_imply_provider_access(clean_trial, monkeypatch):
    settings = Settings(_env_file=None, lumen_web_port=15404, storage_local_root=str(clean_trial))
    storage = LocalStorageProvider(settings)
    url = settings.storage_public_base_url + "/users/owner/source.png"
    monkeypatch.setattr(upstream_media, "_is_local_object_key_authorized", AsyncMock(return_value=True))
    monkeypatch.setattr(upstream_media, "release_readonly_tx", AsyncMock())
    read = AsyncMock(return_value=SimpleNamespace(data=b"abc", to_data_uri=lambda: "data:image/png;base64,YWJj"))
    monkeypatch.setattr(upstream_media, "load_node_media", read)
    args = dict(db=Mock(), node=Mock(), storage=storage, requester_user_id="owner")
    encode = upstream_media._encode_url_for_cloud_provider
    assert await encode(url, allow_base64=False, **args) is None
    read.assert_not_awaited()
    assert await encode(url, allow_base64=True, **args) == "data:image/png;base64,YWJj"
    assert read.await_args.kwargs["preauthorized_keys"] == {"users/owner/source.png"}
    read.return_value = SimpleNamespace(data=None, size=20, mime_type="video/mp4")
    with pytest.raises(ValueError, match="视频文件体积"):
        await encode(url, max_inline_bytes=10, raise_on_too_large=True, **args)
    for name in ("_KLING_LOCAL_VIDEO_ERROR", "_SEEDANCE_LOCAL_VIDEO_ERROR", "_MINIMAX_LOCAL_AUDIO_ERROR"):
        message = getattr(generation_rules, name)
        assert "本机预览" in message and "STORAGE_PUBLIC_BASE_URL" not in message


def test_bilingual_quickstarts_use_the_same_commands():
    import re

    def commands(filename):
        text = (ROOT / filename).read_text()
        blocks = re.findall(r"```bash\n([^`]+)\n```", text)
        inline = re.findall(r"`(docker compose [^`\n]+)`", text)
        return blocks + inline

    zh = commands("README.md")
    assert zh == commands("README_EN.md")
    steps = "\n".join(zh)
    for step in (
        "scripts.lumen_check --local",
        "scripts.lumen_dev api",
        "scripts.lumen_dev worker",
        "docker compose stop",
        "docker compose start --wait",
        "npm run dev",
        "./lumen-trial init studio 5181",
        "./lumen-trial check studio",
        "./lumen-trial stop studio",
        "./lumen-trial up studio",
    ):
        assert step in steps


def test_trial_entrypoint_uses_the_actual_argv_and_keeps_password_private(clean_trial, monkeypatch, capsys):
    import sys
    from io import StringIO

    password = secrets.token_hex(18)
    monkeypatch.setattr(lumen_trial, "STATE", clean_trial)
    monkeypatch.setenv("TRIAL_ID", "a" * 32)
    monkeypatch.setenv("TRIAL_PORT", "18883")
    monkeypatch.setattr(sys, "argv", ["lumen_trial", "init", "--password-stdin"])
    monkeypatch.setattr(sys, "stdin", StringIO(password + "\n"))
    old_mask = os.umask(0o077)
    try:
        assert lumen_trial.main() == 0
    finally:
        os.umask(old_mask)
    out = capsys.readouterr()
    assert password not in out.out + out.err
    assert all(p.stat().st_mode & 0o077 == 0 for p in clean_trial.iterdir())
