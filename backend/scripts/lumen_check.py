"""Lumen installation checks. Read only unless --probe-storage is requested."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import dotenv_values
from pydantic import ValidationError
from pydantic_settings import SettingsError

from app.core.config import _INSECURE_JWT_SECRETS, ROOT_ENV_FILE, LocalPorts, Settings
from app.core.installation import InstallationError
from app.storage.factory import build_storage_provider
from app.storage.local import resolve_local_storage_root
from app.storage.preflight import storage_issues
from scripts.lumen_dependencies import (
    Check,
    bounded,
    database_checks,
    failure,
    frontend_check,
    redis_checks,
    success,
)
from scripts.lumen_local import ROOT, add_local_options, local_checks, local_options, writable
from scripts.lumen_media_check import media_check, probe_storage


def sources(path: Path) -> dict:
    names = {name.upper() for name in Settings.model_fields}
    external = {name.upper() for name in os.environ} & names
    env = dotenv_values(path, interpolate=False) if path.is_file() else {}
    file = {name.upper() for name, value in env.items() if value is not None} & names
    return {
        "file": "repository/.env" if path.is_file() else "absent",
        "overridden": sorted(file & external),
        "from_file": sorted(file - external),
        "from_process": sorted(external),
        "defaults": sorted(names - external - file),
    }


def config_checks(settings: Settings, strict: bool) -> list[Check]:
    checks = []
    secret = settings.jwt_secret_key.strip()
    if not secret or secret in _INSECURE_JWT_SECRETS:
        checks.append(
            failure(
                "config",
                "missing_configuration",
                "Recover the original JWT_SECRET_KEY. Only a new project should run scripts.lumen_init.",
            )
        )
    elif len(secret) < 32:
        checks.append(
            Check(
                "config",
                "unknown",
                "unsafe_secret",
                "Recover original JWT_SECRET_KEY for existing data. Choose a fresh secret only on new installs.",
                strict,
            )
        )
    else:
        checks.append(success("config", "secret_set"))
    if not settings.lumen_instance_id.strip():
        checks.append(Check("config", "unknown", "missing_instance", "Set a persistent LUMEN_INSTANCE_ID.", strict))
    return checks


def media_checks(settings: Settings, *, strict: bool = False) -> list[Check]:
    driver = settings.storage_provider
    issues = storage_issues(settings)
    if driver == "local" and not writable(resolve_local_storage_root(settings.storage_local_root)):
        issues.append("STORAGE_LOCAL_ROOT permissions")
    result = [
        failure("storage", "invalid." + driver, "Check " + ", ".join(issues))
        if issues
        else success("storage", "configured." + driver)
    ]
    mode = "local" if driver == "local" else ("private" if settings.storage_private_bucket else "public")
    result.append(
        Check(
            "external_read",
            "unknown",
            "not_verified." + mode,
            "Browser playback and remote model access require separate verification.",
        )
    )
    try:
        code = media_check()
    except Exception:
        code = "ffmpeg_failed"
    result.append(
        success("media", code)
        if code == "encoded"
        else Check(
            "media",
            "unknown" if code == "font_unverified" else "fail",
            code,
            "Check imageio-ffmpeg, libass, H.264, AAC and installed CJK fonts.",
            strict and code == "ffmpeg_failed",
            True,
        )
    )
    return result


async def service_checks(settings: Settings, args) -> list[Check]:
    from scripts.lumen_monitor import readiness

    results = []
    api_id = None
    if args.strict or args.ready_url:
        try:
            async with asyncio.timeout(args.timeout):
                url = args.ready_url or settings.local_ready_url
                state = await readiness(url, include_runtime=True)
            api_id = state.get("runtime")
            ok = state["ready"] and all(state.get(key) == "ok" for key in ("database", "redis", "worker"))
        except Exception:
            ok = False
        results.append(
            success("ready", "accepting")
            if ok
            else failure("ready", "not_ready", "Check API address, DB, Redis and Worker.", retryable=True)
        )
    redis = redis_checks(settings, args.strict, api_id, trial_archive=args.trial_archive)
    results.extend(await bounded("redis", args.timeout, redis))
    return results


async def run(args, env_path: Path = ROOT_ENV_FILE) -> tuple[dict, list[Check]]:
    origin = sources(env_path)
    if args.local:
        try:
            project, ports = local_options(args, env_path.parent)
        except InstallationError as exc:
            return origin, [failure("local", "invalid", str(exc))]
        return origin, [
            success("local", name) if ok else failure("local", name, action, retryable=True)
            for name, ok, action in local_checks(env_path.parent, project=project, ports=ports)
        ]
    try:
        settings = Settings(_env_file=env_path)
    except SettingsError:
        return origin, [failure("config", "invalid_format", "Check CORS_ORIGINS JSON and .env formatting.")]
    except (ValueError, TypeError) as exc:
        fields = []
        if isinstance(exc, ValidationError):
            fields = sorted(
                {
                    str(loc).upper()
                    for e in exc.errors(include_input=False, include_context=False)
                    for loc in e["loc"]
                    if loc in Settings.model_fields
                }
            )
        return origin, [
            failure("config", "invalid", "Check " + (", ".join(fields) or "JWT_SECRET_KEY and field formats"))
        ]
    checks = config_checks(settings, args.strict)
    checks.extend(media_checks(settings, strict=args.strict))
    checks.extend(await bounded("database", args.timeout, database_checks(settings)))
    deadline = time.monotonic() + args.wait
    while True:
        services = await service_checks(settings, args)
        if not any(c.retryable and (c.blocking or c.scope == "arq") for c in services) or time.monotonic() >= deadline:
            break
        await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))
    checks.extend(services)
    if args.strict or args.frontend_manifest:
        manifest = args.frontend_manifest or str(ROOT / "frontend/dist/lumen-release.json")
        frontend = frontend_check(settings, manifest, args.timeout, trial_archive=args.trial_archive)
        checks.extend(await bounded("frontend", args.timeout, frontend))
    if not args.probe_storage:
        checks.append(
            Check("storage_write", "unknown", "unverified", "Opt in with --probe-storage for one 1 KiB object.")
        )
    elif any(item.blocking for item in checks):
        checks.append(Check("storage_write", "skipped", "resolve_blockers", "Resolve blocking issues before probing."))
    else:
        result, cleanup = await probe_storage(build_storage_provider(settings), settings, args.timeout)
        checks.append(
            success("storage_write", result)
            if result == "verified"
            else failure("storage_write", result, "Check access, signing and object integrity.", retryable=True)
        )
        if cleanup:
            checks.append(failure("cleanup", "verify_removal", "Check and remove only the test object " + cleanup))
    return origin, checks


def arguments(argv=None, *, trial_archive: bool = False):
    parser = argparse.ArgumentParser(description=__doc__)
    exclusive = parser.add_mutually_exclusive_group()
    exclusive.add_argument(
        "--local", action="store_true", help="Pre-install tools, Compose ownership and port checks only."
    )
    exclusive.add_argument(
        "--release", action="store_true", help="Require matching API, Worker, frontend and ready state."
    )
    add_local_options(parser)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--wait", type=int, default=0, help="Worker startup grace in seconds (0–120).")
    parser.add_argument("--timeout", type=int, default=6, help="Timeout per dependency in seconds (1–30).")
    parser.add_argument("--ready-url", help="Ready endpoint. Release checks default to the configured local API port.")
    parser.add_argument("--frontend-manifest", help="Served URL or local file path for lumen-release.json.")
    parser.add_argument(
        "--probe-storage", action="store_true", help="Write, verify and remove one random lumen-check/ object."
    )
    args = parser.parse_args(argv)
    # The archive mode belongs to the container launcher only. It cannot relax --release.
    if trial_archive and (args.release or args.local or not args.ready_url or not args.frontend_manifest):
        parser.error("A source trial requires its own ready and manifest endpoints.")
    args.trial_archive = trial_archive
    args.strict = args.release or trial_archive
    if not args.local and (
        args.project is not None or any(getattr(args, k) is not None for k in LocalPorts.model_fields)
    ):
        parser.error("Project and port options require --local.")
    if not 1 <= args.timeout <= 30 or not 0 <= args.wait <= 120:
        parser.error("Check --wait and --timeout ranges.")
    if args.local and (args.probe_storage or args.frontend_manifest or args.ready_url or args.wait):
        parser.error("--local only checks the contributor setup.")
    return args


def main(argv=None, *, trial_archive: bool = False) -> int:
    args = arguments(argv, trial_archive=trial_archive)
    # Third-party diagnostics may include environment values or connection strings.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        source, checks = asyncio.run(run(args))
        code = int(any(c.blocking for c in checks))
    except Exception:
        source = {}
        checks = [failure("check", "cannot_run", "Check repository files, .env permissions, uv sync and dependencies.")]
        code = 2
    finally:
        logging.disable(previous)
    checks.sort(key=lambda c: not c.blocking)
    if args.json:
        print(
            json.dumps(
                {"exit_code": code, "sources": source, "checks": [c.as_dict() for c in checks]}, ensure_ascii=False
            )
        )
    else:
        for c in checks:
            if c.metrics:
                print("Metrics", json.dumps(c.metrics, sort_keys=True))
            print(f"{'BLOCK' if c.blocking else c.status:7} {c.scope}  {c.code}  {c.action}".rstrip())
        if source:
            print("Settings file", source["file"], "｜ process overrides", ", ".join(source["overridden"]) or "none")
            print("From environment", ", ".join(source["from_process"]) or "none")
    return code


if __name__ == "__main__":
    sys.exit(main())
