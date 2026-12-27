"""Redis 7 helpers: Canvas Redis Streams + Pub/Sub SSE Fan-Out Hub, ARQ pool, Locks, Checkpoints & Presence."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sys
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
from typing import Any

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.core.config import get_settings
from app.core.events import CanvasEvent

logger = logging.getLogger(__name__)


def _get_eval_redis_sandbox() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_redis_sandbox.get() if sb_mod is not None else None


def _get_eval_arq_sandbox() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_arq_sandbox.get() if sb_mod is not None else None


_redis: Redis | None = None
_redis_loop_id: int | None = None
_sse_redis: Redis | None = None
_sse_redis_loop_id: int | None = None
_arq_pool: ArqRedis | None = None
_arq_loop_id: int | None = None
_arq_lock: asyncio.Lock | None = None
_arq_lock_loop_id: int | None = None

_STREAM_CURSOR_RE = re.compile(r"^(?:\$|0-0|\d+-\d+)$")
PRESENCE_ACTIVE_TTL_SEC = 45.0

# Ephemeral streaming delta events routed via Pub/Sub only (no durable stream entry or SSE id:)
EPHEMERAL_DELTA_EVENT_TYPES: frozenset[str] = frozenset({"reception.thinking.delta", "reception.message.delta"})
DURABLE_CANVAS_STREAM_TTL_SEC = 86400  # 24h (BE-P1-13)
DELTA_CANVAS_STREAM_TTL_SEC = 300  # 5m (legacy cleanup constant)
DELTA_CANVAS_STREAM_MAXLEN = 300

# Bounded LRU tracker to avoid sending EXPIRE 20x/sec on hot stream keys
_EXPIRE_REFRESH_INTERVAL_SEC = 300.0
_EXPIRE_TRACKER_MAX_KEYS = 4096
_EXPIRE_REFRESH_TS: OrderedDict[str, float] = OrderedDict()

# Per-Redis-client cached Lua scripts for atomic 1-RTT XADD + conditional EXPIRE (with TTL<0 self-heal) + PUBLISH
_CANVAS_XADD_PUB_LUA = """
local id = redis.call(
    'XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*',
    'type', ARGV[3], 'canvas_id', ARGV[4], 'payload', ARGV[5]
)
local ttl = tonumber(ARGV[2])
if ttl and ttl > 0 and (ARGV[7] == '1' or redis.call('TTL', KEYS[1]) < 0) then
    redis.call('EXPIRE', KEYS[1], ttl)
end
local msg
if ARGV[6] == '1' then
    msg = '{"ephemeral":true,"payload":' .. ARGV[5] .. '}'
else
    msg = '{"id":"' .. id .. '","ephemeral":false,"payload":' .. ARGV[5] .. '}'
end
redis.call('PUBLISH', KEYS[2], msg)
return id
"""

_USER_NOTIF_XADD_PUB_LUA = """
local id = redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*', 'payload', ARGV[3])
local ttl = tonumber(ARGV[2])
if ttl and ttl > 0 and (ARGV[4] == '1' or redis.call('TTL', KEYS[1]) < 0) then
    redis.call('EXPIRE', KEYS[1], ttl)
end
local msg = '{"id":"' .. id .. '","ephemeral":false,"payload":' .. ARGV[3] .. '}'
redis.call('PUBLISH', KEYS[2], msg)
return id
"""

_REGISTERED_SCRIPTS: dict[tuple[int, str], Any] = {}

_LOCAL_USER_NOTIFICATION_FALLBACK: dict[str, list[tuple[str, dict[str, Any]]]] = {}
_LOCAL_USER_NOTIFICATION_SEQ = 0
_LOCAL_USER_NOTIFICATION_LAST_MS = 0
_LOCAL_USER_NOTIFICATION_WAITERS: dict[tuple[int | None, str], set[asyncio.Event]] = {}

_HUB_QUEUE_MAXSIZE = 256
_HUB_OVERFLOW_SENTINEL: dict[str, Any] = {"_overflow": True}
_HUB_DISCONNECTED_SENTINEL: dict[str, Any] = {"_hub_disconnected": True}
_HUB_RECONNECTED_SENTINEL: dict[str, Any] = {"_hub_reconnected": True}


def _current_loop_id() -> int | None:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return None


def _needs_expire_refresh(key: str, *, ttl_seconds: int) -> bool:
    """Return True if `key`'s TTL is due for refresh without mutating the LRU tracker."""
    now = time.monotonic()
    interval = min(_EXPIRE_REFRESH_INTERVAL_SEC, max(1.0, ttl_seconds / 2.0))
    last = _EXPIRE_REFRESH_TS.get(key)
    return last is None or (now - last) >= interval


def _mark_expire_refreshed(key: str) -> None:
    """Record a successful EXPIRE refresh in the bounded 4096-key LRU tracker."""
    _EXPIRE_REFRESH_TS[key] = time.monotonic()
    _EXPIRE_REFRESH_TS.move_to_end(key)
    while len(_EXPIRE_REFRESH_TS) > _EXPIRE_TRACKER_MAX_KEYS:
        _EXPIRE_REFRESH_TS.popitem(last=False)


def _get_registered_script(redis_client: Redis, name: str, source: str) -> Any:
    cache_key = (id(redis_client), name)
    script = _REGISTERED_SCRIPTS.get(cache_key)
    if script is None:
        script = redis_client.register_script(source)
        if len(_REGISTERED_SCRIPTS) > 64:
            _REGISTERED_SCRIPTS.clear()
        _REGISTERED_SCRIPTS[cache_key] = script
    return script


def _decode_str(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="ignore")
    return str(raw)


