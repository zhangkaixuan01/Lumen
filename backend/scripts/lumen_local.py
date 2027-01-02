"""Read-only checks for the repository's local Compose topology."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

from app.core.config import LocalPorts
from app.core.installation import InstallationError

ROOT = Path(__file__).resolve().parents[2]


def add_local_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", help="Explicitly select a separate, new Compose project.")
    for field in LocalPorts.model_fields:
        parser.add_argument("--" + field.removeprefix("lumen_").replace("_", "-"), dest=field)


def local_options(args, root: Path) -> tuple[str | None, LocalPorts]:
    if args.project is not None and not re.fullmatch("[a-z0-9][a-z0-9_-]{0,39}", args.project):
        raise InstallationError("Use a short lowercase Compose project name, e.g. lumen-dev2.")
    supplied = {name: getattr(args, name) for name in LocalPorts.model_fields if getattr(args, name) is not None}
    if (supplied or args.project) and (root / ".env").exists():
        raise InstallationError("Existing .env. Keep its project name and configure ports there.")
    try:
        ports = LocalPorts(_env_file=root / ".env", **supplied)
    except ValueError:
        raise InstallationError("Local ports must be integers from 1 to 65535.") from None
    if len(set(ports.listeners())) != 4:
        raise InstallationError("Choose four distinct local ports.")
    return args.project, ports


def available(port: int) -> bool:
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        if family == socket.AF_INET6 and not socket.has_ipv6:
            continue
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.bind((host, port))
        except OSError as exc:
            import errno

            if family == socket.AF_INET6 and exc.errno in {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT}:
                continue
            return False
    return True


def writable(path: Path) -> bool:
    """Check an existing directory or the first parent of a proposed new one, without mkdir."""
    try:
        while not path.exists():
            if path.is_symlink() or path.parent == path:
                return False
            path = path.parent
        return path.is_dir() and bool(path.stat().st_mode & 0o222) and os.access(path, os.R_OK | os.W_OK | os.X_OK)
    except OSError:
        return False


def _docker(root: Path, *args: str, **overrides: str) -> str:
    return subprocess.run(
        ["docker", *args],
        cwd=root,
        check=True,
        timeout=5,
        capture_output=True,
        text=True,
        env={**os.environ, **overrides},
    ).stdout


def compose_status(root: Path, *, project: str | None = None, web_port: int | None = None) -> str:
    """Never print inspect output or run compose up/down. Include stopped containers and retained volumes."""
    try:
        overrides = {"COMPOSE_PROJECT_NAME": project, "LUMEN_CONTAINER_PREFIX": project} if project else {}
        config = json.loads(_docker(root, "compose", "config", "--format", "json", **overrides))
        names = {s["container_name"] for s in config["services"].values()}
        expected = {v["name"] for v in config["volumes"].values()}
        # Compose selects existing services by project labels, even with different container names.
        fmt = '{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "io.lumen.dev.web-port"}}'
        present = set()
        for row in _docker(root, "ps", "-a", "--format", fmt).splitlines():
            name, _, labels = row.partition("\t")
            owner, _, saved_port = labels.partition("\t")
            if owner == config["name"] and name not in names:
                return "foreign_containers"
            if name in names:
                present.add(name)
            elif web_port and saved_port == str(web_port):
                return "reserved_web_port"
        volumes = set()
        fmt = '{{.Name}}\t{{.Label "io.lumen.trial.port"}}'
        for row in _docker(root, "volume", "ls", "--format", fmt).splitlines():
            volume, _, trial_port = row.partition("\t")
            if web_port and trial_port == str(web_port):
                return "reserved_web_port"
            volumes.add(volume)
        if (present or expected & volumes) and not expected.issubset(volumes):
            return "partial_volumes"
        if present:
            relocated = False
            for info in json.loads(_docker(root, "inspect", *sorted(present))):
                labels = info["Config"].get("Labels") or {}
                directory = labels.get("com.docker.compose.project.working_dir")
                if (
                    not directory
                    or labels.get("com.docker.compose.project") != config["name"]
                    or not any(m.get("Name") in expected for m in info["Mounts"])
                ):
                    return "foreign_containers"
                if Path(directory).resolve() != root.resolve():
                    if Path(directory).exists():
                        return "foreign_containers"
                    relocated = True
            return "relocated" if relocated else "existing"
        if expected & volumes:
            return "existing"
        if not project and any(v.endswith(("_lumen_pg_data", "_lumen_redis_data")) for v in volumes):
            return "other_volumes"
        return "fresh"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return "docker_unknown"


def listener_hint(port: int) -> str:
    # Only process IDs are relevant. Never expose command lines or account names.
    try:
        ids = subprocess.run(
            ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=2
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        ids = []
    owners = ", ".join(x for x in ids[:8] if x.isdecimal())
    return ("Listener PID " + owners + ". " if owners else "") + "Check port ownership before reusing this instance."


def local_checks(root: Path = ROOT, *, project: str | None = None, ports: LocalPorts | None = None):
    """Each item is (name, passed, remediation) for the standard contributor setup."""
    for tool in ("git", "uv", "node", "npm", "docker"):
        yield tool, bool(shutil.which(tool)), f"Install {tool} and check PATH."
    for lock in ("backend/uv.lock", "frontend/package-lock.json", "docker-compose.yml"):
        yield lock, (root / lock).is_file(), "Check out the complete project and lockfiles."
    yield "workspace", writable(root), "Check workspace permissions."
    yield "disk", shutil.disk_usage(root).free >= 1024**3, "Free at least 1 GiB before installing dependencies."
    ports = ports or LocalPorts(_env_file=root / ".env")
    status = compose_status(root, project=project, web_port=ports.lumen_web_port)
    yield (
        "compose." + status,
        status == "fresh" or (status == "existing" and (root / ".env").is_file()),
        "Check original volumes. After moving, run scripts.lumen_dev sync --reinstall and docker compose start --wait."
        if status == "relocated"
        else f"Port {ports.lumen_web_port} belongs to a saved instance. Choose another --web-port for a new project."
        if status == "reserved_web_port"
        else "Check Docker and Compose, project ownership and volumes. Recover the matching .env before reuse.",
    )
    for port in ports.listeners():
        free = available(port)
        yield f"port.{port}", free, "" if free else listener_hint(port)
