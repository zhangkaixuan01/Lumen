"""Read-only service probe, run with python -m scripts.lumen_monitor from backend/."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from arq.constants import default_queue_name, in_progress_key_prefix
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import get_engine, get_session_factory
from app.models.canvas import CanvasSyncRequest
from app.models.task import AgentRun
from app.services.timeline_state import JOB_DEADLINES


async def queue_metrics():
    async with Redis.from_url(get_settings().redis_url, decode_responses=True) as redis:
        stats = await queue_snapshot(redis)
        return {k: stats[k] for k in ("overdue_jobs", "queue_wait_s")}


async def queue_snapshot(redis):
    now = time.time()
    running = []
    overdue = await redis.zcount(JOB_DEADLINES, "-inf", now - 90)
    jobs = await redis.zrangebyscore(default_queue_name, "-inf", now * 1000, start=0, num=256, withscores=True)
    if jobs:
        async with redis.pipeline(transaction=False) as pipeline:
            for jid, _ in jobs:
                pipeline.exists(in_progress_key_prefix + jid)
            running = await pipeline.execute()
        jobs = [job for job, busy in zip(jobs, running, strict=True) if not busy]
    return dict(
        queued_total=await redis.zcard(default_queue_name),
        running_sampled=sum(running),
        overdue_jobs=overdue,
        queue_wait_s=int(now - jobs[0][1] / 1000) if jobs else 0,
    )


async def db_metrics():
    now = datetime.now(UTC)
    async with get_session_factory()() as db:
        oldest = await db.scalar(select(func.min(CanvasSyncRequest.created_at)))
        failed = await db.scalar(
            select(func.count(AgentRun.id)).where(
                AgentRun.created_at >= now - timedelta(minutes=15), AgentRun.status == "failed"
            )
        )
        newly_failed = await db.scalar(
            select(func.count(AgentRun.id)).where(AgentRun.failed_at >= now - timedelta(minutes=15))
        )
    return dict(
        failures_observed_15m=newly_failed,
        sync_wait_s=max(0, int((now - oldest.replace(tzinfo=UTC)).total_seconds())) if oldest else 0,
        failed_runs_15m=failed,
    )


async def readiness(url, *, include_runtime=False):
    from app.core.runtime_identity import HEADER

    async with httpx.AsyncClient(timeout=7, trust_env=False) as client:
        res = await client.get(url or get_settings().local_ready_url)
        state = res.json()
        return {
            **({"runtime": res.headers.get(HEADER)} if include_runtime else {}),
            "ready": int(res.status_code == 200 and state.get("status") == "ok"),
            **{key: state.get(key) for key in ("redis", "worker", "database")},
        }


def local_metrics(root):
    usage = shutil.disk_usage(root)
    from scripts.lumen_backup import backups

    sets = backups(root)
    age = None
    if sets:
        manifest = json.loads((sets[0] / "manifest.json").read_text())
        age = int(time.time() - datetime.fromisoformat(manifest["created"]).timestamp())
    result = dict(disk_free_pct=round(usage.free * 100 / usage.total, 1), backup_age_s=age)
    info = Path("/proc/meminfo")
    if info.exists():
        fields = {line.split(":")[0]: int(line.split()[1]) for line in info.read_text().splitlines()}
        result["memory_free_pct"] = round(100 * fields["MemAvailable"] / fields["MemTotal"], 1)
    return result


def alarms(m):
    limits = {
        "queue_wait_s": 300,
        "sync_wait_s": 180,
        "overdue_jobs": 0,
        "failed_runs_15m": 4,
        "failures_observed_15m": 4,
    }
    issues = [k for k, limit in limits.items() if m.get(k, 0) > limit]
    if not m.get("ready"):
        issues.append("not_ready")
    if m.get("backup_age_s") is None or not 0 <= m["backup_age_s"] <= 36 * 3600:
        issues.append("backup_age_s")
    for k in ("disk_free_pct", "memory_free_pct"):
        if m.get(k, 100) < 10:
            issues.append(k)
    return issues


async def monitor(args):
    metrics = {}
    issues = []

    async def check(label, probe):
        try:
            async with asyncio.timeout(9):
                metrics.update(await probe)
        except Exception as exc:
            # Avoid emitting database connection strings or credentials in the journal.
            issues.append(label + "." + type(exc).__name__)

    await asyncio.gather(
        check("api", readiness(args.ready)),
        check("redis", queue_metrics()),
        check("database", db_metrics()),
        check("host", asyncio.to_thread(local_metrics, args.root)),
    )
    await get_engine().dispose()
    issues.extend(alarms(metrics))
    print(json.dumps(dict(metrics=metrics, alerts=issues)))
    return int(bool(issues))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/opt/lumen/backup/sets"))
    parser.add_argument("--ready", help="Ready endpoint. Defaults to the configured local API port.")
    raise SystemExit(asyncio.run(monitor(parser.parse_args())))
