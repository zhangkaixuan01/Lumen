"""Background render & project-bundle jobs for Timeline Studio (Redis state, cancel watchdog, preview GC).

Redis key layout:
- `timeline:job:{job_id}` (TTL 24h): public job state JSON returned by GET & pushed via SSE `timeline.render_progress`.
- `timeline:job:{job_id}:payload` (TTL 24h): worker-only pre-authorized media manifest & normalized `timeline_spec`.
- `timeline:job:{job_id}:cancel` (TTL 24h): cancellation flag polled every 0.5s by a daemon watchdog thread.
- `timeline:user_active:{user_id}:{slot}` (TTL 40m): self-healing per-user concurrency guard (1 final + 1 proxy).
- `timeline:previews` (ZSET, score = unix timestamp): 480p proxy MP4s & bundle ZIPs cleaned hourly after 24h.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import mimetypes
import re
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from arq import Retry

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.events import CanvasEvent
from app.models.base import generate_id
from app.services.image_studio import (
    SubprocessCancelToken,
    load_studio_media_to_path,
)
from app.services.rough_cut import (
    ROUGH_CUT_MAX_BYTES,
    _probe_clip_details_sync,
    persist_timeline_render_result,
)
from app.services.sfx_catalog import resolve_sfx, resolve_sfx_path
from app.services.timeline_renderer import (
    TimelineRenderCancelled,
    render_timeline_media_sync,
)
from app.services.timeline_spec import (
    TimelineSpec,
    collect_timeline_media_refs,
    export_timeline_to_fcpxml,
    normalize_timeline_spec,
    resolve_timeline_anchors,
    serialize_cues_to_srt,
)
from app.services.timeline_state import JOB_DEADLINES
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import normalize_storage_object_key
from app.storage.base import cleanup_orphan_storage_keys
from app.storage.media import upload_media_file

logger = logging.getLogger(__name__)

JOB_TTL_SEC = 24 * 3600
ACTIVE_MEDIA = "timeline:active_media"
HEARTBEAT_SEC = 20
USER_SLOT_TTL_SEC = 2400
PREVIEW_MAX_AGE_SEC = 24 * 3600
PREVIEW_ZSET_KEY = "timeline:previews"
WATCHDOG_POLL_INTERVAL_SEC = 0.5
BUNDLE_MAX_MEDIA_BYTES = 1024 * 1024 * 1024  # 1 GB cap before degrading to XML + SRT only

TERMINAL_JOB_STATUSES = frozenset({"done", "failed", "cancelled"})
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_\-]+")


def _get_redis() -> Any:
    from app.core.redis import get_redis

    return get_redis()


def _get_arq_pool() -> Any:
    from app.core.redis import get_arq_pool

    return get_arq_pool()


def _decode_opt_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def job_state_key(job_id: str) -> str:
    return f"timeline:job:{job_id}"


def job_payload_key(job_id: str) -> str:
    return f"timeline:job:{job_id}:payload"


def job_cancel_key(job_id: str) -> str:
    return f"timeline:job:{job_id}:cancel"


def user_slot_key(user_id: str, slot: str) -> str:
    return f"timeline:user_active:{user_id}:{slot}"


def slot_for_job(kind: str, quality: str) -> str:
    if kind == "bundle":
        return "bundle"
    return "proxy" if quality == "proxy" else "final"


async def publish_timeline_job_progress(canvas_id: str, state: dict[str, Any]) -> None:
    """Broadcast `timeline.render_progress` SSE event with the canonical job state dict."""
    try:
        from app.core import redis as redis_events

        await redis_events.publish_canvas_event(
            canvas_id,
            CanvasEvent(
                type="timeline.render_progress",
                canvas_id=canvas_id,
                data=dict(state),
            ),
        )
    except Exception as exc:
        logger.debug("timeline_jobs: publish_canvas_event failed: %s", exc)


async def get_timeline_job_state(job_id: str) -> dict[str, Any] | None:
    raw = await _get_redis().get(job_state_key(job_id))
    text = _decode_opt_str(raw)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def get_timeline_job_payload(job_id: str) -> dict[str, Any] | None:
    raw = await _get_redis().get(job_payload_key(job_id))
    text = _decode_opt_str(raw)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def save_timeline_job_state(
    state: dict[str, Any],
    *,
    publish: bool = True,
    expired_before: float | None = None,
) -> dict[str, Any]:
    job_id = str(state["job_id"])
    payload_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    redis = _get_redis()
    terminal = state.get("status") in TERMINAL_JOB_STATUSES
    # Prevent late progress callbacks and a recovering worker from replacing a terminal result.
    if hasattr(redis, "eval"):
        saved = await redis.eval(
            """
            if ARGV[5] ~= '' then
                local deadline = redis.call('ZSCORE',KEYS[2],ARGV[4])
                if not deadline or tonumber(deadline) > tonumber(ARGV[5]) then return 0 end
            end
            local old = redis.call('GET', KEYS[1])
            if old then
                local status = cjson.decode(old).status
                if status == 'done' or status == 'failed' or status == 'cancelled' then return 0 end
            end
            redis.call('SET',KEYS[1],ARGV[1],'EX',ARGV[2])
            if ARGV[3] == '1' then
                redis.call('ZREM',KEYS[2],ARGV[4])
                redis.call('ZREM',KEYS[3],ARGV[4])
            elseif ARGV[6] ~= '' then
                redis.call('ZADD',KEYS[2],ARGV[6],ARGV[4])
            end
            return 1
        """,
            3,
            job_state_key(job_id),
            JOB_DEADLINES,
            ACTIVE_MEDIA,
            payload_json,
            JOB_TTL_SEC,
            int(terminal),
            job_id,
            expired_before if expired_before is not None else "",
            time.time() + USER_SLOT_TTL_SEC if state.get("status") == "queued" else "",
        )
        if not saved:
            return await get_timeline_job_state(job_id) or state
    else:
        previous = await get_timeline_job_state(job_id)
        if previous and previous.get("status") in TERMINAL_JOB_STATUSES:
            return previous
        await redis.set(job_state_key(job_id), payload_json, ex=JOB_TTL_SEC)
        if terminal:
            await redis.zrem(JOB_DEADLINES, job_id)
        elif state.get("status") == "queued":
            await redis.zadd(JOB_DEADLINES, {job_id: time.time() + USER_SLOT_TTL_SEC})
    if publish and state.get("canvas_id"):
        await publish_timeline_job_progress(str(state["canvas_id"]), state)
    return state


async def is_job_cancel_requested(job_id: str) -> bool:
    try:
        val = await _get_redis().get(job_cancel_key(job_id))
        return val is not None
    except Exception:
        return False


async def acquire_user_job_slot(user_id: str, slot: str, job_id: str) -> bool:
    """Acquire per-user slot (`final` / `proxy` / `bundle`) with self-healing check on stale holders."""
    redis = _get_redis()
    skey = user_slot_key(user_id, slot)
    acquired = await redis.set(skey, job_id, nx=True, ex=USER_SLOT_TTL_SEC)
    if acquired:
        return True

    holder = _decode_opt_str(await redis.get(skey))
    if not holder:
        return bool(await redis.set(skey, job_id, nx=True, ex=USER_SLOT_TTL_SEC))
    if holder == job_id:
        return True

    holder_state = await get_timeline_job_state(holder)
    holder_cancelled = await is_job_cancel_requested(holder)
    holder_is_stale = (
        holder_state is None or str(holder_state.get("status") or "") in TERMINAL_JOB_STATUSES or holder_cancelled
    )
    if not holder_is_stale:
        return False

    # Self-heal stale slot atomically when Lua `eval` is available; fall back cleanly for simple fake Redis
    cas_lua = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        redis.call("set", KEYS[1], ARGV[2], "EX", tonumber(ARGV[3]))
        return 1
    end
    return 0
    """
    try:
        replaced = await redis.eval(cas_lua, 1, skey, holder, job_id, str(USER_SLOT_TTL_SEC))
        return bool(replaced)
    except Exception:
        cur = _decode_opt_str(await redis.get(skey))
        if cur in (None, holder):
            await redis.set(skey, job_id, ex=USER_SLOT_TTL_SEC)
            return True
        return False