class _RedisPubSubFanOutHub:
    """Per-worker single-connection Redis Pub/Sub fan-out hub for SSE streams.

    Multiplexes all connected tabs in this worker process over 1 shared Redis Pub/Sub
    connection from `get_sse_redis()`, ref-counting channel subscriptions and fanning out
    parsed envelopes to bounded per-subscriber `asyncio.Queue(maxsize=256)` instances.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._subscribers: dict[str, set[asyncio.Queue[Any]]] = {}
        self._sub_ack: dict[str, asyncio.Event] = {}
        self._inflight_sub_acks: dict[str, int] = {}
        self._pending_reconnect_channels: set[str] = set()
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._pubsub: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._connected = False
        self._closed = False

    def _on_cleanup_task_done(self, task: asyncio.Task[Any]) -> None:
        self._cleanup_tasks.discard(task)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()

    async def _unsubscribe_shielded(self, channel: str, queue: asyncio.Queue[Any]) -> None:
        task = asyncio.create_task(self.unsubscribe(channel, queue))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._on_cleanup_task_done)
        await asyncio.shield(task)

    @staticmethod
    def _enqueue_control(q: asyncio.Queue[Any], sentinel: dict[str, Any]) -> None:
        try:
            q.put_nowait(sentinel)
        except asyncio.QueueFull:
            # Drain ENTIRE queue before inserting sentinel so high_water_id never
            # jumps past head-evicted durable events!
            while not q.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(sentinel)

    def _push_control(self, sentinel: dict[str, Any]) -> None:
        for queues in list(self._subscribers.values()):
            for q in list(queues):
                self._enqueue_control(q, sentinel)

    def _push_control_channel(self, channel: str, sentinel: dict[str, Any]) -> None:
        queues = self._subscribers.get(channel)
        if not queues:
            return
        for q in list(queues):
            self._enqueue_control(q, sentinel)

    def _fan_out_message(self, channel: str, raw_data: Any) -> None:
        queues = self._subscribers.get(channel)
        if not queues:
            return
        try:
            text = _decode_str(raw_data)
            envelope = json.loads(text)
            if not isinstance(envelope, dict):
                return
            payload = envelope.get("payload")
            if not isinstance(payload, dict):
                return
            is_ephemeral = bool(envelope.get("ephemeral", False))
            raw_id = envelope.get("id")
            ev_id = None if is_ephemeral else (str(raw_id) if raw_id else None)
        except Exception:
            return

        item = (ev_id, is_ephemeral, payload)
        for q in list(queues):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                if is_ephemeral:
                    # Drop ephemeral deltas/presence on slow consumer rather than breaking durable cursor
                    continue
                # Durable event overflow: drain ENTIRE queue before pushing single overflow sentinel
                # so consumer runs XRANGE catch-up without skipping head-evicted durable events!
                while not q.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(_HUB_OVERFLOW_SENTINEL)

    async def subscribe(self, channel: str) -> tuple[asyncio.Queue[Any] | None, bool]:
        """Register a subscriber queue on `channel`. Returns `(queue, connected)`.

        When Redis is unreachable or disconnected, cleans up the queue and returns `(None, False)`.
        """
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=_HUB_QUEUE_MAXSIZE)
        ack_to_wait: asyncio.Event | None = None
        ps_to_close: list[Any] = []
        tasks_to_stop: list[asyncio.Task[None]] = []
        registered = False

        def _rollback_queue_unlocked() -> None:
            nonlocal registered
            registered = False
            bucket = self._subscribers.get(channel)
            if bucket is not None:
                bucket.discard(queue)
                if not bucket:
                    self._subscribers.pop(channel, None)
                    prev_ack = self._sub_ack.pop(channel, None)
                    if prev_ack is not None:
                        prev_ack.set()
                    self._pending_reconnect_channels.discard(channel)

        def _reset_sub_acks_unlocked(channels: Sequence[str]) -> None:
            for ch in channels:
                prev_ack = self._sub_ack.get(ch)
                if prev_ack is not None:
                    prev_ack.set()
                self._sub_ack[ch] = asyncio.Event()

        def _wake_all_sub_acks_unlocked() -> None:
            for ack in list(self._sub_ack.values()):
                ack.set()

        def _spawn_cleanup_detached() -> asyncio.Task[None] | None:
            pending_tasks = list(tasks_to_stop)
            tasks_to_stop.clear()
            pending_ps = list(ps_to_close)
            ps_to_close.clear()
            if not pending_tasks and not pending_ps:
                return None
            for task in pending_tasks:
                if not task.done():
                    task.cancel()

            async def _run_cleanup() -> None:
                for task in pending_tasks:
                    if not task.done():
                        task.cancel()
                try:
                    for task in pending_tasks:
                        try:
                            await task
                        except asyncio.CancelledError:
                            cur = asyncio.current_task()
                            if cur is not None and cur.cancelling() > 0:
                                raise
                        except Exception:
                            pass
                finally:
                    for ps_item in pending_ps:
                        with contextlib.suppress(Exception):
                            await ps_item.aclose()

            cleanup_task = asyncio.create_task(_run_cleanup())
            self._cleanup_tasks.add(cleanup_task)
            cleanup_task.add_done_callback(self._on_cleanup_task_done)
            return cleanup_task

        try:
            async with self._lock:
                self._closed = False
                is_new_channel = channel not in self._subscribers
                self._subscribers.setdefault(channel, set()).add(queue)
                registered = True
                try:
                    if is_new_channel:
                        ack_to_wait = asyncio.Event()
                        self._sub_ack[channel] = ack_to_wait
                    else:
                        existing_ack = self._sub_ack.get(channel)
                        if existing_ack is not None and not existing_ack.is_set():
                            ack_to_wait = existing_ack

                    if self._pubsub is None or self._reader_task is None or self._reader_task.done():
                        old_task = self._reader_task
                        old_ps = self._pubsub
                        self._reader_task = None
                        self._pubsub = None
                        self._connected = False
                        self._inflight_sub_acks.clear()
                        if old_task is not None:
                            if not old_task.done():
                                old_task.cancel()
                            tasks_to_stop.append(old_task)
                        if old_ps is not None:
                            ps_to_close.append(old_ps)
                        try:
                            ps = get_sse_redis().pubsub(ignore_subscribe_messages=False)
                            channels_to_sub = list(self._subscribers.keys())
                            try:
                                async with self._write_lock:
                                    await asyncio.wait_for(ps.subscribe(*channels_to_sub), timeout=5.0)
                            except BaseException:
                                ps_to_close.append(ps)
                                raise
                            _reset_sub_acks_unlocked(channels_to_sub)
                            self._inflight_sub_acks = {ch: 1 for ch in channels_to_sub}
                            ack_to_wait = self._sub_ack[channel]
                            for ch in channels_to_sub:
                                if ch != channel or not is_new_channel:
                                    self._pending_reconnect_channels.add(ch)
                            self._pubsub = ps
                            self._connected = True
                            self._reader_task = asyncio.create_task(
                                self._reader_loop(), name=f"lumen-sse-hub-{self.name}"
                            )
                        except Exception:
                            _rollback_queue_unlocked()
                            self._connected = False
                            self._inflight_sub_acks.clear()
                            _wake_all_sub_acks_unlocked()
                            if self._subscribers:
                                if old_ps is not None:
                                    self._push_control(_HUB_DISCONNECTED_SENTINEL)
                                if not self._closed and (self._reader_task is None or self._reader_task.done()):
                                    self._reader_task = asyncio.create_task(
                                        self._reader_loop(), name=f"lumen-sse-hub-{self.name}"
                                    )
                    elif is_new_channel:
                        async with self._write_lock:
                            try:
                                self._inflight_sub_acks[channel] = self._inflight_sub_acks.get(channel, 0) + 1
                                await asyncio.wait_for(self._pubsub.subscribe(channel), timeout=5.0)
                            except BaseException as exc:
                                _rollback_queue_unlocked()
                                broken_ps = self._pubsub
                                self._pubsub = None
                                self._connected = False
                                self._inflight_sub_acks.clear()
                                if broken_ps is not None:
                                    ps_to_close.append(broken_ps)
                                _wake_all_sub_acks_unlocked()
                                old_task = self._reader_task
                                self._reader_task = None
                                if old_task is not None:
                                    if not old_task.done():
                                        old_task.cancel()
                                    tasks_to_stop.append(old_task)
                                if self._subscribers:
                                    self._push_control(_HUB_DISCONNECTED_SENTINEL)
                                    if not self._closed:
                                        self._reader_task = asyncio.create_task(
                                            self._reader_loop(), name=f"lumen-sse-hub-{self.name}"
                                        )
                                if not isinstance(exc, Exception):
                                    raise
                except BaseException:
                    _rollback_queue_unlocked()
                    if self._pubsub is None:
                        self._connected = False
                        self._inflight_sub_acks.clear()
                        _wake_all_sub_acks_unlocked()
                    if (
                        self._subscribers
                        and not self._closed
                        and (self._reader_task is None or self._reader_task.done())
                    ):
                        self._reader_task = asyncio.create_task(self._reader_loop(), name=f"lumen-sse-hub-{self.name}")
                    raise
        except BaseException:
            _spawn_cleanup_detached()
            raise

        cleanup_task = _spawn_cleanup_detached()
        if cleanup_task is not None:
            try:
                await asyncio.shield(cleanup_task)
            except BaseException:
                if registered:
                    registered = False
                    await self._unsubscribe_shielded(channel, queue)
                raise

        if not registered:
            return None, False

        if ack_to_wait is not None:
            try:
                await asyncio.wait_for(ack_to_wait.wait(), timeout=2.0)
            except TimeoutError:
                registered = False
                await self._unsubscribe_shielded(channel, queue)
                return None, False
            except BaseException:
                registered = False
                await self._unsubscribe_shielded(channel, queue)
                raise

        if not self._connected:
            registered = False
            await self._unsubscribe_shielded(channel, queue)
            return None, False

        return queue, True

    async def unsubscribe(self, channel: str, queue: asyncio.Queue[Any]) -> None:
        task_to_stop: asyncio.Task[None] | None = None
        ps_to_close: Any = None
        async with self._lock:
            bucket = self._subscribers.get(channel)
            if bucket is not None:
                bucket.discard(queue)
                if not bucket:
                    self._subscribers.pop(channel, None)
                    prev_ack = self._sub_ack.pop(channel, None)
                    if prev_ack is not None:
                        prev_ack.set()
                    self._pending_reconnect_channels.discard(channel)
                    if self._pubsub is not None:
                        with contextlib.suppress(Exception):
                            async with self._write_lock:
                                await asyncio.wait_for(self._pubsub.unsubscribe(channel), timeout=5.0)
            if not self._subscribers:
                task_to_stop = self._reader_task
                ps_to_close = self._pubsub
                self._reader_task = None
                self._pubsub = None
                self._connected = False
                self._pending_reconnect_channels.clear()
                self._inflight_sub_acks.clear()

        try:
            if task_to_stop is not None:
                task_to_stop.cancel()
                cur = asyncio.current_task()
                try:
                    await task_to_stop
                except asyncio.CancelledError:
                    if cur is not None and cur.cancelling() > 0:
                        raise
                except Exception:
                    pass
        finally:
            if ps_to_close is not None:
                with contextlib.suppress(Exception):
                    await ps_to_close.aclose()

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            self._subscribers.clear()
            for ack in list(self._sub_ack.values()):
                ack.set()
            self._sub_ack.clear()
            self._pending_reconnect_channels.clear()
            self._inflight_sub_acks.clear()
            task_to_stop = self._reader_task
            ps_to_close = self._pubsub
            self._reader_task = None
            self._pubsub = None
            self._connected = False

        if task_to_stop is not None:
            task_to_stop.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task_to_stop
        if ps_to_close is not None:
            with contextlib.suppress(Exception):
                await ps_to_close.aclose()
        if self._cleanup_tasks:
            pending_cleanup = list(self._cleanup_tasks)
            with contextlib.suppress(Exception):
                await asyncio.gather(*pending_cleanup, return_exceptions=True)

    async def _reader_loop(self) -> None:
        backoff_sec = 1.0
        last_activity = time.monotonic()
        ping_sent_at: float | None = None
        cur_task = asyncio.current_task()
        try:
            while not self._closed:
                if self._reader_task is not cur_task:
                    break
                if not self._subscribers:
                    break
                ps = self._pubsub
                if ps is None:
                    await asyncio.sleep(backoff_sec)
                    backoff_sec = min(5.0, backoff_sec * 2.0)
                    if self._closed or not self._subscribers or self._reader_task is not cur_task:
                        break
                    new_ps = None
                    stale_new_ps = None
                    try:
                        new_ps = get_sse_redis().pubsub(ignore_subscribe_messages=False)
                        should_break = False
                        async with self._lock:
                            if self._reader_task is not cur_task or self._pubsub is not None:
                                stale_new_ps = new_ps
                                should_break = True
                            else:
                                channels = list(self._subscribers.keys())
                                if not channels:
                                    stale_new_ps = new_ps
                                    should_break = True
                                else:
                                    async with self._write_lock:
                                        await asyncio.wait_for(new_ps.subscribe(*channels), timeout=5.0)
                                    for ch in channels:
                                        prev_ack = self._sub_ack.get(ch)
                                        if prev_ack is not None:
                                            prev_ack.set()
                                        self._sub_ack[ch] = asyncio.Event()
                                    self._inflight_sub_acks = {ch: 1 for ch in channels}
                                    self._pending_reconnect_channels.update(channels)
                                    self._pubsub = new_ps
                                    self._connected = True
                        if stale_new_ps is not None:
                            with contextlib.suppress(Exception):
                                await stale_new_ps.aclose()
                        if should_break:
                            break
                        backoff_sec = 1.0
                        last_activity = time.monotonic()
                        ping_sent_at = None
                        ps = new_ps
                    except asyncio.CancelledError:
                        if new_ps is not None and self._pubsub is not new_ps:
                            with contextlib.suppress(Exception):
                                await new_ps.aclose()
                        raise
                    except Exception:
                        if new_ps is not None and self._pubsub is not new_ps:
                            with contextlib.suppress(Exception):
                                await new_ps.aclose()
                        if self._reader_task is cur_task and self._pubsub is None:
                            self._connected = False
                        continue

                try:
                    msg = await ps.get_message(ignore_subscribe_messages=False, timeout=5.0)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("SSE Pub/Sub hub (%s) read error, reconnecting: %s", self.name, exc)
                    async with self._lock:
                        was_active = self._pubsub is ps and self._reader_task is cur_task
                        if was_active:
                            self._pubsub = None
                            self._connected = False
                            self._inflight_sub_acks.clear()
                            for ack in list(self._sub_ack.values()):
                                ack.set()
                    ping_sent_at = None
                    if was_active:
                        with contextlib.suppress(Exception):
                            await ps.aclose()
                        self._push_control(_HUB_DISCONNECTED_SENTINEL)
                    continue

                if self._pubsub is not ps or self._reader_task is not cur_task:
                    break

                if msg is None:
                    now = time.monotonic()
                    if ping_sent_at is not None:
                        if (now - ping_sent_at) > 10.0:
                            logger.debug(
                                "SSE Pub/Sub hub (%s) PING timeout (>10s), forcing reconnect",
                                self.name,
                            )
                            async with self._lock:
                                was_active = self._pubsub is ps and self._reader_task is cur_task
                                if was_active:
                                    self._pubsub = None
                                    self._connected = False
                                    self._inflight_sub_acks.clear()
                                    for ack in list(self._sub_ack.values()):
                                        ack.set()
                            ping_sent_at = None
                            if was_active:
                                with contextlib.suppress(Exception):
                                    await ps.aclose()
                                self._push_control(_HUB_DISCONNECTED_SENTINEL)
                    elif (now - last_activity) >= 25.0:
                        try:
                            async with self._write_lock:
                                await asyncio.wait_for(ps.ping(), timeout=5.0)
                            ping_sent_at = time.monotonic()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            async with self._lock:
                                was_active = self._pubsub is ps and self._reader_task is cur_task
                                if was_active:
                                    self._pubsub = None
                                    self._connected = False
                                    self._inflight_sub_acks.clear()
                                    for ack in list(self._sub_ack.values()):
                                        ack.set()
                            ping_sent_at = None
                            if was_active:
                                with contextlib.suppress(Exception):
                                    await ps.aclose()
                                self._push_control(_HUB_DISCONNECTED_SENTINEL)
                    continue

                last_activity = time.monotonic()
                ping_sent_at = None
                mtype = msg.get("type")
                if mtype == "message":
                    ch = _decode_str(msg.get("channel", ""))
                    self._fan_out_message(ch, msg.get("data"))
                elif mtype == "subscribe":
                    ch = _decode_str(msg.get("channel", ""))
                    rem = self._inflight_sub_acks.get(ch, 0) - 1
                    if rem > 0:
                        self._inflight_sub_acks[ch] = rem
                    else:
                        self._inflight_sub_acks.pop(ch, None)
                        ack = self._sub_ack.get(ch)
                        if ack is not None:
                            ack.set()
                        if ch in self._pending_reconnect_channels:
                            self._pending_reconnect_channels.discard(ch)
                            self._push_control_channel(ch, _HUB_RECONNECTED_SENTINEL)
                elif mtype == "pong":
                    pass
        except asyncio.CancelledError:
            raise
        finally:
            if self._reader_task is cur_task:
                ps_final = self._pubsub
                self._pubsub = None
                self._reader_task = None
                self._connected = False
                self._inflight_sub_acks.clear()
                for ack in list(self._sub_ack.values()):
                    ack.set()
                if ps_final is not None:
                    with contextlib.suppress(Exception):
                        await ps_final.aclose()


_canvas_hub: _RedisPubSubFanOutHub | None = None
_canvas_hub_loop_id: int | None = None
_user_notif_hub: _RedisPubSubFanOutHub | None = None
_user_notif_hub_loop_id: int | None = None


def _get_canvas_hub() -> _RedisPubSubFanOutHub:
    global _canvas_hub, _canvas_hub_loop_id
    loop_id = _current_loop_id()
    if _canvas_hub is None or (
        _canvas_hub_loop_id is not None and loop_id is not None and _canvas_hub_loop_id != loop_id
    ):
        _canvas_hub = _RedisPubSubFanOutHub("canvas")
        _canvas_hub_loop_id = loop_id
    return _canvas_hub


def _get_user_notif_hub() -> _RedisPubSubFanOutHub:
    global _user_notif_hub, _user_notif_hub_loop_id
    loop_id = _current_loop_id()
    if _user_notif_hub is None or (
        _user_notif_hub_loop_id is not None and loop_id is not None and _user_notif_hub_loop_id != loop_id
    ):
        _user_notif_hub = _RedisPubSubFanOutHub("user_notif")
        _user_notif_hub_loop_id = loop_id
    return _user_notif_hub


def user_notification_stream_key(user_id: str) -> str:
    return f"lumen:user_notifications:{user_id}"


def user_notification_pubsub_channel(user_id: str) -> str:
    return f"lumen:pubsub:user_notifications:{user_id}"


def get_latest_local_user_notification_cursor(user_id: str) -> str:
    items = _LOCAL_USER_NOTIFICATION_FALLBACK.get(user_id)
    if items:
        return items[-1][0]
    return "0-0"


def _parse_stream_id_tuple(raw: str) -> tuple[int, int] | None:
    parts = (raw or "").strip().split("-", 1)
    if len(parts) != 2:
        return None
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError:
        return None


def read_local_user_notifications_after(
    user_id: str,
    after_id: str,
) -> list[tuple[str, dict[str, Any]]]:
    items = list(_LOCAL_USER_NOTIFICATION_FALLBACK.get(user_id) or [])
    if not items:
        return []
    if not after_id or after_id == "0-0":
        return items
    after_tuple = _parse_stream_id_tuple(after_id)
    if after_tuple is not None:
        out: list[tuple[str, dict[str, Any]]] = []
        for eid, payload in items:
            eid_tuple = _parse_stream_id_tuple(eid)
            if eid_tuple is not None and eid_tuple > after_tuple:
                out.append((eid, payload))
        return out
    for idx, (eid, _) in enumerate(items):
        if eid == after_id:
            return items[idx + 1 :]
    return []


async def wait_for_local_user_notification(user_id: str, timeout_sec: float = 15.0) -> bool:
    loop_id = _current_loop_id()
    key = (loop_id, user_id)
    ev = asyncio.Event()
    waiters = _LOCAL_USER_NOTIFICATION_WAITERS.setdefault(key, set())
    waiters.add(ev)
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout_sec)
        return True
    except TimeoutError:
        return False
    finally:
        waiters.discard(ev)
        if not waiters:
            _LOCAL_USER_NOTIFICATION_WAITERS.pop(key, None)


async def publish_user_notification_event(user_id: str, payload: dict[str, Any]) -> None:
    """Publish a real-time user notification event to Redis Stream + Pub/Sub + in-process fallback."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        if not user_id:
            return
        event_copy = dict(payload)
        payload_json = json.dumps(event_copy, ensure_ascii=False)
        sb.user_notifications.append({"user_id": user_id, "payload": event_copy})
        skey = user_notification_stream_key(user_id)
        eid = await sb.xadd(
            skey,
            {"payload": payload_json},
            maxlen=100,
            approximate=True,
        )
        await sb.expire(skey, 86400)
        await sb.publish(
            user_notification_pubsub_channel(user_id),
            f'{{"id":"{eid}","ephemeral":false,"payload":{payload_json}}}',
        )
        return

    global _LOCAL_USER_NOTIFICATION_SEQ, _LOCAL_USER_NOTIFICATION_LAST_MS
    if not user_id:
        return

    now_ms = int(time.time() * 1000)
    if now_ms < _LOCAL_USER_NOTIFICATION_LAST_MS:
        now_ms = _LOCAL_USER_NOTIFICATION_LAST_MS
    else:
        _LOCAL_USER_NOTIFICATION_LAST_MS = now_ms
    _LOCAL_USER_NOTIFICATION_SEQ += 1
    local_id = f"{now_ms}-{_LOCAL_USER_NOTIFICATION_SEQ}"
    event_copy = dict(payload)

    bucket = _LOCAL_USER_NOTIFICATION_FALLBACK.setdefault(user_id, [])
    bucket.append((local_id, event_copy))
    if len(bucket) > 50:
        del bucket[:-50]
    if len(_LOCAL_USER_NOTIFICATION_FALLBACK) > 512:
        oldest_uid = next(iter(_LOCAL_USER_NOTIFICATION_FALLBACK))
        if oldest_uid != user_id:
            _LOCAL_USER_NOTIFICATION_FALLBACK.pop(oldest_uid, None)

    loop_id = _current_loop_id()
    for waiter in list(_LOCAL_USER_NOTIFICATION_WAITERS.get((loop_id, user_id), ())):
        waiter.set()

    try:
        redis = get_redis()
        skey = user_notification_stream_key(user_id)
        channel = user_notification_pubsub_channel(user_id)
        payload_json = json.dumps(event_copy, ensure_ascii=False)
        eff_ttl = 86400
        needs_refresh = _needs_expire_refresh(skey, ttl_seconds=eff_ttl)
        try:
            script = _get_registered_script(redis, "user_notif_xadd_pub", _USER_NOTIF_XADD_PUB_LUA)
            await script(
                keys=[skey, channel],
                args=[100, eff_ttl, payload_json, "1" if needs_refresh else "0"],
            )
            if needs_refresh:
                _mark_expire_refreshed(skey)
        except (ResponseError, AttributeError):
            pipe = redis.pipeline(transaction=False)
            pipe.xadd(skey, {"payload": payload_json}, maxlen=100, approximate=True)
            pipe.expire(skey, eff_ttl)
            res = await pipe.execute()
            _mark_expire_refreshed(skey)
            redis_id = res[0] if res else None
            if redis_id:
                rid_tmp = _decode_str(redis_id)
                await redis.publish(
                    channel,
                    f'{{"id":"{rid_tmp}","ephemeral":false,"payload":{payload_json}}}',
                )
    except Exception:
        pass


