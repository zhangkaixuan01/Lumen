import json
from datetime import UTC, datetime

import pytest

from scripts.lumen_backup import FILES, backups, checksum, verify
from scripts.lumen_monitor import alarms, local_metrics


def test_backup_discovery_checksum_and_freshness(tmp_path):
    stage = tmp_path / ".partial-abcd"
    stage.mkdir()
    assert not backups(tmp_path)
    assert "backup_age_s" in alarms(local_metrics(tmp_path))
    target = tmp_path / "lumen-20260101T000001Z-1234abcd"
    target.mkdir()
    for f in FILES:
        (target / f).write_bytes(b"placeholder")
    manifest = {
        "format": 1,
        "created": datetime.now(UTC).isoformat(),
        "sha256": {f: checksum(target / f) for f in FILES},
    }
    (target / "manifest.json").write_text(json.dumps(manifest))
    assert backups(tmp_path) == [target]
    verify(target)
    assert "backup_age_s" not in alarms(local_metrics(tmp_path))
    (target / FILES[0]).write_bytes(b"corruption")
    with pytest.raises(ValueError, match="checksum"):
        verify(target)


def test_monitor_alarm_thresholds():
    assert alarms({"ready": 1, "backup_age_s": 0}) == []
    unhealthy = {
        "ready": 0,
        "backup_age_s": 36 * 3600 + 1,
        "disk_free_pct": 8,
        "memory_free_pct": 9,
        "queue_wait_s": 301,
        "overdue_jobs": 1,
        "sync_wait_s": 181,
        "failed_runs_15m": 5,
    }
    assert set(alarms(unhealthy)) == set(unhealthy) - {"ready"} | {"not_ready"}
