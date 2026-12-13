"""Global pytest configuration for strict SQLite FK enforcement, state hygiene & cross-machine adaptive parallelism.

1. Strict SQLite FK parity & fast test I/O:
   - ``PRAGMA foreign_keys=ON`` ensures ``passive_deletes=True`` cascades and ORM UOW flush ordering
     match production PostgreSQL.
   - ``PRAGMA busy_timeout=5000``, ``PRAGMA synchronous=OFF``, and ``PRAGMA temp_store=MEMORY``
     prevent transient multi-connection SQLite lock errors under parallel load and eliminate
     Windows/Linux fsync barriers without overriding per-engine WAL configurations.
2. Adaptive cross-machine worker sizing (``pytest_xdist_auto_num_workers``):
   - Scales dynamically from 1-vCPU / low-RAM containers (falls back to ``0`` = zero-overhead in-process
     serial execution) up to multi-core workstations (capped at 6 workers with 350 MB/worker RAM headroom
     so parallel FFmpeg subprocesses never thrash or OOM).
   - Single-file runs (e.g. ``pytest tests/test_auth.py``) bypass xdist worker spawning automatically.
   - Override explicitly via ``LUMEN_PYTEST_WORKERS=<int>`` (``0`` or ``1`` forces serial).
3. Test-mode scrypt work factor (``_SCRYPT_N = 16`` unless ``@pytest.mark.production_scrypt``):
   - Exercises real ``hashlib.scrypt`` + random salt + wire format at ~0.15 ms/call instead of ~160 ms/call.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.core import security as _security_mod
from app.evals.sandbox_context import set_cached_spec_version_id
from app.services.usage_audit import (
    clear_spec_version_existence_cache,
    set_audit_session_factory,
)


def _detect_available_memory_mb() -> int | None:
    """Best-effort stdlib detection of available physical RAM in MiB (Windows & Linux)."""
    try:
        if sys.platform == "win32":

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullAvailPhys // (1024 * 1024))
        elif Path("/proc/meminfo").is_file():
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    info[k.strip()] = int(parts[0])  # KiB
            if "MemAvailable" in info:
                return info["MemAvailable"] // 1024
            if "MemFree" in info:
                return (info["MemFree"] + info.get("Buffers", 0) + info.get("Cached", 0)) // 1024
    except Exception:
        return None
    return None


def _is_single_file_invocation(config: pytest.Config) -> bool:
    """Return True when the user explicitly targeted a single test file or nodeid."""
    raw_args = [str(a) for a in (getattr(config, "args", None) or []) if not str(a).startswith("-")]
    if len(raw_args) != 1:
        return False
    file_part = raw_args[0].split("::", 1)[0]
    p = Path(file_part)
    return p.suffix == ".py" or p.is_file()


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Compute safe worker count across low-spec CI/VPS machines and high-core workstations."""
    override = os.environ.get("LUMEN_PYTEST_WORKERS", "").strip()
    if override:
        try:
            n = int(override)
            return 0 if n <= 1 else max(2, min(n, 32))
        except ValueError:
            pass

    if _is_single_file_invocation(config):
        return 0

    cores = os.cpu_count() or 1
    if cores <= 1:
        return 0
    if cores == 2:
        cpu_cap = 2
    else:
        # `os.cpu_count()` reports logical hyperthreads (~2x physical cores); capping at 6
        # leaves physical-core headroom for concurrent FFmpeg child processes.
        cpu_cap = min(6, max(2, cores // 2))

    avail_mb = _detect_available_memory_mb()
    if avail_mb is not None:
        # Reserve 512 MiB OS headroom and 350 MiB per worker (Python + SQLite + FFmpeg child)
        mem_cap = max(0, (avail_mb - 512) // 350)
        workers = min(cpu_cap, mem_cap)
    else:
        workers = cpu_cap

    return 0 if workers <= 1 else workers


@event.listens_for(Engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    module_name = type(dbapi_connection).__module__
    if "sqlite" not in module_name.lower():
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.execute("PRAGMA temp_store=MEMORY")
    finally:
        cursor.close()


@pytest.fixture(autouse=True)
def _fast_scrypt_in_tests(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("production_scrypt") is None:
        monkeypatch.setattr(_security_mod, "_SCRYPT_N", 16)


@pytest.fixture(autouse=True)
def _reset_process_caches():
    set_cached_spec_version_id(None)
    set_audit_session_factory(None)
    clear_spec_version_existence_cache()
    yield
    set_cached_spec_version_id(None)
    set_audit_session_factory(None)
    clear_spec_version_existence_cache()