async def release_user_job_slot(user_id: str, slot: str, job_id: str) -> None:
    if not user_id or not job_id:
        return
    redis = _get_redis()
    skey = user_slot_key(user_id, slot)
    del_lua = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    end
    return 0
    """
    try:
        await redis.eval(del_lua, 1, skey, job_id)
    except Exception:
        with contextlib.suppress(Exception):
            cur = _decode_opt_str(await redis.get(skey))
            if cur == job_id:
                await redis.delete(skey)


async def create_and_enqueue_timeline_job(
    *,
    canvas_id: str,
    user_id: str,
    kind: Literal["render", "bundle"],
    quality: Literal["final", "proxy"] = "final",
    save_mode: Literal["update_node", "new_node", "export_only"] = "new_node",
    worker_payload: dict[str, Any],
) -> dict[str, Any]:
    """Reserve per-user concurrency slot, write Redis state + payload, and enqueue ARQ job.

    Raises `PermissionError` ("CONCURRENCY_LIMIT") when the user already has an active job in the same slot.
    """
    job_id = generate_id("tlj")
    slot = slot_for_job(kind, quality)
    now_iso = datetime.now(UTC).isoformat()
    state: dict[str, Any] = {
        "job_id": job_id,
        "canvas_id": canvas_id,
        "user_id": user_id,
        "kind": kind,
        "quality": quality,
        "save_mode": save_mode,
        "status": "queued",
        "progress": 0,
        "stage": "排队中",
        "created_at": now_iso,
        "result": None,
        "error": None,
    }

    redis = _get_redis()
    arq_fn = "render_timeline_job" if kind == "render" else "export_timeline_bundle_job"
    slot_acquired = False
    try:
        # P2-3: Persist payload + queued state BEFORE acquiring the user slot so concurrent
        # callers inspecting the slot holder never mistake a fresh slot for a stale orphan.
        await redis.set(
            job_payload_key(job_id),
            json.dumps(worker_payload, ensure_ascii=False, separators=(",", ":")),
            ex=JOB_TTL_SEC,
        )
        await save_timeline_job_state(state, publish=False)
        if not await acquire_user_job_slot(user_id, slot, job_id):
            raise PermissionError("CONCURRENCY_LIMIT")
        slot_acquired = True
        if state.get("canvas_id"):
            await publish_timeline_job_progress(str(state["canvas_id"]), state)
        pool = await _get_arq_pool()
        if await pool.enqueue_job(arq_fn, job_id, _job_id=f"tl_{job_id}") is None:
            raise RuntimeError("任务入队失败，请稍后重试")
    except BaseException:
        with contextlib.suppress(Exception):
            await redis.delete(job_state_key(job_id), job_payload_key(job_id))
            await redis.zrem(JOB_DEADLINES, job_id)
        if slot_acquired:
            await release_user_job_slot(user_id, slot, job_id)
        raise

    return state


async def request_cancel_timeline_job(job_id: str) -> dict[str, Any] | None:
    """Set Redis cancel flag, release concurrency slot immediately, and mark `queued` jobs `cancelled`."""
    state = await get_timeline_job_state(job_id)
    if state is None:
        return None

    await _get_redis().set(job_cancel_key(job_id), "1", ex=JOB_TTL_SEC)
    slot = slot_for_job(str(state.get("kind") or "render"), str(state.get("quality") or "final"))
    await release_user_job_slot(str(state.get("user_id") or ""), slot, job_id)

    if state.get("status") == "queued":
        state = {
            **state,
            "status": "cancelled",
            "stage": "已取消",
        }
        return await save_timeline_job_state(state, publish=True)
    return state


async def register_preview_object_key(object_key: str, *, created_ts: float | None = None) -> None:
    if not object_key:
        return
    ts = float(created_ts if created_ts is not None else time.time())
    await _get_redis().zadd(PREVIEW_ZSET_KEY, {object_key: ts})


async def cleanup_expired_timeline_previews(
    *,
    max_age_sec: float = PREVIEW_MAX_AGE_SEC,
    now_ts: float | None = None,
    storage: StorageProvider | None = None,
    batch_limit: int = 200,
    max_batches: int = 10,
) -> dict[str, int]:
    """Delete preview MP4 / bundle ZIP objects older than `max_age_sec` recorded in `timeline:previews`."""
    redis = _get_redis()
    store = storage or get_storage_provider()
    cutoff = float(now_ts if now_ts is not None else time.time()) - float(max_age_sec)
    eff_limit = max(1, int(batch_limit))

    deleted = 0
    failed = 0
    for _ in range(max(1, int(max_batches))):
        try:
            raw_keys = await redis.zrangebyscore(PREVIEW_ZSET_KEY, "-inf", cutoff, start=0, num=eff_limit)
        except TypeError:
            raw_keys = await redis.zrangebyscore(PREVIEW_ZSET_KEY, "-inf", cutoff)

        if not raw_keys:
            break

        for rk in raw_keys:
            raw_str = _decode_opt_str(rk)
            clean_raw = (raw_str or "").strip()
            norm_key = normalize_storage_object_key(clean_raw) if clean_raw else None
            if not clean_raw or norm_key is None:
                with contextlib.suppress(Exception):
                    await redis.zrem(PREVIEW_ZSET_KEY, raw_str if raw_str is not None else rk)
                continue
            try:
                await store.delete(norm_key)
                await redis.zrem(PREVIEW_ZSET_KEY, raw_str)
                if norm_key != raw_str:
                    await redis.zrem(PREVIEW_ZSET_KEY, norm_key)
                deleted += 1
            except Exception as exc:
                failed += 1
                with contextlib.suppress(Exception):
                    await redis.zadd(PREVIEW_ZSET_KEY, {raw_str: cutoff + 600.0})
                logger.warning("timeline_jobs: failed to delete expired preview %s: %s", raw_str, exc)

        if len(raw_keys) < eff_limit:
            break

    return {"deleted": deleted, "failed": failed}


def start_cancel_watchdog_thread(
    cancel_token: SubprocessCancelToken,
    is_cancelled_fn: Callable[[], bool],
    *,
    poll_interval_sec: float = WATCHDOG_POLL_INTERVAL_SEC,
) -> tuple[threading.Event, threading.Thread]:
    """Spawn a daemon thread polling `is_cancelled_fn()` every `poll_interval_sec` (0.5s) and killing FFmpeg."""
    stop_event = threading.Event()

    def _watchdog_loop() -> None:
        while not stop_event.wait(timeout=max(0.05, poll_interval_sec)):
            if cancel_token.cancelled:
                return
            try:
                hit = bool(is_cancelled_fn())
            except Exception:
                hit = False
            if hit:
                cancel_token.cancel_and_kill_all(wait_timeout_sec=2.0)
                return

    thread = threading.Thread(
        target=_watchdog_loop,
        name="lumen-timeline-cancel-watchdog",
        daemon=True,
    )
    thread.start()
    return stop_event, thread


def _active_render_media_keys(spec: TimelineSpec) -> tuple[set[str], set[str]]:
    """Return `(video_keys, active_audio_keys)` to skip downloading 100%-muted pure-audio refs in render jobs."""
    video_keys = {c.node_id for c in spec.video_clips if c.node_id}
    active_audio_keys: set[str] = set()
    for vc in spec.voice_clips:
        if not vc.muted and vc.node_id:
            active_audio_keys.add(vc.node_id)
    for sc in spec.sfx_clips:
        if not sc.muted:
            skey = sc.sfx_id if sc.source_type == "builtin_sfx" else sc.node_id
            if skey:
                active_audio_keys.add(skey)
    if spec.bgm is not None and not spec.bgm.muted:
        bkey = spec.bgm.sfx_id if spec.bgm.source_type == "builtin_sfx" else spec.bgm.node_id
        if bkey:
            active_audio_keys.add(bkey)
    return video_keys, active_audio_keys


async def _load_authorized_media_map(
    *,
    authorized_media: dict[str, dict[str, Any]],
    spec: TimelineSpec,
    tmpdir: Path,
    storage: StorageProvider,
    job_id: str,
    max_total_bytes: int | None = None,
    allow_missing: bool = False,
) -> tuple[dict[str, Path], dict[str, tuple[int, int]], bool]:
    """Download/resolve all pre-authorized media & builtin SFX into `tmpdir`.

    Returns `(media_paths, node_dim_hints, exceeded_total_budget)`.
    """
    media_paths: dict[str, Path] = {}
    dim_hints: dict[str, tuple[int, int]] = {}
    total_bytes = 0
    exceeded_budget = False
    video_keys, active_audio_keys = _active_render_media_keys(spec)

    for idx, mref in enumerate(collect_timeline_media_refs(spec)):
        if await is_job_cancel_requested(job_id):
            raise TimelineRenderCancelled("时间轴任务已取消")

        if (
            not allow_missing
            and mref.role != "video"
            and mref.key not in video_keys
            and mref.key not in active_audio_keys
        ):
            continue

        if mref.sfx_id and mref.node_id is None:
            sfx_path = resolve_sfx_path(mref.sfx_id)
            if sfx_path is None or not sfx_path.is_file():
                if allow_missing:
                    continue
                raise RuntimeError(f"找不到内置音效文件：{mref.sfx_id}")
            if exceeded_budget:
                continue
            sz = sfx_path.stat().st_size
            if max_total_bytes is not None and total_bytes + sz > max_total_bytes:
                exceeded_budget = True
                continue
            total_bytes += sz
            media_paths[mref.key] = sfx_path
            continue

        entry = authorized_media.get(mref.key)
        if not isinstance(entry, dict):
            if allow_missing:
                continue
            raise RuntimeError(f"素材未通过预授权或已离线：{mref.key}")

        hw = entry.get("width")
        hh = entry.get("height")
        if isinstance(hw, int | float) and isinstance(hh, int | float) and hw > 0 and hh > 0:
            dim_hints[mref.key] = (int(hw), int(hh))

        if exceeded_budget:
            continue

        url = str(entry.get("url") or "").strip()
        obj_key = str(entry.get("object_key") or "").strip() or None
        auth_internal = bool(entry.get("authorized_internal"))
        entry_node_type = str(entry.get("node_type") or "").strip().lower()
        mime_hint = str(entry.get("mime_type") or "").strip()
        is_image_ref = (
            mref.node_type == "image"
            or entry_node_type == "image"
            or mime_hint.lower().startswith("image/")
            or any(c.node_id == mref.key and c.media_type == "image" for c in spec.video_clips)
        )
        if is_image_ref:
            default_ext = ".png"
        elif mref.role == "video":
            default_ext = ".mp4"
        else:
            default_ext = ".mp3"
        if mime_hint:
            guessed_ext = mimetypes.guess_extension(mime_hint)
            if guessed_ext:
                default_ext = ".jpg" if guessed_ext == ".jpe" else guessed_ext

        try:
            local_p = await load_studio_media_to_path(
                url,
                tmpdir,
                filename_prefix=f"src_{idx:02d}_{_SAFE_SLUG_RE.sub('_', mref.key)[:32]}",
                default_ext=default_ext,
                storage=storage,
                object_key=obj_key,
                max_bytes=ROUGH_CUT_MAX_BYTES,
                authorized_internal=auth_internal,
            )
        except Exception as exc:
            if allow_missing:
                logger.warning(
                    "timeline_jobs: skipping unavailable media %s in bundle export: %s",
                    mref.key,
                    exc,
                )
                continue
            raise RuntimeError(f"加载素材「{entry.get('title') or mref.key}」失败：{exc}") from exc

        sz = local_p.stat().st_size
        if max_total_bytes is not None and total_bytes + sz > max_total_bytes:
            exceeded_budget = True
            continue
        total_bytes += sz
        media_paths[mref.key] = local_p

    return media_paths, dim_hints, exceeded_budget


def _reconcile_spec_video_media_types(
    spec: TimelineSpec,
    authorized_media: dict[str, Any],
) -> TimelineSpec:
    """Reconcile each video clip's `media_type` against authoritative `authorized_media[node_id].node_type`."""
    changed = False
    new_clips = []
    for vclip in spec.video_clips:
        meta = authorized_media.get(vclip.node_id)
        if isinstance(meta, dict):
            ntype = str(meta.get("node_type") or "").strip().lower()
            if ntype in ("image", "video") and vclip.media_type != ntype:
                new_clips.append(vclip.model_copy(update={"media_type": ntype}, deep=True))
                changed = True
                continue
        new_clips.append(vclip)
    if not changed:
        return spec
    reconciled = spec.model_copy(update={"video_clips": new_clips}, deep=True)
    reconciled, _ = normalize_timeline_spec(reconciled)
    reconciled, _ = resolve_timeline_anchors(reconciled)
    return reconciled


