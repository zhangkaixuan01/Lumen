"""Adapt optional provider hooks without reissuing an ambiguous generation."""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable
from typing import Any


def _options(
    method: Callable, progress: Callable, cancel: Callable, created: Callable | None = None, resume: str | None = None
) -> dict[str, Any]:
    options: dict[str, Any] = {"on_progress": progress}
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_kwargs or "cancel_check" in params:
        options["cancel_check"] = cancel
    if created is not None and (accepts_kwargs or "on_task_created" in params):
        options["on_task_created"] = created
    if resume:
        # **kwargs alone may silently discard the ID and create another paid job.
        field = params.get("resume_task_id")
        if field is None or field.kind not in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            raise ValueError("当前视频提供方无法继续查询原任务，为避免重复生成已停止")
        options["resume_task_id"] = resume
    return options


def image_call_options(method: Callable, progress: Callable, cancel: Callable) -> dict[str, Any]:
    return _options(method, progress, cancel)


def video_call_options(
    method: Callable, progress: Callable, cancel: Callable, created: Callable, resume: str | None
) -> dict[str, Any]:
    return _options(method, progress, cancel, created, resume)


def video_audit_duration(metadata: dict[str, Any], fallback: float | None) -> float | None:
    usage = metadata.get("usage") if isinstance(metadata.get("usage"), dict) else {}
    for raw in (
        usage.get("output_video_duration"),
        metadata.get("duration"),
        usage.get("video_duration"),
        usage.get("duration"),
        fallback,
    ):
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None
