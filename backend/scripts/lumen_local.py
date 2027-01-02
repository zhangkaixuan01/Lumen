"""Read-only checks for the repository's local Compose topology."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCAL_PORTS = (5432, 6379, 8000, 5173)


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


def _docker(root: Path, *args: str) -> str:
    return subprocess.run(["docker", *args], cwd=root, check=True, timeout=5, capture_output=True, text=True).stdout


def compose_status(root: Path) -> str:
    """Never print inspect output or run compose up/down. Include stopped containers and retained volumes."""
    try:
        config = json.loads(_docker(root, "compose", "config", "--format", "json"))
        names = {s["container_name"] for s in config["services"].values()}
        expected = {v["name"] for v in config["volumes"].values()}
        volumes = set(_docker(root, "volume", "ls", "-q").splitlines())
        present = names.intersection(_docker(root, "ps", "-a", "--format", "{{.Names}}").splitlines())
        if (present or expected & volumes) and not expected.issubset(volumes):
            return "partial_volumes"
        if present:
            for info in json.loads(_docker(root, "inspect", *sorted(present))):
                labels = info["Config"].get("Labels") or {}
                directory = labels.get("com.docker.compose.project.working_dir")
                if (
                    not directory
                    or Path(directory).resolve() != root.resolve()
                    or labels.get("com.docker.compose.project") != config["name"]
                    or not any(m.get("Name") in expected for m in info["Mounts"])
                ):
                    return "foreign_containers"
            return "existing"
        if expected & volumes:
            return "existing"
        if any(v.endswith(("_lumen_pg_data", "_lumen_redis_data")) for v in volumes):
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


def local_checks(root: Path = ROOT):
    """Each item is (name, passed, remediation) for the standard contributor setup."""
    for tool in ("git", "uv", "node", "npm", "docker"):
        yield tool, bool(shutil.which(tool)), f"Install {tool} and check PATH."
    for lock in ("backend/uv.lock", "frontend/package-lock.json", "docker-compose.yml"):
        yield lock, (root / lock).is_file(), "Check out the complete project and lockfiles."
    yield "workspace", writable(root), "Check workspace permissions."
    yield "disk", shutil.disk_usage(root).free >= 1024**3, "Free at least 1 GiB before installing dependencies."
    status = compose_status(root)
    yield (
        "compose." + status,
        status == "fresh" or (status == "existing" and (root / ".env").is_file()),
        ("Check Docker and Compose, project ownership and volumes. Recover the matching .env before reuse."),
    )
    for port in LOCAL_PORTS:
        free = available(port)
        yield f"port.{port}", free, "" if free else listener_hint(port)