async def _finish_interrupted(job_id: str, message: str, expired_before: float | None = None) -> bool:
    state = await get_timeline_job_state(job_id)
    if not state or state.get("status") in TERMINAL_JOB_STATUSES:
        await _get_redis().zrem(JOB_DEADLINES, job_id)
        return False
    cancelled = await is_job_cancel_requested(job_id)
    saved = await save_timeline_job_state(
        {
            **state,
            "status": "cancelled" if cancelled else "failed",
            "stage": "已取消" if cancelled else "任务已中断",
            "error": None if cancelled else message,
        },
        expired_before=expired_before,
    )
    if saved.get("status") not in TERMINAL_JOB_STATUSES:
        return False
    await release_user_job_slot(state["user_id"], slot_for_job(state["kind"], state.get("quality", "final")), job_id)
    return True


async def recover_stale_timeline_jobs() -> int:
    redis = _get_redis()
    cutoff = time.time()
    expired = await redis.zrangebyscore(JOB_DEADLINES, "-inf", cutoff, start=0, num=100)
    count = 0
    for raw in expired:
        job_id = _decode_opt_str(raw)
        if not job_id:
            continue
        if hasattr(redis, "zscore"):
            deadline = await redis.zscore(JOB_DEADLINES, job_id)
            if deadline is None or deadline > cutoff:
                continue
        if await _finish_interrupted(job_id, "任务心跳已过期，请重新提交", cutoff):
            count += 1
    if count:
        logger.warning("Recovered %d interrupted timeline jobs", count)
    return count