async def _xrange_catchup(
    stream_key: str,
    after_id: str,
    *,
    count: int = 500,
    max_replay: int = 5000,
    until_id: str = "+",
) -> list[tuple[str, dict[str, Any]]]:
    """Run paginated non-blocking XRANGE catch-up strictly after `after_id`."""
    page_size = max(1, int(count))
    eff_max_replay = max(1, int(max_replay))
    cursor = after_id if (after_id and after_id != "$") else ""
    out: list[tuple[str, dict[str, Any]]] = []
    fetched_total = 0
    redis = get_redis()

    while fetched_total < eff_max_replay:
        req_count = min(page_size, eff_max_replay - fetched_total)
        min_bound = f"({cursor}" if cursor else "-"
        entries = await redis.xrange(stream_key, min=min_bound, max=until_id, count=req_count)
        if not entries:
            break
        batch_len = len(entries)
        fetched_total += batch_len
        last_eid = ""
        for entry_id, fields in entries:
            eid = _decode_str(entry_id)
            last_eid = eid
            raw = fields.get("payload", "{}") if isinstance(fields, dict) else "{}"
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    out.append((eid, parsed))
            except Exception:
                continue
        if batch_len < req_count or not last_eid or last_eid == cursor:
            break
        cursor = last_eid
    return out


