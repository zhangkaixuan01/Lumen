#!/usr/bin/env python3
"""Local PostgreSQL + media backups. Verification can only restore to a new scratch DB."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

FILES = ("postgres.dump", "storage.tar.gz")
NAME = re.compile(r"lumen-\d{8}T\d{6}Z-[0-9a-f]{8}")


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path: Path) -> None:
    manifest = json.loads((path / "manifest.json").read_text())
    if manifest.get("format") != 1 or manifest["sha256"] != {k: checksum(path / k) for k in FILES}:
        raise ValueError("backup checksum mismatch")


def pg(args, *cmd, **kw):
    prefix = ["docker", "exec", "-i", "-u", "postgres", args.container] if args.container else []
    if not prefix and os.geteuid() == 0:
        prefix = ["runuser", "-u", "postgres", "--"]
    return subprocess.run([*prefix, *cmd], check=True, cwd="/", **kw)


def regular_only(info: tarfile.TarInfo):
    if not (info.isdir() or info.isfile()):
        raise ValueError(f"unsupported media entry: {info.name}")
    return info


def create(args):
    root = args.root
    source = args.storage.resolve(strict=True)
    if not source.is_dir() or root.is_relative_to(source):
        raise ValueError("set a media directory outside the backup directory")
    now = datetime.now(UTC)
    name = now.strftime("lumen-%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
    with tempfile.TemporaryDirectory(dir=root, prefix=".partial-") as tmp:
        stage = Path(tmp)
        with (stage / FILES[0]).open("wb") as dump:
            pg(args, "pg_dump", "--no-password", "--format=custom", "--dbname", args.database, stdout=dump)
        with (stage / FILES[0]).open("rb") as dump:
            pg(args, "pg_restore", "--list", stdin=dump, stdout=subprocess.DEVNULL)
        with tarfile.open(stage / FILES[1], "w:gz", compresslevel=1) as tar:
            tar.add(source, arcname="storage", filter=regular_only)
        manifest = {
            "format": 1,
            "created": now.isoformat(),
            "database": args.database,
            "sha256": {k: checksum(stage / k) for k in FILES},
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        verify(stage)
        for file in stage.iterdir():
            with file.open("rb") as fh:
                os.fsync(fh.fileno())
        stage.rename(root / name)
    print(root / name)
    # Rotation is opt-in. Only remove our own complete sets, never the last two.
    if args.retain_days:
        cutoff = now - timedelta(days=args.retain_days)
        for old in backups(root)[2:]:
            if datetime.fromtimestamp(old.stat().st_mtime, UTC) < cutoff:
                verify(old)
                shutil.rmtree(old)


def backups(root):
    return sorted(
        (
            p
            for p in root.iterdir()
            if NAME.fullmatch(p.name)
            and not p.is_symlink()
            and p.is_dir()
            and {x.name for x in p.iterdir()} == {*FILES, "manifest.json"}
        ),
        reverse=True,
    )


def drill(args):
    sets = backups(args.root)
    if not sets:
        raise ValueError("no complete backups")
    path = sets[0] if not args.name else args.root / args.name
    if path not in sets:
        raise ValueError("expected an existing backup name")
    verify(path)
    scratch = "lumen_verify_" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=args.root, prefix=".verify-") as tmp:
        with tarfile.open(path / FILES[1], "r:gz") as tar:
            tar.extractall(tmp, filter="data")
        storage = Path(tmp) / "storage"
        if not storage.is_dir():
            raise ValueError("missing media directory")
        pg(args, "createdb", "--no-password", "--template=template0", scratch)
        try:
            with (path / FILES[0]).open("rb") as dump:
                pg(
                    args,
                    "pg_restore",
                    "--no-password",
                    "--no-owner",
                    "--no-privileges",
                    "--exit-on-error",
                    "--single-transaction",
                    "--dbname",
                    scratch,
                    stdin=dump,
                )
            sql = (
                "SELECT version_num,(SELECT count(*) FROM canvases),"
                "(SELECT count(*) FROM canvas_nodes) FROM alembic_version"
            )
            rows = pg(args, "psql", "-XAtw", "-v", "ON_ERROR_STOP=1", "-d", scratch, "-c", sql, stdout=subprocess.PIPE)
            revision, canvases, nodes = rows.stdout.decode().strip().split("|")
            print(
                json.dumps(
                    dict(
                        backup=path.name,
                        revision=revision,
                        canvases=int(canvases),
                        nodes=int(nodes),
                        local_files=sum(p.is_file() for p in storage.rglob("*")),
                    )
                )
            )
        finally:
            pg(args, "dropdb", "--no-password", scratch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "verify"])
    parser.add_argument("--root", type=Path, default=Path("/opt/lumen/backup/sets"))
    parser.add_argument("--storage", type=Path, default=Path("/opt/lumen/storage"))
    parser.add_argument("--database", default="lumen")
    parser.add_argument("--container", help="Run client tools inside this PostgreSQL container")
    parser.add_argument("--name", help="Backup directory name for verify, default newest")
    parser.add_argument("--retain-days", type=int, default=0, help="0 disables rotation")
    args = parser.parse_args()
    if args.retain_days < 0 or not re.fullmatch("[a-zA-Z0-9_]+", args.database):
        parser.error("invalid retention or database")
    os.umask(0o077)
    args.root = args.root.resolve()
    args.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.root.stat().st_mode & 0o077:
        parser.error("backup root must be private (0700)")
    with (args.root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (create if args.action == "create" else drill)(args)


if __name__ == "__main__":
    main()