async def _claim_job(state: dict[str, Any]) -> bool:
    """Grant the first delivery a cluster-wide media slot. Busy jobs yield ARQ threads."""
    redis = _get_redis()
    if state.get("status") != "queued":
        return False
    running = {**state, "status": "running"}
    if not hasattr(redis, "eval"):
        await save_timeline_job_state(running, publish=False)
        return True
    now = time.time()
    job_id = state["job_id"]
    claimed = await redis.eval(
        """
        local old=redis.call('GET',KEYS[1])
        if not old or cjson.decode(old).status ~= 'queued' then return 0 end
        local due=redis.call('ZSCORE',KEYS[2],ARGV[1])
        if not due or tonumber(due) <= tonumber(ARGV[2]) then return 0 end
        redis.call('ZREMRANGEBYSCORE',KEYS[3],'-inf',ARGV[2])
        if redis.call('ZCARD',KEYS[3]) >= tonumber(ARGV[3]) then return -1 end
        redis.call('ZADD',KEYS[3],ARGV[4],ARGV[1])
        redis.call('ZADD',KEYS[2],ARGV[4],ARGV[1])
        redis.call('SET',KEYS[1],ARGV[5],'EX',ARGV[6])
        return 1
        """,
        3,
        job_state_key(job_id),
        JOB_DEADLINES,
        ACTIVE_MEDIA,
        job_id,
        now,
        max(1, get_settings().timeline_max_concurrent_jobs),
        now + HEARTBEAT_SEC * 5,
        json.dumps(running, ensure_ascii=False),
        JOB_TTL_SEC,
    )
    if claimed == -1:
        raise Retry(defer=5)
    return claimed == 1