async def stream_user_notifications(
    user_id: str,
    last_event_id: str = "$",
    block_ms: int = 15_000,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Yield `(event_id, parsed_payload)` tuples via shared Pub/Sub Fan-Out Hub + XRANGE catch-up + local fallback."""
    stream_key = user_notification_stream_key(user_id)
    channel = user_notification_pubsub_channel(user_id)
    req_cursor = normalize_stream_cursor(last_event_id)
    wait_timeout = max(0.05, block_ms / 1000.0)
    local_cursor = get_latest_local_user_notification_cursor(user_id) if req_cursor == "$" else req_cursor

    # Eval sandbox lightweight path (no real Redis Pub/Sub connection)
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        cursor = req_cursor
        if cursor == "$":
            entries = await sb.xrevrange(stream_key, count=1)
            cursor = str(entries[0][0]) if entries else "0-0"
        while True:
            records = await sb.xread({stream_key: cursor}, count=20, block=block_ms)
            if not records:
                yield ("", {"type": "keepalive"})
                continue
            for _, entries in records:
                for entry_id, fields in entries:
                    cursor = str(entry_id)
                    raw = fields.get("payload", "{}")
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            yield (cursor, parsed)
                    except Exception:
                        continue

    connect_ts_ms = int(time.time() * 1000)
    hub = _get_user_notif_hub()
    queue: asyncio.Queue[Any] | None = None
    redis_available = False
    redis_retry_after = 0.0
    high_water_id = "0-0" if req_cursor == "$" else req_cursor
    high_water_tuple = _parse_stream_id_tuple(high_water_id)
    redis_cursor_initialized = req_cursor != "$"

    async def _attach_hub_and_catchup() -> list[tuple[str, dict[str, Any]]]:
        nonlocal queue, redis_available, redis_retry_after
        nonlocal high_water_id, high_water_tuple, redis_cursor_initialized, local_cursor
        # Capture baseline stream head BEFORE subscribing when starting from '$'
        if not redis_cursor_initialized:
            try:
                entries = await get_redis().xrevrange(stream_key, count=1)
                high_water_id = _decode_str(entries[0][0]) if entries else "0-0"
                high_water_tuple = _parse_stream_id_tuple(high_water_id)
                redis_cursor_initialized = True
            except Exception:
                # Anchor at connect_ts_ms so events published after connection time
                # are replayed when Redis recovers instead of being skipped by a late xrevrange.
                high_water_id = f"{connect_ts_ms}-0"
                high_water_tuple = _parse_stream_id_tuple(high_water_id)
                redis_cursor_initialized = True
                redis_available = False
                redis_retry_after = time.monotonic() + 30.0
                return []

        q, ok = await hub.subscribe(channel)
        if not ok or q is None:
            if q is not None:
                await hub._unsubscribe_shielded(channel, q)
            redis_available = False
            redis_retry_after = time.monotonic() + 30.0
            return []

        queue = q
        try:
            caught_up = await _xrange_catchup(stream_key, high_water_id, count=100, max_replay=500)
        except Exception:
            queue = None
            redis_available = False
            redis_retry_after = time.monotonic() + 5.0
            await hub._unsubscribe_shielded(channel, q)
            return []

        redis_available = True
        local_cursor = get_latest_local_user_notification_cursor(user_id)

        out: list[tuple[str, dict[str, Any]]] = []
        for eid, parsed in caught_up:
            eid_tuple = _parse_stream_id_tuple(eid)
            if eid_tuple is not None and high_water_tuple is not None and eid_tuple <= high_water_tuple:
                continue
            high_water_id = eid
            if eid_tuple is not None:
                high_water_tuple = eid_tuple
            out.append((eid, parsed))
        return out

    try:
        initial_events = await _attach_hub_and_catchup()
        for eid, parsed in initial_events:
            yield (eid, parsed)

        while True:
            if not redis_available:
                if time.monotonic() >= redis_retry_after:
                    recovered = await _attach_hub_and_catchup()
                    for eid, parsed in recovered:
                        yield (eid, parsed)
                    if redis_available:
                        continue
                pending_local = read_local_user_notifications_after(user_id, local_cursor)
                if not pending_local:
                    await wait_for_local_user_notification(user_id, timeout_sec=wait_timeout)
                    pending_local = read_local_user_notifications_after(user_id, local_cursor)
                if not pending_local:
                    yield ("", {"type": "keepalive"})
                    continue
                for lid, pl in pending_local:
                    local_cursor = lid
                    yield (lid, dict(pl))
                continue

            assert queue is not None
            try:
                item = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
            except TimeoutError:
                yield ("", {"type": "keepalive"})
                continue

            if item is _HUB_DISCONNECTED_SENTINEL:
                # Detach briefly and fall back to local notifications until Redis recovers
                old_q = queue
                queue = None
                redis_available = False
                redis_retry_after = time.monotonic() + 5.0
                await hub._unsubscribe_shielded(channel, old_q)
                yield ("", {"type": "keepalive"})
                continue

            if item is _HUB_OVERFLOW_SENTINEL or item is _HUB_RECONNECTED_SENTINEL:
                try:
                    caught_up = await _xrange_catchup(stream_key, high_water_id, count=100, max_replay=500)
                except Exception:
                    old_q = queue
                    queue = None
                    redis_available = False
                    redis_retry_after = time.monotonic() + 5.0
                    await hub._unsubscribe_shielded(channel, old_q)
                    yield ("", {"type": "keepalive"})
                    continue
                for eid, parsed in caught_up:
                    eid_tuple = _parse_stream_id_tuple(eid)
                    if eid_tuple is not None and high_water_tuple is not None and eid_tuple <= high_water_tuple:
                        continue
                    high_water_id = eid
                    if eid_tuple is not None:
                        high_water_tuple = eid_tuple
                    local_cursor = get_latest_local_user_notification_cursor(user_id)
                    yield (eid, parsed)
                continue

            ev_id, is_ephemeral, parsed = item
            if is_ephemeral:
                # E.g. immediate auth.revoked signal — never advance durable notification cursor
                yield ("", parsed)
                continue
            if ev_id:
                ev_tuple = _parse_stream_id_tuple(ev_id)
                if ev_tuple is not None and high_water_tuple is not None and ev_tuple <= high_water_tuple:
                    continue
                high_water_id = ev_id
                if ev_tuple is not None:
                    high_water_tuple = ev_tuple
            local_cursor = get_latest_local_user_notification_cursor(user_id)
            yield (ev_id or "", parsed)
    finally:
        if queue is not None:
            await hub._unsubscribe_shielded(channel, queue)


def get_redis() -> Redis:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return sb  # type: ignore[return-value]
    global _redis, _redis_loop_id
    loop_id = _current_loop_id()
    if _redis is None or (_redis_loop_id is not None and loop_id is not None and _redis_loop_id != loop_id):
        settings = get_settings()
        _redis = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=5.0,
            socket_keepalive=True,
            health_check_interval=30,
            max_connections=200,
        )
        _redis_loop_id = loop_id
    return _redis


def get_sse_redis() -> Redis:
    """Dedicated Redis pool for SSE Pub/Sub so long-lived subscribers never starve API/lock commands."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return sb  # type: ignore[return-value]
    global _sse_redis, _sse_redis_loop_id
    loop_id = _current_loop_id()
    if _sse_redis is None or (_sse_redis_loop_id is not None and loop_id is not None and _sse_redis_loop_id != loop_id):
        settings = get_settings()
        # health_check_interval=0 so hub explicitly serializes PING with SUBSCRIBE/UNSUBSCRIBE
        _sse_redis = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=10.0,
            socket_keepalive=True,
            health_check_interval=0,
            max_connections=64,
        )
        _sse_redis_loop_id = loop_id
    return _sse_redis


