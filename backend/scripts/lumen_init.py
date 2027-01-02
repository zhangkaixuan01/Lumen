"""Explicit one-time initialization for a new local Compose project. Never part of startup."""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
import tempfile
import warnings
from pathlib import Path

from app.core.config import Settings
from app.core.installation import InstallationError, bootstrap_password
from scripts.lumen_local import ROOT, available, compose_status, writable


def require_fresh(root: Path) -> None:
    target = root / ".env"
    if target.exists() or target.is_symlink():
        raise InstallationError("Existing .env. Keep it, including JWT_SECRET_KEY. Initialization skipped.")
    if not writable(root):
        raise InstallationError("Cannot write the project directory. Check permissions.")
    overrides = {name.upper() for name in os.environ} & {
        "APP_ENV",
        "JWT_SECRET_KEY",
        "LUMEN_INSTANCE_ID",
        "BOOTSTRAP_ADMIN_PASSWORD",
        "DATABASE_URL",
        "REDIS_URL",
        "STORAGE_PROVIDER",
        "STORAGE_LOCAL_ROOT",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_ENV_FILES",
    }
    if overrides:
        raise InstallationError("Review external configuration before initialization: " + ", ".join(sorted(overrides)))
    data = root / "backend" / "data"
    if (
        data.is_symlink()
        or (data.exists() and any(data.iterdir()))
        or any(
            path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
            for folder in (root, root / "backend")
            for path in folder.glob("*")
        )
    ):
        raise InstallationError("Existing local data found. Restore the original .env before starting.")
    if compose_status(root) != "fresh" or not all(available(port) for port in (5432, 6379)):
        raise InstallationError("Run scripts.lumen_check --local. Verify volumes, ports and restore any existing .env.")


def initialize(root: Path, password: str) -> None:
    require_fresh(root)
    instance = secrets.token_hex(16)
    key = secrets.token_urlsafe(48)
    # Reject interpolated expressions rather than silently changing the user's password.
    if password == "admin" or "${" in password:
        raise InstallationError("Choose a unique password without variable interpolation.")
    settings = Settings(_env_file=None, app_env="production", jwt_secret_key=key, bootstrap_admin_password=password)
    bootstrap_password(settings)
    quoted = password.replace("\\", "\\\\").replace("'", "\\'")
    body = (
        f"APP_ENV=development\nLUMEN_INSTANCE_ID={instance}\nJWT_SECRET_KEY={key}\n"
        f"BOOTSTRAP_ADMIN_PASSWORD='{quoted}'\nSTORAGE_PROVIDER=local\n"
    )
    fd, name = tempfile.mkstemp(dir=root, prefix=".lumen-init-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        verified = Settings(_env_file=name)
        if verified.bootstrap_admin_password != password or verified.jwt_secret_key != key:
            raise InstallationError(
                "Cannot round-trip configuration. Review shell overrides or choose another password."
            )
        os.link(name, root / ".env")
    finally:
        Path(name).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-admin", action="store_true", help="Do not create an initial administrator.")
    args = parser.parse_args()
    try:
        require_fresh(ROOT)
        password = ""
        if not args.skip_admin:
            if not sys.stdin.isatty():
                raise InstallationError("Use a private terminal, or explicitly choose --skip-admin.")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("Initial admin password (6–128 characters): ")
                if not password or password != getpass.getpass("Repeat password: "):
                    raise InstallationError("Passwords empty or different. No configuration written.")
        initialize(ROOT, password)
    except InstallationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt, OSError, ValueError, getpass.GetPassWarning):
        print("Initialization stopped. Check permissions and existing configuration.", file=sys.stderr)
        return 1
    print("Created .env. Back it up privately with this installation. Do not regenerate it on upgrade.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