async def _renew_job(state: dict[str, Any]) -> bool:
    """Extend only the holder of a live render lease and its own user slot."""
    redis = _get_redis()
    job_id = state["job_id"]
    deadline = time.time() + HEARTBEAT_SEC * 5
    if not hasattr(redis, "eval"):
        latest = await get_timeline_job_state(job_id)
        if not latest or latest.get("status") in TERMINAL_JOB_STATUSES:
            return False
        await redis.zadd(JOB_DEADLINES, {job_id: deadline})
        return True
    slot = slot_for_job(state["kind"], state.get("quality", "final"))
    return bool(
        await redis.eval(
            """
        local old = redis.call('GET', KEYS[1])
        if not old then return 0 end
        local status = cjson.decode(old).status
        local lease=redis.call('ZSCORE',KEYS[4],ARGV[1])
        if status ~= 'running' or not lease or tonumber(lease)<=tonumber(ARGV[4]) then return 0 end
        redis.call('ZADD',KEYS[4],ARGV[2],ARGV[1])
        redis.call('ZADD',KEYS[2],ARGV[2],ARGV[1])
        if redis.call('GET',KEYS[3]) == ARGV[1] then
            redis.call('EXPIRE',KEYS[3],ARGV[3])
        end
        return 1
        """,
            4,
            job_state_key(job_id),
            JOB_DEADLINES,
            user_slot_key(state["user_id"], slot),
            ACTIVE_MEDIA,
            job_id,
            deadline,
            USER_SLOT_TTL_SEC,
            time.time(),
        )
    )


async def _require_live_job(state: dict[str, Any]) -> None:
    if not await _renew_job(state) or await is_job_cancel_requested(state["job_id"]):
        raise TimelineRenderCancelled("任务已取消或中断")


async def _heartbeat(state: dict[str, Any]) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SEC)
        try:
            if not await _renew_job(state):
                return
        except Exception:
            logger.exception("Failed to refresh timeline heartbeat for %s", state["job_id"])


def _supervise_media_job(fn):
    @wraps(fn)
    async def run(ctx, job_id, **kwargs):
        state = await get_timeline_job_state(job_id)
        if not state or not await _claim_job(state):
            return await get_timeline_job_state(job_id) or {"status": "not_found", "job_id": job_id}
        heartbeat = asyncio.create_task(_heartbeat(state))
        try:
            if not await _renew_job(state):
                return await get_timeline_job_state(job_id) or state
            return await fn(ctx, job_id, **kwargs)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(_finish_interrupted(job_id, "渲染或导出超时，或执行进程已停止，请重试"))
            except Exception:
                logger.exception("Failed to mark interrupted timeline job %s", job_id)
            raise
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

    return run


