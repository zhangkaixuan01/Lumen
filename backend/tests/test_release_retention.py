import sys
from datetime import UTC, datetime, timedelta

import pytest

from scripts.lumen_backup import checksum
from scripts.lumen_releases import main, plan


def test_retention_preview_and_apply_preserve_recovery_and_unknown_files(tmp_path, monkeypatch):
    app = tmp_path / "app"
    assets = app / "frontend/dist/assets"
    assets.mkdir(parents=True)
    (app / ".deployed_commit").write_text("aaaaaaa")
    (app / "frontend/dist/index.html").write_text('<script src="/assets/index-aaaaaaa.js"></script>')
    old = tmp_path / "backup/pre-ccccccc"
    for i, rev in enumerate(["aaaaaaa", "bbbbbbb", "ccccccc"]):
        folder = tmp_path / "backup" / f"pre-{rev}"
        venv = folder / "previous-app/backend/.venv"
        venv.mkdir(parents=True)
        (venv / "pyvenv.cfg").touch()
        (folder / "previous-app/.deployed_commit").write_text("bbbbbbb")
        (folder / "finish").write_text((datetime.now(UTC) - timedelta(days=18 + i)).isoformat())
        (folder / "release.tgz").touch()
        (folder / "cutover.dump").touch()
        (folder / "previous-app/.env").touch()
        files = [assets / f"index-{rev}.js", assets / "shared-abcdefg.css"]
        for file in files:
            file.write_text("asset")
        files.append(app / "frontend/dist/index.html")
        (folder / "files.sha").write_text("".join(f"{checksum(f)}  ./{f.relative_to(app)}\n" for f in files))
    (assets / "unknown-abcdefg.js").touch()
    (tmp_path / "backup/sets").mkdir()
    (tmp_path / "backup/pre-ddddddd").mkdir()
    (tmp_path / "backup/pre-ddddddd/release.tgz").touch()
    monkeypatch.setattr(sys, "argv", ["preview", "--root", str(tmp_path)])
    main()
    assert (old / "release.tgz").exists()
    assert (assets / "index-ccccccc.js").exists()
    with pytest.raises(ValueError):
        plan(tmp_path, 0)
    marker = app / ".deployed_commit"
    current_manifest = tmp_path / "backup/pre-aaaaaaa/files.sha"
    original = current_manifest.read_text()
    current_manifest.write_text("".join(line for line in original.splitlines(True) if "index-aaaaaaa.js" not in line))
    with pytest.raises(ValueError, match="Incomplete live asset"):
        plan(tmp_path, 14)
    current_manifest.write_text(original)
    marker.rename(app / "moved")
    marker.symlink_to(app / "moved")
    with pytest.raises(ValueError, match="Invalid release marker"):
        plan(tmp_path, 14)
    marker.unlink()
    (app / "moved").rename(marker)
    superseded = assets / "index-ccccccc.js"
    superseded.write_text("edited")
    assert superseded not in plan(tmp_path, 14)[1]
    superseded.write_text("asset")
    sys.argv.append("--apply")
    main()
    assert not (old / "release.tgz").exists()
    assert not (old / "previous-app/backend/.venv").exists()
    assert not (assets / "index-ccccccc.js").exists()
    assert (old / "cutover.dump").exists()
    assert (old / "previous-app/.env").exists()
    assert (tmp_path / "backup/pre-ddddddd/release.tgz").exists()
    assert (tmp_path / "backup/pre-bbbbbbb/release.tgz").exists()
    assert (tmp_path / "backup/pre-aaaaaaa/release.tgz").exists()
    assert len(list(assets.iterdir())) == 4
    assert not plan(tmp_path, 14)[1]
    (tmp_path / "backup/pre-aaaaaaa/files.sha").unlink()
    with pytest.raises(ValueError):
        plan(tmp_path, 14)