async def close_redis() -> None:
    global _redis, _redis_loop_id, _sse_redis, _sse_redis_loop_id
    global _arq_pool, _arq_loop_id
    global _canvas_hub, _canvas_hub_loop_id, _user_notif_hub, _user_notif_hub_loop_id

    c_hub, u_hub = _canvas_hub, _user_notif_hub
    r, sr, p = _redis, _sse_redis, _arq_pool

    _canvas_hub = None
    _canvas_hub_loop_id = None
    _user_notif_hub = None
    _user_notif_hub_loop_id = None
    _redis = None
    _redis_loop_id = None
    _sse_redis = None
    _sse_redis_loop_id = None
    _arq_pool = None
    _arq_loop_id = None
    _EXPIRE_REFRESH_TS.clear()
    _REGISTERED_SCRIPTS.clear()

    for hub in (c_hub, u_hub):
        if hub is not None:
            with contextlib.suppress(Exception):
                await hub.aclose()
    for client in (sr, r, p):
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()


async def get_arq_pool() -> ArqRedis:
    """Loop-aware singleton ARQ pool protected against concurrent cold-start initialization."""
    fake_arq = _get_eval_arq_sandbox()
    if fake_arq is not None:
        return fake_arq  # type: ignore[return-value]
    global _arq_pool, _arq_loop_id, _arq_lock, _arq_lock_loop_id
    loop_id = _current_loop_id()
    if _arq_pool is not None and (_arq_loop_id == loop_id or loop_id is None):
        return _arq_pool
    if _arq_lock is None or _arq_lock_loop_id != loop_id:
        _arq_lock = asyncio.Lock()
        _arq_lock_loop_id = loop_id
    async with _arq_lock:
        if _arq_pool is None or (_arq_loop_id != loop_id and loop_id is not None):
            r_settings = RedisSettings.from_dsn(get_settings().redis_url)
            r_settings.conn_timeout = 2
            r_settings.conn_retries = 1
            _arq_pool = await create_pool(r_settings)
            _arq_loop_id = loop_id
        return _arq_pool


async def is_arq_worker_healthy() -> bool:
    """Return True if an ARQ worker has refreshed `lumen:arq:health` recently."""
    try:
        return bool(await get_redis().exists("lumen:arq:health"))
    except Exception:
        return False


def canvas_stream_key(canvas_id: str) -> str:
    return f"lumen:stream:canvas:{canvas_id}"


def canvas_delta_stream_key(canvas_id: str) -> str:
    return f"lumen:stream:canvas_delta:{canvas_id}"


def canvas_pubsub_channel(canvas_id: str) -> str:
    return f"lumen:pubsub:canvas:{canvas_id}"


def node_lock_key(node_id: str) -> str:
    return f"lumen:lock:node:{node_id}"


def run_cancel_key(run_id: str) -> str:
    return f"lumen:cancel:run:{run_id}"


def task_cancel_key(task_id: str) -> str:
    return f"lumen:task_cancel:{task_id}"


def run_lease_key(run_id: str) -> str:
    return f"lumen:lease:run:{run_id}"


def presence_auth_cache_key(user_id: str, canvas_id: str) -> str:
    return f"lumen:presence_auth:{user_id}:{canvas_id}"


def user_revocation_key(user_id: str) -> str:
    return f"lumen:auth_revoked:{user_id}"


def canvas_revoked_key(canvas_id: str) -> str:
    return f"lumen:canvas_revoked:{canvas_id}"


def run_messages_checkpoint_key(
    run_id: str,
    *,
    epoch: int | None = None,
    token: str | None = None,
) -> str:
    clean_token = str(token).strip() if token else ""
    if clean_token:
        if epoch is not None:
            return f"lumen:run_msgs:{run_id}:ep{int(epoch)}:t{clean_token}"
        return f"lumen:run_msgs:{run_id}:t{clean_token}"
    if epoch is not None:
        return f"lumen:run_msgs:{run_id}:ep{int(epoch)}"
    return f"lumen:run_msgs:{run_id}"


