"""Redis 7 helpers: Canvas Redis Streams event bus, ARQ singleton pool, Node/Run lease locks & Presence."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.events import CanvasEvent


def _get_eval_redis_sandbox() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_redis_sandbox.get() if sb_mod is not None else None


def _get_eval_arq_sandbox() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_arq_sandbox.get() if sb_mod is not None else None

_redis: Redis | None = None
_redis_loop_id: int | None = None
_arq_pool: ArqRedis | None = None
_arq_loop_id: int | None = None
_arq_lock: asyncio.Lock | None = None
_arq_lock_loop_id: int | None = None

_STREAM_CURSOR_RE = re.compile(r"^(?:\$|0-0|\d+-\d+)$")
PRESENCE_ACTIVE_TTL_SEC = 45.0

_LOCAL_USER_NOTIFICATION_FALLBACK: dict[str, list[tuple[str, dict[str, Any]]]] = {}
_LOCAL_USER_NOTIFICATION_SEQ = 0
_LOCAL_USER_NOTIFICATION_WAITERS: dict[tuple[int | None, str], set[asyncio.Event]] = {}


def user_notification_stream_key(user_id: str) -> str:
    return f"lumen:user_notifications:{user_id}"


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
    """Publish a real-time user notification event to Redis Stream + in-process fallback."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        if not user_id:
            return
        event_copy = dict(payload)
        sb.user_notifications.append({"user_id": user_id, "payload": event_copy})
        skey = user_notification_stream_key(user_id)
        await sb.xadd(
            skey,
            {"payload": json.dumps(event_copy, ensure_ascii=False)},
            maxlen=100,
            approximate=True,
        )
        await sb.expire(skey, 86400)
        return

    global _LOCAL_USER_NOTIFICATION_SEQ
    if not user_id:
        return

    _LOCAL_USER_NOTIFICATION_SEQ += 1
    local_id = f"{int(time.time() * 1000)}-{_LOCAL_USER_NOTIFICATION_SEQ}"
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
        redis_id = await redis.xadd(
            skey,
            {"payload": json.dumps(event_copy, ensure_ascii=False)},
            maxlen=100,
            approximate=True,
        )
        if redis_id:
            rid = (
                redis_id.decode("utf-8", errors="ignore")
                if isinstance(redis_id, bytes)
                else str(redis_id)
            )
            cur_bucket = _LOCAL_USER_NOTIFICATION_FALLBACK.get(user_id)
            if cur_bucket and rid:
                for idx in range(len(cur_bucket) - 1, -1, -1):
                    if cur_bucket[idx][0] == local_id and cur_bucket[idx][1] is event_copy:
                        cur_bucket[idx] = (rid, event_copy)
                        break
        await redis.expire(skey, 86400)
    except Exception:
        pass