@_supervise_media_job
async def render_timeline_job(
    ctx: dict[str, Any],
    job_id: str,
    *,
    storage: StorageProvider | None = None,
    session_factory: Any = None,
) -> dict[str, Any]:
    """ARQ background worker executing 4-stage FFmpeg timeline render (`final` or 480p `proxy`)."""
    _ = ctx
    state = await get_timeline_job_state(job_id)
    if state is None:
        return {"status": "not_found", "job_id": job_id}
    if state.get("status") in TERMINAL_JOB_STATUSES:
        return state

    user_id = str(state.get("user_id") or "")
    canvas_id = str(state.get("canvas_id") or "")
    quality: Literal["final", "proxy"] = "proxy" if state.get("quality") == "proxy" else "final"
    save_mode: Literal["update_node", "new_node", "export_only"] = (
        state.get("save_mode") if state.get("save_mode") in ("update_node", "new_node", "export_only") else "new_node"
    )
    slot = slot_for_job("render", quality)
    store = storage or get_storage_provider()
    uploaded_keys: list[str] = []
    temp_files = contextlib.ExitStack()

    try:
        if await is_job_cancel_requested(job_id):
            state = {**state, "status": "cancelled", "stage": "已取消"}
            return await save_timeline_job_state(state, publish=True)

        payload = await get_timeline_job_payload(job_id)
        if payload is None:
            raise RuntimeError("渲染任务载荷已过期或丢失，请重新提交渲染")

        raw_spec = payload.get("timeline_spec")
        spec, _ = normalize_timeline_spec(raw_spec or {})
        spec, _ = resolve_timeline_anchors(spec)
        authorized_media = dict(payload.get("authorized_media") or {})
        spec = _reconcile_spec_video_media_types(spec, authorized_media)
        target_node_id = payload.get("target_node_id")
        base_revision = payload.get("base_revision")
        if base_revision is not None:
            base_revision = int(base_revision)
        raw_title = str(payload.get("title") or "").strip()
        if "explicit_title" in payload:
            raw_exp = payload.get("explicit_title")
            explicit_title = bool(raw_exp.strip() if isinstance(raw_exp, str) else raw_exp)
        else:
            explicit_title = bool(raw_title)
        title = (raw_title[:200] if raw_title else "") or "分镜精剪成片"
        thumbnail_url_hint = str(payload.get("thumbnail_url_hint") or "")
        raw_fb = payload.get("fallback_pos")
        fallback_pos = (
            (float(raw_fb[0]), float(raw_fb[1])) if isinstance(raw_fb, list | tuple) and len(raw_fb) == 2 else None
        )

        state = {
            **state,
            "status": "running",
            "progress": 2,
            "stage": "加载媒体素材",
        }
        saved = await save_timeline_job_state(state, publish=True)
        if saved.get("status") in TERMINAL_JOB_STATUSES:
            return saved

        loop = asyncio.get_running_loop()
        cancel_token = SubprocessCancelToken()

        def _sync_check_cancel() -> bool:
            try:
                fut = asyncio.run_coroutine_threadsafe(is_job_cancel_requested(job_id), loop)
                return bool(fut.result(timeout=1.5))
            except Exception:
                return False

        base_running_state = dict(state)
        last_reported_pct = 2
        last_report_ts = 0.0
        progress_closed = False
        last_progress_fut: concurrent.futures.Future[Any] | None = None

        async def _save_progress_if_open(snap: dict[str, Any]) -> None:
            if progress_closed or cancel_token.cancelled:
                return
            await save_timeline_job_state(snap, publish=True)

        def _on_progress(pct: int, stage_txt: str) -> None:
            nonlocal last_reported_pct, last_report_ts, last_progress_fut
            if progress_closed or cancel_token.cancelled:
                return
            if last_progress_fut is not None and not last_progress_fut.done():
                return
            # Cap renderer progress to 92% before upload/DB persist completes
            mapped_pct = min(92, max(last_reported_pct, int(round(5 + pct * 0.87))))
            now_m = time.monotonic()
            if mapped_pct == last_reported_pct and (now_m - last_report_ts) < 0.4:
                return
            last_reported_pct = mapped_pct
            last_report_ts = now_m
            snap = {
                **base_running_state,
                "status": "running",
                "progress": mapped_pct,
                "stage": stage_txt,
            }
            with contextlib.suppress(Exception):
                if not progress_closed:
                    last_progress_fut = asyncio.run_coroutine_threadsafe(
                        _save_progress_if_open(snap),
                        loop,
                    )

        stop_ev, watchdog = start_cancel_watchdog_thread(
            cancel_token,
            _sync_check_cancel,
            poll_interval_sec=WATCHDOG_POLL_INTERVAL_SEC,
        )
        try:
            tmpdir_str = temp_files.enter_context(tempfile.TemporaryDirectory(prefix="lumen_tl_render_"))
            tmpdir = Path(tmpdir_str)
            try:
                media_paths, dim_hints, _ = await _load_authorized_media_map(
                    authorized_media=authorized_media,
                    spec=spec,
                    tmpdir=tmpdir,
                    storage=store,
                    job_id=job_id,
                )
                try:
                    render_res = await asyncio.to_thread(
                        render_timeline_media_sync,
                        spec=spec,
                        media_paths=media_paths,
                        work_dir=tmpdir / "work",
                        quality=quality,
                        progress_cb=_on_progress,
                        cancel_token=cancel_token,
                        node_dim_hints=dim_hints,
                    )
                finally:
                    progress_closed = True
                    if last_progress_fut is not None:
                        with contextlib.suppress(Exception):
                            await asyncio.wrap_future(last_progress_fut)
                    state = {
                        **state,
                        "progress": max(int(state.get("progress") or 0), last_reported_pct),
                    }
                if cancel_token.cancelled or await is_job_cancel_requested(job_id):
                    raise TimelineRenderCancelled("时间轴渲染已取消")
            finally:
                progress_closed = True
                if last_progress_fut is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wrap_future(last_progress_fut)
                stop_ev.set()
                if cancel_token.has_active_procs():
                    await asyncio.to_thread(cancel_token.cancel_and_kill_all, 2.0)
        finally:
            stop_ev.set()
            await asyncio.to_thread(watchdog.join, 1.5)

        if cancel_token.cancelled or await is_job_cancel_requested(job_id):
            raise TimelineRenderCancelled("时间轴渲染已取消")

        state = {**state, "status": "running", "progress": 95, "stage": "上传成片文件"}
        saved = await save_timeline_job_state(state, publish=True)
        if saved.get("status") in TERMINAL_JOB_STATUSES:
            return saved

        qc = dict(render_res.qc)
        qc_warnings = list(qc.get("warnings") or [])
        notice: str | None = None

        if quality == "proxy":
            preview_key = store.build_object_key(
                category=f"previews/timeline/{canvas_id}",
                filename="preview_480p.mp4",
                content_type="video/mp4",
            )
            await register_preview_object_key(preview_key)
            stored_prev = await upload_media_file(
                store,
                render_res.path,
                object_key=preview_key,
                content_type="video/mp4",
            )
            uploaded_keys.append(stored_prev.object_key)
            if await is_job_cancel_requested(job_id):
                await cleanup_orphan_storage_keys(store, uploaded_keys)
                uploaded_keys.clear()
                raise TimelineRenderCancelled("时间轴渲染已取消")

            await _require_live_job(state)
            result_obj: dict[str, Any] = {
                "url": stored_prev.public_url,
                "node_id": None,
                "duration_sec": render_res.duration_sec,
                "width": render_res.width,
                "height": render_res.height,
                "ratio": render_res.ratio,
                "qc": qc,
                "spec_overwritten": False,
                "base_revision": base_revision,
                "target_deleted_fallback": False,
                "revision": None,
                "notice": None,
            }
        else:
            if await is_job_cancel_requested(job_id):
                raise TimelineRenderCancelled("时间轴渲染已取消")
            factory = session_factory or get_session_factory()
            async with factory() as db:
                persisted = await persist_timeline_render_result(
                    db=db,
                    canvas_id=canvas_id,
                    requester_user_id=user_id,
                    mp4_bytes=render_res.path,
                    duration_sec=render_res.duration_sec,
                    width=render_res.width,
                    height=render_res.height,
                    ratio=render_res.ratio,
                    spec=spec,
                    save_mode=save_mode,
                    target_node_id=target_node_id,
                    base_revision=base_revision,
                    title=title,
                    prompt_desc=f"时间轴精剪合成（共 {len(spec.video_clips)} 镜 · {render_res.ratio}）",
                    thumbnail_url_hint=thumbnail_url_hint,
                    fallback_pos=fallback_pos,
                    object_category_suffix="timeline_renders",
                    filename="timeline.mp4",
                    summary_prefix="成片",
                    update_existing_title=bool(explicit_title),
                    expected_title=payload.get("expected_title"),
                    storage=store,
                    commit=True,
                    publish_sse=True,
                    before_commit=lambda: _require_live_job(state),
                )

            if persisted["target_deleted_fallback"]:
                msg = "原目标成片节点在排队期间已被删除，已自动为您新建成片节点"
                qc_warnings.append(msg)
                notice = msg
            elif save_mode == "update_node" and not persisted["spec_overwritten"]:
                rev_lbl = f"r{base_revision}" if base_revision is not None else "历史草稿"
                msg = f"成片基于 {rev_lbl} 生成，当前更新的草稿未被覆盖"
                qc_warnings.append(msg)
                notice = msg
            qc["warnings"] = list(dict.fromkeys(qc_warnings))

            result_obj = {
                "url": persisted["url"],
                "node_id": persisted["node_id"],
                "duration_sec": render_res.duration_sec,
                "width": render_res.width,
                "height": render_res.height,
                "ratio": render_res.ratio,
                "qc": qc,
                "spec_overwritten": bool(persisted["spec_overwritten"]),
                "base_revision": base_revision,
                "target_deleted_fallback": bool(persisted["target_deleted_fallback"]),
                "revision": persisted["revision"],
                "notice": notice,
            }

        state = {
            **state,
            "status": "done",
            "progress": 100,
            "stage": "渲染完成",
            "result": result_obj,
            "error": None,
        }
        return await save_timeline_job_state(state, publish=True)

    except asyncio.CancelledError:
        if uploaded_keys:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        raise
    except TimelineRenderCancelled:
        if uploaded_keys:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        state = {
            **state,
            "status": "cancelled",
            "stage": "已取消",
            "error": None,
        }
        return await save_timeline_job_state(state, publish=True)
    except Exception as exc:
        logger.warning("timeline_jobs: render_timeline_job %s failed: %s", job_id, exc)
        if uploaded_keys:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        state = {
            **state,
            "status": "failed",
            "stage": "渲染失败",
            "error": str(exc)[:500] or "时间轴渲染失败",
        }
        return await save_timeline_job_state(state, publish=True)
    finally:
        try:
            temp_files.close()
        finally:
            await release_user_job_slot(user_id, slot, job_id)