def normalize_stream_cursor(raw_cursor: str | None) -> str:
    cleaned = (raw_cursor or "").strip()
    if _STREAM_CURSOR_RE.fullmatch(cleaned):
        return cleaned
    return "$"


async def set_run_cancelled(run_id: str, ttl_seconds: int = 3600) -> None:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.set(run_cancel_key(run_id), "1", ex=ttl_seconds)
        return
    redis = get_redis()
    await redis.set(run_cancel_key(run_id), "1", ex=ttl_seconds)


async def clear_run_cancelled(run_id: str) -> None:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.delete(run_cancel_key(run_id))
        return
    try:
        await get_redis().delete(run_cancel_key(run_id))
    except Exception:
        pass


async def is_run_cancelled(
    run_id: str,
    *,
    default_on_error: bool = False,
    raise_on_error: bool = False,
) -> bool:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return (await sb.get(run_cancel_key(run_id))) == "1"
    try:
        val = await get_redis().get(run_cancel_key(run_id))
        return val == "1"
    except Exception:
        if raise_on_error:
            raise
        return default_on_error


async def set_task_cancelled(task_id: str, ttl_seconds: int = 3600) -> None:
    """Mark a single TaskItem as cancelled in Redis for sub-second polling stop (BE-P0-3)."""
    if not task_id:
        return
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.set(task_cancel_key(task_id), "1", ex=ttl_seconds)
        return
    await get_redis().set(task_cancel_key(task_id), "1", ex=ttl_seconds)


async def clear_task_cancelled(task_id: str) -> None:
    if not task_id:
        return
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.delete(task_cancel_key(task_id))
        return
    try:
        await get_redis().delete(task_cancel_key(task_id))
    except Exception:
        pass


async def is_task_cancelled(task_id: str, *, raise_on_error: bool = False) -> bool:
    """Check whether `task_id` has been flagged cancelled in Redis.

    Pass `raise_on_error=True` in billing-sensitive generation loops so callers immediately
    fall back to a DB status check instead of failing open when Redis is unreachable.
    """
    if not task_id:
        return False
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return (await sb.get(task_cancel_key(task_id))) == "1"
    try:
        val = await get_redis().get(task_cancel_key(task_id))
        return val == "1"
    except Exception:
        if raise_on_error:
            raise
        return False


async def get_cached_presence_auth(user_id: str, canvas_id: str) -> dict[str, Any] | None:
    """Read short-TTL cached presence authorization metadata (0 PG queries on hot POST /presence)."""
    if not user_id or not canvas_id:
        return None
    key = presence_auth_cache_key(user_id, canvas_id)
    sb = _get_eval_redis_sandbox()
    try:
        raw = await sb.get(key) if sb is not None else await get_redis().get(key)
        if not raw:
            return None
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


async def set_cached_presence_auth(
    user_id: str,
    canvas_id: str,
    payload: dict[str, Any],
    ttl_seconds: int = 30,
) -> None:
    """Cache presence authorization metadata for `ttl_seconds` (default 30s)."""
    if not user_id or not canvas_id:
        return
    key = presence_auth_cache_key(user_id, canvas_id)
    encoded = json.dumps(payload, ensure_ascii=False)
    sb = _get_eval_redis_sandbox()
    try:
        if sb is not None:
            await sb.set(key, encoded, ex=ttl_seconds)
        else:
            await get_redis().set(key, encoded, ex=ttl_seconds)
    except Exception:
        pass


async def publish_user_revocation(user_id: str, reason: str = "access_changed") -> None:
    """Set `lumen:auth_revoked:{user_id}` (TTL 3600s) and notify active SSE streams via Pub/Sub."""
    if not user_id:
        return
    now_ts = time.time()
    rkey = user_revocation_key(user_id)
    channel = user_notification_pubsub_channel(user_id)
    envelope = json.dumps(
        {
            "ephemeral": True,
            "payload": {
                "type": "auth.revoked",
                "user_id": user_id,
                "reason": reason,
                "ts": now_ts,
            },
        },
        ensure_ascii=False,
    )
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.set(rkey, f"{now_ts:.6f}", ex=3600)
        await sb.publish(channel, envelope)
        return
    try:
        pipe = get_redis().pipeline(transaction=False)
        pipe.set(rkey, f"{now_ts:.6f}", ex=3600)
        pipe.publish(channel, envelope)
        await pipe.execute()
    except Exception:
        pass


_REVOCATION_CLOCK_SKEW_SEC = 5.0


async def get_user_revocation_ts(user_id: str) -> float | None:
    """Return the raw revocation timestamp float for `user_id` from Redis (None if unset)."""
    if not user_id:
        return None
    rkey = user_revocation_key(user_id)
    sb = _get_eval_redis_sandbox()
    try:
        raw = await sb.get(rkey) if sb is not None else await get_redis().get(rkey)
        if raw is None:
            return None
        return float(raw)
    except Exception:
        return None


async def is_user_revocation_flagged(user_id: str, since_ts: float) -> bool:
    """Return True if a revocation timestamp was written for `user_id` within skew margin of `since_ts`."""
    rev_ts = await get_user_revocation_ts(user_id)
    if rev_ts is None:
        return False
    return rev_ts >= float(since_ts) - _REVOCATION_CLOCK_SKEW_SEC


async def set_canvas_revoked(canvas_id: str, ttl_seconds: int = 120) -> None:
    """Record a canvas delete/relocate revocation timestamp in Redis (TTL 120s)."""
    if not canvas_id:
        return
    rkey = canvas_revoked_key(canvas_id)
    now_str = f"{time.time():.6f}"
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.set(rkey, now_str, ex=ttl_seconds)
        return
    try:
        await get_redis().set(rkey, now_str, ex=ttl_seconds)
    except Exception:
        pass


async def get_canvas_revocation_ts(canvas_id: str) -> float | None:
    """Return the raw canvas revocation timestamp float for `canvas_id` from Redis (None if unset)."""
    if not canvas_id:
        return None
    rkey = canvas_revoked_key(canvas_id)
    sb = _get_eval_redis_sandbox()
    try:
        raw = await sb.get(rkey) if sb is not None else await get_redis().get(rkey)
        if raw is None:
            return None
        return float(raw)
    except Exception:
        return None


async def is_canvas_revoked(canvas_id: str, since_ts: float) -> bool:
    """Return True if `canvas_id` was deleted/relocated near or after `since_ts`."""
    rev_ts = await get_canvas_revocation_ts(canvas_id)
    if rev_ts is None:
        return False
    return rev_ts >= float(since_ts) - _REVOCATION_CLOCK_SKEW_SEC


async def save_run_messages_checkpoint(
    run_id: str,
    messages_json: str,
    ttl_seconds: int = 86400 * 3,
    *,
    epoch: int | None = None,
    token: str | None = None,
) -> bool:
    """Store heavy serialized AgentRun message history in Redis to avoid multi-MB PG JSONB rewrites."""
    if not run_id:
        return False
    key = run_messages_checkpoint_key(run_id, epoch=epoch, token=token)
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.set(key, messages_json, ex=ttl_seconds)
        return True
    try:
        await get_redis().set(key, messages_json, ex=ttl_seconds)
        return True
    except Exception:
        return False


async def load_run_messages_checkpoint(
    run_id: str,
    *,
    epoch: int | None = None,
    token: str | None = None,
) -> str | None:
    """Load serialized AgentRun message history checkpoint from Redis (None on miss/error)."""
    if not run_id:
        return None
    key = run_messages_checkpoint_key(run_id, epoch=epoch, token=token)
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        val = await sb.get(key)
        return str(val) if val is not None else None
    try:
        val = await get_redis().get(key)
        return str(val) if val is not None else None
    except Exception:
        return None


async def delete_run_messages_checkpoint(
    run_id: str,
    *,
    epoch: int | None = None,
    token: str | None = None,
) -> None:
    """Delete an AgentRun message history checkpoint key from Redis."""
    if not run_id:
        return
    key = run_messages_checkpoint_key(run_id, epoch=epoch, token=token)
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        await sb.delete(key)
        return
    try:
        await get_redis().delete(key)
    except Exception:
        pass


