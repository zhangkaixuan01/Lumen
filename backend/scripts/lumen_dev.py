"""Host development commands. Never starts databases or changes project data."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

from app.core.config import Settings
from app.storage.preflight import DRIVERS
from scripts.lumen_local import ROOT, available, listener_hint


def sync_args(provider: str, *, reinstall: bool = False) -> list[str]:
    command = ["uv", "sync", "--locked", "--extra", "dev"]
    if provider != "local":
        command.extend(["--extra", DRIVERS[provider][1]])
    if reinstall:
        command.append("--reinstall")
    return command


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("api", "worker", "sync"))
    parser.add_argument("--reinstall", action="store_true", help="Regenerate virtual environment scripts after moving.")
    args = parser.parse_args()
    if args.reinstall and args.command != "sync":
        parser.error("--reinstall requires sync")
    try:
        settings = Settings()
    except ValueError:
        parser.error("Check configuration with scripts.lumen_check.")
    os.chdir(ROOT / "backend")
    if args.command == "sync":
        return subprocess.call(sync_args(settings.storage_provider, reinstall=args.reinstall))
    if settings.app_env not in ("local", "dev", "development"):
        parser.error("Only use these launch commands for local development.")
    if len(set(settings.listeners())) != 4:
        parser.error("Choose four distinct ports in the root .env.")
    if args.command == "api":
        port = settings.lumen_api_port
        if not available(port):
            parser.error(f"Port {port} is occupied. {listener_hint(port)}")
        command = ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--reload"]
    else:
        command = ["arq", "app.workers.arq_worker.WorkerSettings"]
    # Avoid absolute console-script shebangs left by Python environments moved with the checkout.
    os.execv(sys.executable, [sys.executable, "-m", *command])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