def _build_bundle_readme(*, project_name: str, degraded_no_media: bool) -> str:
    lines = [
        f"Lumen Timeline Studio 工程包 — {project_name}",
        "=" * 56,
        "",
        "包含内容：",
        "- project.fcpxml : FCPXML 1.10 时间轴工程文件（相对媒体路径 ./media/*）",
        "- subtitles.srt  : UTF-8 标准字幕文件",
        "- media/         : 原始视频、配音、音效与配乐文件"
        if not degraded_no_media
        else "- media/         : [已省略] 源媒体总大小超过 1GB 上限，仅导出 XML 与 SRT",
        "",
        "兼容说明：",
        "- 原生支持：DaVinci Resolve（文件 -> 导入 -> 时间线）与 Apple Final Cut Pro（文件 -> 导入 -> XML）。",
        "- 请先将整个 ZIP 解压到同一本地文件夹后再导入 project.fcpxml，使 NLE 能自动关联 ./media/ 下的素材。",
        "- Adobe Premiere Pro 使用 FCP7 XML（xmeml），不直接支持 FCPXML 1.10（可先经 DaVinci Resolve 中转）。",
        "- 剪映暂不支持可靠的外部多轨 XML 工程导入，可直接导入 media/ 素材与 subtitles.srt。",
        "",
    ]
    return "\n".join(lines)


