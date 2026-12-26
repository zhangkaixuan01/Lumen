"""Plan recovery of disk space from superseded releases. Preview unless --apply."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.lumen_backup import checksum

REVISION = re.compile(r"[a-f0-9]{7,40}")
ASSET = re.compile(r"([a-f0-9]{64})  \./frontend/dist/assets/([\w.-]+-[\w-]{6,}\.[\w.]+)")


def regular(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def directory(path: Path) -> bool:
    return not path.is_symlink() and path.is_dir()


def release_assets(folder: Path) -> dict[str, str]:
    manifest = folder / "files.sha"
    if not regular(manifest):
        raise ValueError("Missing release manifest")
    hashes = {}
    for line in manifest.read_text().splitlines():
        match = ASSET.fullmatch(line)
        if match:
            hashes[match[2]] = match[1]
        elif "./frontend/dist/assets/" in line:
            raise ValueError("Unexpected asset path")
    if not hashes:
        raise ValueError("Empty release manifest")
    return hashes


def plan(root: Path, days: int) -> tuple[str, list[Path]]:
    if days < 7:
        raise ValueError("Keep at least seven days")
    cutoff = datetime.now(UTC) - timedelta(days=days)
    app = root / "app"
    backup = root / "backup"
    assets = app / "frontend" / "dist" / "assets"
    for path in (app, backup, app / "frontend", assets.parent, assets):
        if not directory(path):
            raise ValueError("Invalid release layout")
    marker = app / ".deployed_commit"
    if not regular(marker):
        raise ValueError("Invalid release marker")
    current = marker.read_text().strip()
    completed = {}
    for path in backup.glob("pre-*"):
        rev = path.name[4:]
        if not REVISION.fullmatch(rev) or not directory(path) or not regular(path / "finish"):
            continue
        finished = datetime.fromisoformat((path / "finish").read_text().strip())
        completed[rev] = (finished, path)
    if current not in completed:
        raise ValueError("Active release is incomplete")
    # An old release may have been reactivated out of chronological order.
    hold = set(sorted(completed, key=lambda rev: completed[rev][0], reverse=True)[:2])
    hold.add(current)
    manifest = completed[current][1] / "files.sha"
    index = app / "frontend/dist/index.html"
    if (
        not regular(manifest)
        or not regular(index)
        or (f"{checksum(index)}  ./frontend/dist/index.html" not in manifest.read_text().splitlines())
    ):
        raise ValueError("Live frontend does not match the release manifest")
    prior = completed[current][1] / "previous-app" / ".deployed_commit"
    if not directory(prior.parent) or not regular(prior) or prior.read_text().strip() not in completed:
        raise ValueError("Cannot identify the rollback release")
    hold.add(prior.read_text().strip())
    protected: set[str] = set()
    superseded = {}
    candidates = []
    for rev, (finished, folder) in completed.items():
        manifest = release_assets(folder)
        if rev in hold or finished >= cutoff:
            protected.update(manifest)
            continue
        superseded.update(manifest)
        # Never remove application trees, configuration, manifests, DB dumps or media.
        archive = folder / "release.tgz"
        if regular(archive):
            candidates.append(archive)
        old = folder / "previous-app"
        venv = old / "backend" / ".venv"
        if all(map(directory, (old, venv.parent, venv))) and regular(venv / "pyvenv.cfg"):
            candidates.append(venv)
    # A truncated manifest may still include the correct index checksum.
    entry_assets = set(re.findall(r"""(?:src|href)=["']/?assets/([\w.-]+)["']""", index.read_text()))
    if not entry_assets.issubset(release_assets(completed[current][1])):
        raise ValueError("Incomplete live asset manifest")
    for name in sorted(superseded.keys() - protected):
        path = assets / name
        if regular(path) and checksum(path) == superseded[name]:
            candidates.append(path)
    return current, candidates


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/opt/lumen"))
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    current, paths = plan(root, args.days)
    size = sum(
        file.stat().st_size
        for path in paths
        for file in ([path] if path.is_file() else path.rglob("*"))
        if regular(file)
    )
    print(
        json.dumps(dict(active=current, bytes=size, apply=args.apply, paths=[str(p.relative_to(root)) for p in paths]))
    )
    if args.apply:
        for path in paths:
            if (root / "app" / ".deployed_commit").read_text().strip() != current:
                raise RuntimeError("Deployment changed during cleanup")
            if any(not directory(p) for p in path.parents if p.is_relative_to(root)):
                raise RuntimeError("Release layout changed during cleanup")
            if path.name == ".venv" and directory(path) and regular(path / "pyvenv.cfg"):
                shutil.rmtree(path)
            elif regular(path):
                path.unlink()
            else:
                raise RuntimeError("Release file type changed during cleanup")


if __name__ == "__main__":
    main()