async def publish_canvas_event(
    canvas_id: str,
    event: CanvasEvent,
    *,
    maxlen: int = 5000,
) -> str:
    """Publish a canvas event (durable -> Redis Stream + Pub/Sub in 1 RTT; delta -> Pub/Sub only)."""
    is_delta = event.type in EPHEMERAL_DELTA_EVENT_TYPES
    channel = canvas_pubsub_channel(canvas_id)
    payload_json = event.model_dump_json()

    if is_delta:
        pub_msg = f'{{"ephemeral":true,"payload":{payload_json}}}'
        sb = _get_eval_redis_sandbox()
        if sb is not None:
            sb.published_events.append(event.model_dump(mode="json"))
            await sb.publish(channel, pub_msg)
            return ""
        await get_redis().publish(channel, pub_msg)
        return ""

    skey = canvas_stream_key(canvas_id)
    eff_ttl = DURABLE_CANVAS_STREAM_TTL_SEC

    sb = _get_eval_redis_sandbox()
    if sb is not None:
        sb.published_events.append(event.model_dump(mode="json"))
        sb_payload = {
            "type": event.type,
            "canvas_id": canvas_id,
            "payload": payload_json,
        }
        sb_event_id = await sb.xadd(
            skey,
            sb_payload,
            maxlen=maxlen,
            approximate=True,
        )
        await sb.expire(skey, eff_ttl)
        await sb.publish(
            channel,
            f'{{"id":"{sb_event_id}","ephemeral":false,"payload":{payload_json}}}',
        )
        return str(sb_event_id)

    redis = get_redis()
    needs_refresh = _needs_expire_refresh(skey, ttl_seconds=eff_ttl)
    try:
        script = _get_registered_script(redis, "canvas_xadd_pub", _CANVAS_XADD_PUB_LUA)
        event_id = await script(
            keys=[skey, channel],
            args=[
                maxlen,
                eff_ttl,
                event.type,
                canvas_id,
                payload_json,
                "0",
                "1" if needs_refresh else "0",
            ],
        )
        if needs_refresh:
            _mark_expire_refreshed(skey)
        return _decode_str(event_id)
    except (ResponseError, AttributeError):
        payload = {
            "type": event.type,
            "canvas_id": canvas_id,
            "payload": payload_json,
        }
        pipe = redis.pipeline(transaction=False)
        pipe.xadd(skey, payload, maxlen=maxlen, approximate=True)
        pipe.expire(skey, eff_ttl)
        res = await pipe.execute()
        _mark_expire_refreshed(skey)
        ev_id = _decode_str(res[0])
        await redis.publish(
            channel,
            f'{{"id":"{ev_id}","ephemeral":false,"payload":{payload_json}}}',
        )
        return ev_id


async def publish_canvas_presence(canvas_id: str, event: CanvasEvent) -> None:
    """Broadcast ephemeral collaborator presence over Pub/Sub only (never writes to durable stream)."""
    channel = canvas_pubsub_channel(canvas_id)
    payload_json = event.model_dump_json()
    pub_msg = f'{{"ephemeral":true,"payload":{payload_json}}}'

    sb = _get_eval_redis_sandbox()
    if sb is not None:
        sb.published_events.append(event.model_dump(mode="json"))
        await sb.publish(channel, pub_msg)
        return
    try:
        await get_redis().publish(channel, pub_msg)
    except Exception:
        pass


async def delete_canvas_stream(canvas_id: str) -> None:
    """Clean up durable & delta Redis Stream keys for a deleted canvas."""
    durable_key = canvas_stream_key(canvas_id)
    delta_key = canvas_delta_stream_key(canvas_id)
    _EXPIRE_REFRESH_TS.pop(durable_key, None)
    _EXPIRE_REFRESH_TS.pop(delta_key, None)
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        try:
            await sb.expire(durable_key, 60)
            await sb.delete(delta_key)
        except Exception:
            pass
        return
    try:
        pipe = get_redis().pipeline(transaction=False)
        pipe.expire(durable_key, 60)
        pipe.delete(delta_key)
        await pipe.execute()
    except Exception:
        pass


async def get_latest_stream_id(canvas_id: str) -> str:
    """Return the latest concrete durable Redis Stream ID (or '0-0' when empty — never '$')."""
    try:
        entries = await get_redis().xrevrange(canvas_stream_key(canvas_id), count=1)
        if entries:
            return _decode_str(entries[0][0])
    except Exception:
        pass
    return "0-0"


async def _canvas_catchup(canvas_id: str, stream_key: str, after_id: str) -> list[tuple[str, dict[str, Any]]]:
    """Replay only to the post-subscribe head. Pub/Sub buffers all later entries.

    MAXLEN ~ 5000 can retain more than 5000 records. A missing cursor, corrupt tail
    or excessive retention must trigger an explicit snapshot rather than a silent gap.
    """
    redis = get_redis()
    latest = await redis.xrevrange(stream_key, count=1)
    head = _decode_str(latest[0][0]) if latest else "0-0"
    if head == after_id:
        return []
    resync = {"type": "canvas.patch", "canvas_id": canvas_id, "data": {"resync": True}}
    if after_id != "0-0" and not await redis.xrange(stream_key, min="-", max=after_id, count=1):
        return [(head, resync)]
    entries = await _xrange_catchup(stream_key, after_id, until_id=head, max_replay=10_000)
    if not entries or entries[-1][0] != head:
        return [(head, resync)]
    return entries


async def stream_canvas_events(
    canvas_id: str,
    last_event_id: str = "$",
    block_ms: int = 4_000,
) -> AsyncIterator[tuple[str | None, dict[str, Any]]]:
    """Yield `(event_id_or_None, parsed_event)` via per-worker Pub/Sub Fan-Out Hub + XRANGE catch-up.

    - Durable stream events yield `(event_id, payload)` with concrete stream IDs.
    - Ephemeral events (streaming deltas & presence) yield `(None, payload)` so SSE omits `id:`
      and the client's `Last-Event-ID` cursor stays strictly pinned to durable events.
    """
    stream_key = canvas_stream_key(canvas_id)
    channel = canvas_pubsub_channel(canvas_id)
    req_cursor = normalize_stream_cursor(last_event_id)
    wait_timeout = 12.0 if block_ms == 4_000 else min(12.0, max(0.05, (block_ms / 1000.0) * 3.0))

    # Eval sandbox lightweight path
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        cursor = req_cursor
        if cursor == "$":
            cursor = await get_latest_stream_id(canvas_id)
        idle_ticks = 0
        while True:
            records = await sb.xread({stream_key: cursor}, block=block_ms, count=50)
            if not records:
                idle_ticks += 1
                if idle_ticks >= 3:
                    idle_ticks = 0
                    yield ("", {"type": "heartbeat"})
                else:
                    yield ("", {"type": "noop"})
                continue
            idle_ticks = 0
            for _, entries in records:
                for entry_id, fields in entries:
                    cursor = str(entry_id)
                    raw = fields.get("payload", "{}")
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            yield (cursor, parsed)
                    except Exception:
                        continue

    connect_ts_ms = int(time.time() * 1000)
    hub = _get_canvas_hub()
    queue: asyncio.Queue[Any] | None = None
    high_water_id = "0-0" if req_cursor == "$" else req_cursor
    high_water_tuple = _parse_stream_id_tuple(high_water_id)
    cursor_initialized = req_cursor != "$"
    reconnect_backoff = 2.0

    async def _attach_and_catchup() -> tuple[bool, list[tuple[str, dict[str, Any]]]]:
        nonlocal queue, high_water_id, high_water_tuple, cursor_initialized
        # Record durable baseline BEFORE registering Pub/Sub when caller starts at '$'
        if not cursor_initialized:
            try:
                entries = await get_redis().xrevrange(stream_key, count=1)
                high_water_id = _decode_str(entries[0][0]) if entries else "0-0"
                high_water_tuple = _parse_stream_id_tuple(high_water_id)
                cursor_initialized = True
            except Exception:
                # Anchor at connect_ts_ms so events published after connection time
                # are replayed when Redis recovers instead of being skipped by a late xrevrange.
                high_water_id = f"{connect_ts_ms}-0"
                high_water_tuple = _parse_stream_id_tuple(high_water_id)
                cursor_initialized = True
                return False, []

        # Register subscriber queue FIRST so no events published during catch-up are lost
        q, ok = await hub.subscribe(channel)
        if not ok or q is None:
            if q is not None:
                await hub._unsubscribe_shielded(channel, q)
            return False, []
        queue = q

        caught_up: list[tuple[str, dict[str, Any]]] = []
        try:
            raw_entries = await _canvas_catchup(canvas_id, stream_key, high_water_id)
        except Exception:
            queue = None
            await hub._unsubscribe_shielded(channel, q)
            return False, []

        for eid, parsed in raw_entries:
            eid_tuple = _parse_stream_id_tuple(eid)
            if (
                eid_tuple is not None
                and high_water_tuple is not None
                and eid_tuple <= high_water_tuple
                and not (parsed.get("type") == "canvas.patch" and (parsed.get("data") or {}).get("resync"))
            ):
                continue
            high_water_id = eid
            if eid_tuple is not None:
                high_water_tuple = eid_tuple
            caught_up.append((eid, parsed))
        return True, caught_up

    try:
        while True:
            if queue is None:
                ok, caught_up = await _attach_and_catchup()
                if not ok:
                    await asyncio.sleep(reconnect_backoff)
                    reconnect_backoff = min(5.0, reconnect_backoff * 1.5)
                    yield ("", {"type": "heartbeat"})
                    continue
                reconnect_backoff = 2.0
                for eid, parsed in caught_up:
                    yield (eid, parsed)

            assert queue is not None
            try:
                item = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
            except TimeoutError:
                yield ("", {"type": "heartbeat"})
                continue

            if item is _HUB_DISCONNECTED_SENTINEL:
                yield ("", {"type": "heartbeat"})
                continue

            if item is _HUB_OVERFLOW_SENTINEL or item is _HUB_RECONNECTED_SENTINEL:
                try:
                    raw_entries = await _canvas_catchup(canvas_id, stream_key, high_water_id)
                except Exception:
                    old_q = queue
                    queue = None
                    await hub._unsubscribe_shielded(channel, old_q)
                    await asyncio.sleep(reconnect_backoff)
                    reconnect_backoff = min(5.0, reconnect_backoff * 1.5)
                    yield ("", {"type": "heartbeat"})
                    continue
                for eid, parsed in raw_entries:
                    eid_tuple = _parse_stream_id_tuple(eid)
                    if (
                        eid_tuple is not None
                        and high_water_tuple is not None
                        and eid_tuple <= high_water_tuple
                        and not (parsed.get("type") == "canvas.patch" and (parsed.get("data") or {}).get("resync"))
                    ):
                        continue
                    high_water_id = eid
                    if eid_tuple is not None:
                        high_water_tuple = eid_tuple
                    yield (eid, parsed)
                continue

            ev_id, is_ephemeral, parsed = item
            if is_ephemeral:
                yield (None, parsed)
                continue

            if ev_id:
                ev_tuple = _parse_stream_id_tuple(ev_id)
                if ev_tuple is not None and high_water_tuple is not None and ev_tuple <= high_water_tuple:
                    continue
                high_water_id = ev_id
                if ev_tuple is not None:
                    high_water_tuple = ev_tuple
                yield (ev_id, parsed)
            else:
                yield (None, parsed)
    finally:
        if queue is not None:
            await hub._unsubscribe_shielded(channel, queue)