async def stream_user_notifications(
    user_id: str,
    last_event_id: str = "$",
    block_ms: int = 15_000,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Yield `(event_id, parsed_payload)` tuples from `lumen:user_notifications:{user_id}` with in-process fallback."""
    stream_key = user_notification_stream_key(user_id)
    req_cursor = normalize_stream_cursor(last_event_id)
    local_cursor = (
        get_latest_local_user_notification_cursor(user_id)
        if req_cursor == "$"
        else req_cursor
    )
    redis_available = True
    redis_retry_after = 0.0
    last_id = "0-0" if req_cursor == "$" else req_cursor
    redis_cursor_initialized = req_cursor != "$"
    try:
        redis = get_redis()
        if req_cursor == "$":
            entries = await redis.xrevrange(stream_key, count=1)
            last_id = str(entries[0][0]) if entries else "0-0"
            redis_cursor_initialized = True
    except Exception:
        redis_available = False
        redis_retry_after = time.monotonic() + 30.0

    while True:
        emitted: list[tuple[str, dict[str, Any]]] = []
        if not redis_available and time.monotonic() >= redis_retry_after:
            try:
                probe_redis = get_redis()
                entries = await probe_redis.xrevrange(stream_key, count=1)
                if not redis_cursor_initialized:
                    last_id = str(entries[0][0]) if entries else "0-0"
                    redis_cursor_initialized = True
                redis_available = True
            except asyncio.CancelledError:
                raise
            except Exception:
                redis_retry_after = time.monotonic() + 30.0

        if redis_available:
            try:
                redis_conn = get_redis()
                records = await redis_conn.xread({stream_key: last_id}, count=20, block=block_ms)
                local_cursor = get_latest_local_user_notification_cursor(user_id)
                if records:
                    for _, entries in records:
                        for entry_id, fields in entries:
                            last_id = str(entry_id)
                            raw = fields.get("payload", "{}")
                            try:
                                parsed = json.loads(raw)
                                if isinstance(parsed, dict):
                                    emitted.append((last_id, parsed))
                            except Exception:
                                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                redis_available = False
                redis_retry_after = time.monotonic() + 30.0

        if not redis_available:
            pending_local = read_local_user_notifications_after(user_id, local_cursor)
            if not pending_local:
                await wait_for_local_user_notification(user_id, timeout_sec=max(0.05, block_ms / 1000.0))
                pending_local = read_local_user_notifications_after(user_id, local_cursor)
            for lid, pl in pending_local:
                local_cursor = lid
                emitted.append((lid, dict(pl)))

        if not emitted:
            yield ("", {"type": "keepalive"})
            continue

        for eid, item in emitted:
            yield (eid, item)


def _current_loop_id() -> int | None:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return None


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
            health_check_interval=30,
            max_connections=200,
        )
        _redis_loop_id = loop_id
    return _redis


async def close_redis() -> None:
    global _redis, _redis_loop_id, _arq_pool, _arq_loop_id
    r, p = _redis, _arq_pool
    _redis = None
    _redis_loop_id = None
    _arq_pool = None
    _arq_loop_id = None
    try:
        if r is not None:
            await r.aclose()
    except Exception:
        pass
    try:
        if p is not None:
            await p.aclose()
    except Exception:
        pass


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


def node_lock_key(node_id: str) -> str:
    return f"lumen:lock:node:{node_id}"


def run_cancel_key(run_id: str) -> str:
    return f"lumen:cancel:run:{run_id}"


def run_lease_key(run_id: str) -> str:
    return f"lumen:lease:run:{run_id}"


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


async def is_run_cancelled(run_id: str) -> bool:
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        return (await sb.get(run_cancel_key(run_id))) == "1"
    try:
        val = await get_redis().get(run_cancel_key(run_id))
        return val == "1"
    except Exception:
        return False


async def publish_canvas_event(
    canvas_id: str,
    event: CanvasEvent,
    *,
    maxlen: int = 5000,
) -> str:
    """Append an event to the canvas Redis Stream for real-time fan-out & reconnect replay."""
    sb = _get_eval_redis_sandbox()
    skey = canvas_stream_key(canvas_id)
    if sb is not None:
        sb.published_events.append(event.model_dump(mode="json"))
        sb_payload = {
            "type": event.type,
            "canvas_id": canvas_id,
            "payload": event.model_dump_json(),
        }
        sb_event_id = await sb.xadd(
            skey,
            sb_payload,
            maxlen=maxlen,
            approximate=True,
        )
        await sb.expire(skey, 86400 * 7)
        return sb_event_id
    redis = get_redis()
    payload = {
        "type": event.type,
        "canvas_id": canvas_id,
        "payload": event.model_dump_json(),
    }
    event_id: str = await redis.xadd(
        skey,
        payload,
        maxlen=maxlen,
        approximate=True,
    )
    await redis.expire(skey, 86400 * 7)
    return event_id


async def delete_canvas_stream(canvas_id: str) -> None:
    """Expire a canvas Redis Stream key shortly (60s) so tombstone events still reach SSE listeners."""
    sb = _get_eval_redis_sandbox()
    if sb is not None:
        try:
            await sb.expire(canvas_stream_key(canvas_id), 60)
        except Exception:
            pass
        return
    try:
        await get_redis().expire(canvas_stream_key(canvas_id), 60)
    except Exception:
        pass


async def get_latest_stream_id(canvas_id: str) -> str:
    """Return the latest concrete Redis Stream ID (or '0-0' when empty — never '$' so zero events slip through)."""
    try:
        entries = await get_redis().xrevrange(canvas_stream_key(canvas_id), count=1)
        if entries:
            return str(entries[0][0])
    except Exception:
        pass
    return "0-0"


async def stream_canvas_events(
    canvas_id: str,
    last_event_id: str = "$",
    block_ms: int = 4_000,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Yield (event_id, parsed_event) tuples from a canvas Redis Stream without '$' window gaps."""
    stream_key = canvas_stream_key(canvas_id)
    cursor = normalize_stream_cursor(last_event_id)
    if cursor == "$":
        cursor = await get_latest_stream_id(canvas_id)

    idle_ticks = 0
    while True:
        try:
            redis = get_redis()
            records = await redis.xread({stream_key: cursor}, block=block_ms, count=50)
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(1.0)
            yield ("", {"type": "heartbeat"})
            continue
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


async def acquire_node_lock(
    node_id: str, owner_id: str | None = None, ttl_seconds: int = 300
) -> str | None:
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
        return bool(
            await get_redis().eval(script, 1, run_lease_key(run_id), owner_id, str(ttl_seconds))
        )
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
        return bool(
            await get_redis().set(f"lumen:leader:{lock_name}", str(uuid.uuid4()), nx=True, ex=ttl_seconds)
        )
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
