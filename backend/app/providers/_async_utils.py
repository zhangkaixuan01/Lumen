"""Shared async polling, cancellation, boolean parsing, and loop-safe client retirement utilities."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.providers.base import ProgressCallback

logger = logging.getLogger(__name__)
_BG_CLIENT_CLOSE_TASKS: set[asyncio.Task[None]] = set()


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("false", "0", "no", "off", "none", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
        return bool(s)
    return bool(val)


async def _raise_if_cancelled(
    cancel_check: Callable[[], Awaitable[bool]] | None,
    message: str = "任务已手动停止，中止生成轮询",
) -> None:
    if cancel_check is not None and await cancel_check():
        from app.orchestration.direct_runner import ExecutionCancelledError

        raise ExecutionCancelledError(message)


async def _safe_progress(
    on_progress: ProgressCallback | None,
    progress: int,
    message: str,
) -> None:
    if on_progress is None:
        return
    try:
        await on_progress(progress, message)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if any(cls.__name__ == "ExecutionCancelledError" for cls in type(exc).__mro__):
            raise
        logger.debug("on_progress callback failed (%s%% %s): %s", progress, message, exc)


async def _sleep_with_cancel(
    delay_seconds: float,
    cancel_check: Callable[[], Awaitable[bool]] | None,
    message: str = "任务已手动停止，中止生成轮询",
) -> None:
    if delay_seconds <= 0:
        await _raise_if_cancelled(cancel_check, message)
        return
    if cancel_check is None or delay_seconds <= 1.0:
        await asyncio.sleep(delay_seconds)
        await _raise_if_cancelled(cancel_check, message)
        return
    remaining = delay_seconds
    while remaining > 0:
        step = min(1.0, remaining)
        await asyncio.sleep(step)
        remaining -= step
        await _raise_if_cancelled(cancel_check, message)


def _current_loop_id() -> int | None:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return None


async def _close_client_safely(*clients: Any) -> None:
    for cli in clients:
        if cli is None:
            continue
        if getattr(cli, "is_closed", False) is True:
            continue
        for mname in ("aclose", "close"):
            fn = getattr(cli, mname, None)
            if callable(fn):
                with contextlib.suppress(Exception):
                    res = fn()
                    if inspect.isawaitable(res):
                        await res
                break


def retire_replaced_client(*clients: Any, owner_loop_id: int | None = None) -> None:
    active = [c for c in clients if c is not None and getattr(c, "is_closed", False) is not True]
    if not active:
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is not None and not running_loop.is_closed():
        if owner_loop_id in (None, id(running_loop)):
            task = running_loop.create_task(_close_client_safely(*active))
            _BG_CLIENT_CLOSE_TASKS.add(task)
            task.add_done_callback(_BG_CLIENT_CLOSE_TASKS.discard)
        return
    for cli in active:
        fn = getattr(cli, "close", None)
        if callable(fn) and not inspect.iscoroutinefunction(fn):
            with contextlib.suppress(Exception):
                res = fn()
                if inspect.iscoroutine(res):
                    res.close()
