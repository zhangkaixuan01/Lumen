"""Lightweight queue metadata for API event filtering and health probes."""

from typing import Any

JOB_DEADLINES = "timeline:job_deadlines"


def is_personal_timeline_job(state: dict[str, Any]) -> bool:
    return state.get("kind") == "bundle" or state.get("quality") == "proxy" or state.get("save_mode") == "export_only"