async def acquire_node_lock(node_id: str, owner_id: str | None = None, ttl_seconds: int = 300) -> str | None:
    """Acquire an execution lease lock on a node to prevent human/Agent race conditions."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        token = owner_id or str(uuid.uuid4())
        acquired = await sb.set(node_lock_key(node_id), token, nx=True, ex=ttl_seconds)
        return token if acquired else None
    redis = get_redis()
    token = owner_id or str(uuid.uuid4())
    acquired = await redis.set(node_lock_key(node_id), token, nx=True, ex=ttl_seconds)
    return token if acquired else None


async def renew_node_lock(node_id: str, owner_id: str, ttl_seconds: int = 300) -> bool:
    """Extend a node lease lock TTL while long-running generation (e.g. 5m+ video) is active."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        key = node_lock_key(node_id)
        cur = await sb.get(key)
        if cur is None or str(cur) != owner_id:
            return False
        return await sb.expire(key, ttl_seconds)
    script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("expire", KEYS[1], ARGV[2])
    else
        return 0
    end
    """
    try:
        result = await get_redis().eval(script, 1, node_lock_key(node_id), owner_id, str(ttl_seconds))
        return bool(result)
    except Exception:
        return False


async def is_node_locked(node_id: str, *, default_on_error: bool = False) -> bool:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return bool(await sb.exists(node_lock_key(node_id)))
    try:
        return bool(await get_redis().exists(node_lock_key(node_id)))
    except Exception:
        return default_on_error


async def is_nodes_locked_batch(
    node_ids: Sequence[str],
    *,
    default_on_error: bool = False,
) -> set[str]:
    """Check lock status for many nodes in a single Redis MGET round-trip."""
    ids = [str(nid) for nid in dict.fromkeys(node_ids) if nid]
    if not ids:
        return set()
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        locked: set[str] = set()
        for nid in ids:
            if await sb.exists(node_lock_key(nid)):
                locked.add(nid)
        return locked
    try:
        keys = [node_lock_key(nid) for nid in ids]
        values = await get_redis().mget(keys)
        return {nid for nid, val in zip(ids, values, strict=False) if val is not None}
    except Exception:
        return set(ids) if default_on_error else set()


async def release_node_lock(node_id: str, owner_id: str) -> bool:
    """Safely release a node lease lock only if owned by owner_id (never raises in finally blocks)."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        key = node_lock_key(node_id)
        cur = await sb.get(key)
        if cur is not None and str(cur) == owner_id:
            await sb.delete(key)
            return True
        return False
    script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    else
        return 0
    end
    """
    try:
        result = await get_redis().eval(script, 1, node_lock_key(node_id), owner_id)
        return bool(result)
    except Exception:
        return False


async def acquire_run_lease(run_id: str, owner_id: str, ttl_seconds: int = 90) -> bool:
    """Fail-closed distributed Run lease preventing split-brain double execution."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return bool(await sb.set(run_lease_key(run_id), owner_id, nx=True, ex=ttl_seconds))
    try:
        return bool(await get_redis().set(run_lease_key(run_id), owner_id, nx=True, ex=ttl_seconds))
    except Exception:
        return False


async def renew_run_lease(run_id: str, owner_id: str, ttl_seconds: int = 90) -> bool:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        key = run_lease_key(run_id)
        cur = await sb.get(key)
        if cur is None or str(cur) != owner_id:
            return False
        return await sb.expire(key, ttl_seconds)
    script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("expire", KEYS[1], ARGV[2])
    else
        return 0
    end
    """
    try:
        return bool(await get_redis().eval(script, 1, run_lease_key(run_id), owner_id, str(ttl_seconds)))
    except Exception:
        return False


async def release_run_lease(run_id: str, owner_id: str) -> bool:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        key = run_lease_key(run_id)
        cur = await sb.get(key)
        if cur is not None and str(cur) == owner_id:
            await sb.delete(key)
            return True
        return False
    script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    else
        return 0
    end
    """
    try:
        return bool(await get_redis().eval(script, 1, run_lease_key(run_id), owner_id))
    except Exception:
        return False


async def is_run_lease_held(run_id: str, *, default_on_error: bool = False) -> bool:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return bool(await sb.exists(run_lease_key(run_id)))
    try:
        return bool(await get_redis().exists(run_lease_key(run_id)))
    except Exception:
        return default_on_error


async def acquire_leader_lock(lock_name: str, ttl_seconds: int = 40) -> bool:
    """Acquire a short-lived leader election key for periodic ARQ cron sweeps."""
    try:
        return bool(await get_redis().set(f"lumen:leader:{lock_name}", str(uuid.uuid4()), nx=True, ex=ttl_seconds))
    except Exception:
        return False


async def get_canvas_presence_entries(canvas_id: str) -> list[dict[str, Any]]:
    """Read non-stale collaborator presence entries (filtering out entries older than 45s)."""
    now = time.time()
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        raw_map = await sb.hgetall(f"lumen:presence:{canvas_id}")
        out: list[dict[str, Any]] = []
        for raw in raw_map.values():
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(parsed, dict):
                    continue
                ts = float(parsed.get("ts") or 0.0)
                if ts > 0 and (now - ts) > PRESENCE_ACTIVE_TTL_SEC:
                    continue
                out.append(parsed)
            except Exception:
                continue
        return out
    try:
        raw_map = await get_redis().hgetall(f"lumen:presence:{canvas_id}")
        out: list[dict[str, Any]] = []
        for raw in raw_map.values():
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    continue
                ts = float(parsed.get("ts") or 0.0)
                if ts > 0 and (now - ts) > PRESENCE_ACTIVE_TTL_SEC:
                    continue
                out.append(parsed)
            except Exception:
                continue
        return out
    except Exception:
        return []