@_supervise_media_job
async def export_timeline_bundle_job(
    ctx: dict[str, Any],
    job_id: str,
    *,
    storage: StorageProvider | None = None,
) -> dict[str, Any]:
    """ARQ background worker packaging FCPXML 1.10 + localized `./media/*` + `subtitles.srt` into a ZIP."""
    _ = ctx
    state = await get_timeline_job_state(job_id)
    if state is None:
        return {"status": "not_found", "job_id": job_id}
    if state.get("status") in TERMINAL_JOB_STATUSES:
        return state

    user_id = str(state.get("user_id") or "")
    canvas_id = str(state.get("canvas_id") or "")
    slot = slot_for_job("bundle", str(state.get("quality") or "final"))
    store = storage or get_storage_provider()
    uploaded_keys: list[str] = []

    try:
        if await is_job_cancel_requested(job_id):
            state = {**state, "status": "cancelled", "stage": "已取消"}
            return await save_timeline_job_state(state, publish=True)

        payload = await get_timeline_job_payload(job_id)
        if payload is None:
            raise RuntimeError("导出任务载荷已过期或丢失，请重新提交")

        spec, _ = normalize_timeline_spec(payload.get("timeline_spec") or {})
        spec, _ = resolve_timeline_anchors(spec)
        authorized_media = dict(payload.get("authorized_media") or {})
        spec = _reconcile_spec_video_media_types(spec, authorized_media)
        project_name = str(payload.get("title") or "Lumen 成片工程")

        state = {**state, "status": "running", "progress": 10, "stage": "收集工程素材"}
        saved = await save_timeline_job_state(state, publish=True)
        if saved.get("status") in TERMINAL_JOB_STATUSES:
            return saved

        loop = asyncio.get_running_loop()
        cancel_token = SubprocessCancelToken()

        def _sync_check_cancel() -> bool:
            try:
                fut = asyncio.run_coroutine_threadsafe(is_job_cancel_requested(job_id), loop)
                return bool(fut.result(timeout=1.5))
            except Exception:
                return False

        stop_ev, watchdog = start_cancel_watchdog_thread(cancel_token, _sync_check_cancel)
        try:
            with tempfile.TemporaryDirectory(prefix="lumen_tl_bundle_") as tmpdir_str:
                tmpdir = Path(tmpdir_str)
                dl_dir = tmpdir / "dl"
                dl_dir.mkdir(parents=True, exist_ok=True)
                media_paths, dim_hints, exceeded_budget = await _load_authorized_media_map(
                    authorized_media=authorized_media,
                    spec=spec,
                    tmpdir=dl_dir,
                    storage=store,
                    job_id=job_id,
                    max_total_bytes=BUNDLE_MAX_MEDIA_BYTES,
                    allow_missing=True,
                )

                state = {**state, "status": "running", "progress": 60, "stage": "生成 FCPXML 与打包"}
                saved = await save_timeline_job_state(state, publish=True)
                if saved.get("status") in TERMINAL_JOB_STATUSES:
                    return saved

                def _build_zip_sync() -> tuple[Path, bool]:
                    ff_exe = imageio_ffmpeg.get_ffmpeg_exe()
                    fcpxml_media: dict[str, dict[str, Any]] = {}
                    zip_files_to_embed: list[tuple[str, Path]] = []

                    for idx, mref in enumerate(collect_timeline_media_refs(spec)):
                        if cancel_token.cancelled:
                            raise TimelineRenderCancelled("导出任务已取消")
                        src_p = media_paths.get(mref.key)
                        src_exists = src_p is not None and src_p.is_file()
                        raw_meta = authorized_media.get(mref.key)
                        has_authorized_meta = isinstance(raw_meta, dict)
                        meta_entry = raw_meta if has_authorized_meta else {}

                        sfx_entry = resolve_sfx(mref.sfx_id) if (mref.sfx_id and mref.node_id is None) else None
                        sfx_disk_p = resolve_sfx_path(mref.sfx_id) if (mref.sfx_id and mref.node_id is None) else None
                        has_online_sfx = sfx_disk_p is not None and sfx_disk_p.is_file()

                        # Distinguish truly offline/missing refs (omit from `fcpxml_media` -> `<gap>` / skip audio)
                        # from online refs omitted due to `exceeded_budget=True` (keep metadata in `fcpxml_media`).
                        if not src_exists and not (exceeded_budget and (has_authorized_meta or has_online_sfx)):
                            continue

                        entry_node_type = str(meta_entry.get("node_type") or "").strip().lower()
                        is_image_ref = (
                            mref.node_type == "image"
                            or entry_node_type == "image"
                            or str(meta_entry.get("mime_type") or "").strip().lower().startswith("image/")
                            or any(c.node_id == mref.key and c.media_type == "image" for c in spec.video_clips)
                        )
                        ext = (
                            (src_p.suffix.lower() if src_exists and src_p is not None else "")
                            or (sfx_disk_p.suffix.lower() if has_online_sfx and sfx_disk_p is not None else "")
                            or (".png" if is_image_ref else (".mp4" if mref.role == "video" else ".mp3"))
                        )
                        slug = _SAFE_SLUG_RE.sub("_", mref.key.replace("sfx://", "sfx_")).strip("_")[:36] or f"m{idx}"
                        rel_path = f"media/{idx + 1:02d}_{slug}{ext}"

                        has_audio = False if is_image_ref else True
                        dur = (
                            0.0
                            if is_image_ref
                            else float(
                                meta_entry.get("duration_sec")
                                or (sfx_entry.duration_sec if sfx_entry is not None else 0.0)
                                or 0.0
                            )
                        )
                        vw, vh = dim_hints.get(mref.key, (0, 0))
                        if src_exists and src_p is not None:
                            ha, p_dur, pw, ph = _probe_clip_details_sync(ff_exe, src_p)
                            if not is_image_ref:
                                has_audio = ha if mref.role == "video" else True
                                if p_dur > 0:
                                    dur = p_dur
                            if pw > 0 and ph > 0:
                                vw, vh = pw, ph
                            if not exceeded_budget:
                                zip_files_to_embed.append((rel_path, src_p))

                        fcpxml_media[mref.key] = {
                            "rel_path": f"./{rel_path}",
                            "duration_sec": None if is_image_ref else (dur if dur > 0 else None),
                            "width": vw or None,
                            "height": vh or None,
                            "has_audio": False if is_image_ref else has_audio,
                            "media_type": "image" if is_image_ref else mref.role,
                            "name": str(
                                meta_entry.get("title") or (sfx_entry.title if sfx_entry is not None else "") or slug
                            ),
                        }

                    fcpxml_str = export_timeline_to_fcpxml(
                        spec,
                        fcpxml_media,
                        project_name=project_name,
                    )
                    srt_str = (
                        serialize_cues_to_srt(spec.subtitle.cues)
                        if (spec.subtitle is not None and spec.subtitle.cues)
                        else ""
                    )
                    readme_str = _build_bundle_readme(
                        project_name=project_name,
                        degraded_no_media=exceeded_budget,
                    )

                    zip_path = tmpdir / "timeline_bundle.zip"
                    with zipfile.ZipFile(zip_path, mode="w") as zf:
                        zf.writestr(
                            "project.fcpxml",
                            fcpxml_str.encode("utf-8"),
                            compress_type=zipfile.ZIP_DEFLATED,
                        )
                        zf.writestr(
                            "subtitles.srt",
                            srt_str.encode("utf-8"),
                            compress_type=zipfile.ZIP_DEFLATED,
                        )
                        zf.writestr(
                            "README.txt",
                            readme_str.encode("utf-8"),
                            compress_type=zipfile.ZIP_DEFLATED,
                        )
                        if not exceeded_budget:
                            for arc_name, disk_p in zip_files_to_embed:
                                if cancel_token.cancelled:
                                    raise TimelineRenderCancelled("导出任务已取消")
                                zf.write(disk_p, arcname=arc_name, compress_type=zipfile.ZIP_STORED)
                    return zip_path, exceeded_budget

                archive, degraded = await asyncio.to_thread(_build_zip_sync)
                if cancel_token.cancelled or await is_job_cancel_requested(job_id):
                    raise TimelineRenderCancelled("导出任务已取消")
                await _require_live_job(state)
                zip_key = store.build_object_key(
                    category=f"previews/timeline_bundles/{canvas_id}",
                    filename="timeline_project.zip",
                    content_type="application/zip",
                )
                await register_preview_object_key(zip_key)
                stored_zip = await upload_media_file(store, archive, object_key=zip_key, content_type="application/zip")
                uploaded_keys.append(stored_zip.object_key)
        finally:
            stop_ev.set()
            await asyncio.to_thread(watchdog.join, 1.5)

        if await is_job_cancel_requested(job_id):
            await cleanup_orphan_storage_keys(store, uploaded_keys)
            uploaded_keys.clear()
            raise TimelineRenderCancelled("导出任务已取消")

        await _require_live_job(state)

        state = {
            **state,
            "status": "done",
            "progress": 100,
            "stage": "工程包已就绪",
            "result": {
                "url": stored_zip.public_url,
                "node_id": None,
                "size_bytes": stored_zip.size,
                "degraded_no_media": degraded,
            },
            "error": None,
        }
        return await save_timeline_job_state(state, publish=True)

    except asyncio.CancelledError:
        if uploaded_keys:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        raise
    except TimelineRenderCancelled:
        if uploaded_keys:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        state = {**state, "status": "cancelled", "stage": "已取消", "error": None}
        return await save_timeline_job_state(state, publish=True)
    except Exception as exc:
        logger.warning("timeline_jobs: export_timeline_bundle_job %s failed: %s", job_id, exc)
        if uploaded_keys:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        state = {
            **state,
            "status": "failed",
            "stage": "导出失败",
            "error": str(exc)[:500] or "工程包导出失败",
        }
        return await save_timeline_job_state(state, publish=True)
    finally:
        await release_user_job_slot(user_id, slot, job_id)
