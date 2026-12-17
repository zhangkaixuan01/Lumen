"""Voice cloning reference audio preprocessing, Redis-locked deduplication, and enrollment cache service.

Guarantees:
1. Reference audio is gently silence-trimmed, duration-checked (`>= 3.0s`, best `15.0s` window if `> 20.0s`),
   resampled to `24000 Hz · mono · 16-bit PCM WAV` (`< 5MB`), and fingerprinted with SHA-256.
2. Strict Team BYOK isolation: EVERY cache lookup and enrollment is scoped to
   `UserVoiceClone.user_id == requester_user_id`; another user's `vendor_voice_id` is NEVER reused.
3. Redis distributed lock on `(user_id, provider, target_model, sha256)` — plus serial slot lock
   on `(user_id, speaker_id)` for Volcengine ICL 2.0 — prevents duplicate enrollments and race overwrites.
4. Independent `voice_enroll` usage audit log via `record_completed_audit` without touching or clobbering
   any active `current_audit_handle_var`.
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import hashlib
import io
import logging
import math
import subprocess
import tempfile
import time
import uuid
import wave
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import imageio_ffmpeg
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.database import release_readonly_tx
from app.core.redis import _get_eval_redis_sandbox, get_redis
from app.models.base import generate_id
from app.models.voice_clone import UserVoiceClone
from app.providers.dashscope.audio import (
    DashScopeAudioProvider,
    is_cosyvoice_model,
    is_qwen_tts_vc_model,
    normalize_dashscope_audio_model_id,
)
from app.providers.registry import ModelRegistry
from app.providers.volcengine.audio import (
    SEED_ICL_2_0_MODEL_ID,
    VolcengineAudioProvider,
    is_seed_icl_2_0_model,
)
from app.services.usage_audit import record_completed_audit
from app.storage.base import StorageProvider, _is_public_http_url

logger = logging.getLogger(__name__)

VOICE_CLONE_SAMPLE_RATE = 24000
VOICE_CLONE_MIN_DURATION_SEC = 3.0
VOICE_CLONE_MAX_DURATION_SEC = 20.0
VOICE_CLONE_BEST_WINDOW_SEC = 15.0
VOICE_CLONE_MAX_WAV_BYTES = 5 * 1024 * 1024
VOLCENGINE_ICL_MAX_TRAIN_COUNT = 10

class _LocalLockEntry:
    __slots__ = ("lock", "waiters")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiters = 0


_LOCAL_FALLBACK_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _LocalLockEntry]] = (
    WeakKeyDictionary()
)
_PENDING_FAIL_CLEANUP_TASKS: set[asyncio.Task[Any]] = set()
_STALE_ENROLLING_FALLBACK_AGE_SECONDS = 360


def _resolve_isolated_async_engine(db: AsyncSession) -> AsyncEngine | None:
    """Resolve an `AsyncEngine` from `db` so failure cleanup can use an isolated short-lived session."""
    bind = getattr(db, "bind", None)
    if isinstance(bind, AsyncEngine):
        return bind
    try:
        sync_bind = db.get_bind()
    except Exception:
        return None
    if isinstance(sync_bind, Engine):
        return AsyncEngine(sync_bind)
    sync_engine = getattr(sync_bind, "engine", None)
    if isinstance(sync_engine, Engine):
        return AsyncEngine(sync_engine)
    return None


class VoiceCloneOverwriteConfirmRequiredError(ValueError):
    """Raised when enrolling new audio into an already-trained Volcengine ICL 2.0 `S_...` slot without confirmation."""

    def __init__(
        self,
        *,
        speaker_id: str,
        train_count: int,
        max_train_count: int = VOLCENGINE_ICL_MAX_TRAIN_COUNT,
        existing_name: str = "",
    ) -> None:
        self.speaker_id = speaker_id
        self.train_count = train_count
        self.max_train_count = max_train_count
        self.remaining_train_count = max(0, max_train_count - train_count)
        self.existing_name = existing_name
        super().__init__(
            f"音色槽位 `{speaker_id}` 已训练过"
            + (f"「{existing_name}」" if existing_name else "")
            + f"（已用 {train_count}/{max_train_count} 次覆写额度，剩余 {self.remaining_train_count} 次）。"
            "覆写将消耗 1 次训练额度并替换该槽位原音色，请传 `confirm_overwrite=true` 确认继续。"
        )


def _read_wav_pcm16_mono_info(wav_path: Path) -> tuple[int, int, float]:
    """Return `(sample_rate, nframes, duration_sec)` for a WAV file."""
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        nf = wf.getnframes()
        dur = (nf / float(sr)) if sr > 0 else 0.0
        return sr, nf, dur


def _select_best_pcm16_window_bytes(
    wav_bytes: bytes,
    *,
    window_sec: float = VOICE_CLONE_BEST_WINDOW_SEC,
) -> tuple[bytes, float]:
    """Select the highest speech-energy contiguous `window_sec` slice from a 24kHz mono 16-bit PCM WAV."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        nch = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        nframes = wf.getnframes()
        raw_pcm = wf.readframes(nframes)

    if nch != 1 or sampwidth != 2 or sr <= 0:
        raise ValueError("音频预处理结果格式异常（需为单声道 16-bit PCM WAV）")

    win_frames = int(round(window_sec * sr))
    if nframes <= win_frames:
        return wav_bytes, nframes / float(sr)

    samples = array.array("h")
    samples.frombytes(raw_pcm[: nframes * 2])

    # Score every 1-second block by RMS energy (penalizing hard clipping > 31500)
    block_frames = sr
    num_blocks = max(1, len(samples) // block_frames)
    block_scores: list[float] = []
    for b_idx in range(num_blocks):
        seg = samples[b_idx * block_frames : (b_idx + 1) * block_frames]
        if not seg:
            block_scores.append(0.0)
            continue
        # Subsample every 4th sample for speed (6000 pts/sec is plenty for speech RMS)
        sq_sum = 0.0
        clipped = 0
        count = 0
        for val in seg[::4]:
            av = abs(val)
            sq_sum += float(val) * float(val)
            if av >= 31500:
                clipped += 1
            count += 1
        rms = math.sqrt(sq_sum / max(1, count))
        clip_penalty = 0.7 if (clipped / max(1, count)) > 0.05 else 1.0
        block_scores.append(rms * clip_penalty)

    win_blocks = max(1, int(round(window_sec)))
    best_start_block = 0
    if len(block_scores) > win_blocks:
        cur_sum = sum(block_scores[:win_blocks])
        best_sum = cur_sum
        for idx in range(1, len(block_scores) - win_blocks + 1):
            cur_sum += block_scores[idx + win_blocks - 1] - block_scores[idx - 1]
            if cur_sum > best_sum:
                best_sum = cur_sum
                best_start_block = idx

    start_frame = min(best_start_block * block_frames, max(0, nframes - win_frames))
    end_frame = min(nframes, start_frame + win_frames)
    sliced_pcm = raw_pcm[start_frame * 2 : end_frame * 2]

    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(sr)
        out_wf.writeframes(sliced_pcm)
    out_bytes = out_buf.getvalue()
    actual_dur = (end_frame - start_frame) / float(sr)
    return out_bytes, actual_dur


def prepare_voice_clone_sample_sync(
    ffmpeg_exe: str,
    in_path: Path,
    work_dir: Path,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> tuple[bytes, float, str]:
    """Normalize any audio/video input into a clean `24000 Hz mono 16-bit PCM WAV` (<5MB) for voice cloning.

    - Optionally slices `[start_sec, end_sec]`.
    - Applies gentle leading/trailing silence trimming (`-45dB`) without clipping speech starts.
    - Verifies duration `>= 3.0s` (raises clear Chinese `ValueError` otherwise).
    - Selects the best `15.0s` speech-energy window if `> 20.0s`.
    - Computes SHA-256 hex digest of the final WAV bytes.

    Returns `(wav_bytes, actual_dur_sec, sha256_hex)`.
    """
    exe = (ffmpeg_exe or "").strip() or imageio_ffmpeg.get_ffmpeg_exe()
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_wav_path = work_dir / "vc_raw_24k.wav"
    trimmed_wav_path = work_dir / "vc_trimmed_24k.wav"

    slice_args: list[str] = []
    if start_sec is not None and start_sec > 0:
        slice_args.extend(["-ss", f"{float(start_sec):.3f}"])
    if end_sec is not None:
        st = float(start_sec or 0.0)
        if end_sec <= st:
            raise ValueError("裁剪结束时间必须大于开始时间")
        slice_args.extend(["-t", f"{(float(end_sec) - st):.3f}"])
    else:
        slice_args.extend(["-t", "120.000"])

    # Step 1: decode & resample to 24kHz mono 16-bit PCM WAV
    base_cmd = [
        exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *slice_args,
        "-i",
        str(in_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(VOICE_CLONE_SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        str(raw_wav_path),
    ]
    try:
        proc_raw = subprocess.run(
            base_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("参考音频预处理解码超时，请检查音频文件是否过大或已损坏") from exc

    if proc_raw.returncode != 0 or not raw_wav_path.is_file() or raw_wav_path.stat().st_size <= 44:
        err_snip = (proc_raw.stderr or "").strip()[:200]
        raise ValueError(
            "参考音频无法解码或不包含有效音轨，请提供标准的 WAV/MP3/M4A 清晰人声音频"
            + (f"（{err_snip}）" if err_snip else "")
        )

    _, _, raw_dur = _read_wav_pcm16_mono_info(raw_wav_path)

    # Step 2: gentle leading/trailing silence trim so speech starts aren't clipped
    silence_filter = (
        "silenceremove=start_periods=1:start_duration=0.1:start_threshold=-45dB:detection=peak,"
        "areverse,"
        "silenceremove=start_periods=1:start_duration=0.15:start_threshold=-45dB:detection=peak,"
        "areverse"
    )
    trim_cmd = [
        exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(raw_wav_path),
        "-af",
        silence_filter,
        "-ac",
        "1",
        "-ar",
        str(VOICE_CLONE_SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        str(trimmed_wav_path),
    ]
    chosen_wav_path = raw_wav_path
    chosen_dur = raw_dur
    try:
        proc_trim = subprocess.run(
            trim_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        if (
            proc_trim.returncode == 0
            and trimmed_wav_path.is_file()
            and trimmed_wav_path.stat().st_size > 44
        ):
            _, _, trimmed_dur = _read_wav_pcm16_mono_info(trimmed_wav_path)
            if trimmed_dur >= VOICE_CLONE_MIN_DURATION_SEC:
                chosen_wav_path = trimmed_wav_path
                chosen_dur = trimmed_dur
            elif raw_dur < VOICE_CLONE_MIN_DURATION_SEC:
                chosen_dur = trimmed_dur
    except Exception:
        chosen_wav_path = raw_wav_path
        chosen_dur = raw_dur

    # Step 3: verify minimum 3.0s duration
    if chosen_dur < VOICE_CLONE_MIN_DURATION_SEC - 1e-3:
        raise ValueError(
            f"声音复刻参考音频有效时长不足 3 秒（当前仅 {chosen_dur:.1f} 秒），"
            "请提供 3~20 秒清晰连续的人声音频后重试"
        )

    wav_bytes = chosen_wav_path.read_bytes()
    actual_dur = chosen_dur

    # Step 4: if > 20.0s, pick best 15.0s speech-energy window
    if actual_dur > VOICE_CLONE_MAX_DURATION_SEC:
        wav_bytes, actual_dur = _select_best_pcm16_window_bytes(
            wav_bytes, window_sec=VOICE_CLONE_BEST_WINDOW_SEC
        )

    if len(wav_bytes) > VOICE_CLONE_MAX_WAV_BYTES:
        actual_mb = round(len(wav_bytes) / (1024 * 1024), 2)
        raise ValueError(
            f"预处理后的参考音频体积（{actual_mb} MB）超过 5 MB 限制，请缩短参考音频至 15 秒以内"
        )

    sha256_hex = hashlib.sha256(wav_bytes).hexdigest()
    return wav_bytes, round(float(actual_dur), 2), sha256_hex


def _checkout_local_lock(key: str) -> tuple[dict[str, _LocalLockEntry], _LocalLockEntry]:
    loop = asyncio.get_running_loop()
    bucket = _LOCAL_FALLBACK_LOCKS.get(loop)
    if bucket is None:
        bucket = {}
        _LOCAL_FALLBACK_LOCKS[loop] = bucket
    entry = bucket.get(key)
    if entry is None:
        if len(bucket) >= 256:
            for k, v in list(bucket.items()):
                if v.waiters <= 0 and not v.lock.locked():
                    bucket.pop(k, None)
        entry = _LocalLockEntry()
        bucket[key] = entry
    entry.waiters += 1
    return bucket, entry


@contextlib.asynccontextmanager
async def _acquire_distributed_lock(
    lock_key: str,
    *,
    ttl_seconds: int = 120,
    wait_timeout_seconds: float = 45.0,
) -> AsyncIterator[bool]:
    """Acquire a Redis distributed lock with safe fallback to per-loop asyncio.Lock when Redis is offline.

    Yields `True` when backed by a Redis/sandbox distributed lock, `False` when using local fallback.
    """
    token = str(uuid.uuid4())
    sb = _get_eval_redis_sandbox()

    if sb is not None:
        deadline = time.monotonic() + wait_timeout_seconds
        while True:
            if await sb.set(lock_key, token, nx=True, ex=ttl_seconds):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("音色复刻并发排队超时，请稍后重试")
            await asyncio.sleep(0.1)
        try:
            yield True
        finally:
            with contextlib.suppress(Exception):
                cur = await sb.get(lock_key)
                if cur is not None and str(cur) == token:
                    await sb.delete(lock_key)
        return

    used_redis = False
    redis_client = None
    try:
        redis_client = get_redis()
        deadline = time.monotonic() + wait_timeout_seconds
        while True:
            acquired = await redis_client.set(lock_key, token, nx=True, ex=ttl_seconds)
            if acquired:
                used_redis = True
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("当前音色正在注册中，并发等待超时，请稍后重试")
            await asyncio.sleep(0.25)
    except RuntimeError:
        raise
    except Exception as exc:
        logger.debug("Redis unavailable for voice clone lock %s, falling back to local lock: %s", lock_key, exc)
        used_redis = False

    if used_redis and redis_client is not None:
        try:
            yield True
        finally:
            release_script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            else
                return 0
            end
            """
            with contextlib.suppress(Exception):
                await redis_client.eval(release_script, 1, lock_key, token)
        return

    bucket, entry = _checkout_local_lock(lock_key)
    acquired = False
    try:
        try:
            await asyncio.wait_for(entry.lock.acquire(), timeout=wait_timeout_seconds)
            acquired = True
        except TimeoutError as exc:
            raise RuntimeError("同音色正在复刻注册中，请稍后重试") from exc
        yield False
    finally:
        if acquired:
            entry.lock.release()
        entry.waiters -= 1
        if entry.waiters <= 0 and not entry.lock.locked() and bucket.get(lock_key) is entry:
            bucket.pop(lock_key, None)


def _normalize_enroll_provider_and_model(
    provider_name: str, target_model: str
) -> tuple[str, str]:
    prov = (provider_name or "").strip().lower()
    if prov == "bailian":
        prov = "dashscope"
    if prov == "dashscope":
        return "dashscope", normalize_dashscope_audio_model_id(target_model)
    if prov == "volcengine" or is_seed_icl_2_0_model(target_model):
        return "volcengine", SEED_ICL_2_0_MODEL_ID
    raise ValueError(f"不支持的声音复刻厂商或模型：{provider_name}:{target_model}")


async def _find_cached_ready_clone(
    db: AsyncSession,
    *,
    requester_user_id: str,
    provider: str,
    target_model: str,
    sha256_hex: str,
    speaker_id: str | None = None,
) -> UserVoiceClone | None:
    """Strictly user-scoped DB cache lookup (NEVER crosses `user_id` boundaries)."""
    stmt = select(UserVoiceClone).where(
        UserVoiceClone.user_id == requester_user_id,
        UserVoiceClone.provider == provider,
        UserVoiceClone.target_model == target_model,
        UserVoiceClone.source_audio_sha256 == sha256_hex,
        UserVoiceClone.status == "ready",
    )
    clean_speaker = (speaker_id or "").strip()
    if provider == "volcengine" and clean_speaker:
        stmt = stmt.where(UserVoiceClone.vendor_voice_id == clean_speaker)
    stmt = (
        stmt.execution_options(populate_existing=True)
        .order_by(UserVoiceClone.updated_at.desc())
        .limit(1)
    )
    row = await db.scalar(stmt)
    if row is None:
        return None
    if not (row.vendor_voice_id or "").strip():
        return None
    if provider == "volcengine" and clean_speaker and row.vendor_voice_id.strip() != clean_speaker:
        return None
    return row


async def resolve_or_enroll_voice_clone(
    *,
    db: AsyncSession,
    requester_user_id: str,
    models: ModelRegistry,
    provider_name: str,
    target_model: str,
    raw_audio_bytes: bytes,
    source_audio_ext: str = ".wav",
    name: str = "",
    source_asset_id: str | None = None,
    source_audio_url: str | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    speaker_id: str | None = None,
    confirm_overwrite: bool = False,
    require_overwrite_confirm: bool = False,
    allow_public_url_for_cosyvoice: bool = False,
    canvas_id: str | None = None,
    node_id: str | None = None,
    storage: StorageProvider | None = None,
    persist_clean_wav_category: str | None = None,
) -> tuple[UserVoiceClone, bool]:
    """Resolve an existing cached `UserVoiceClone` for `requester_user_id` or enroll a new one.

    Returns `(voice_clone_row, cache_hit)`.
    - Strictly enforces `UserVoiceClone.user_id == requester_user_id` (Team BYOK isolation).
    - Acquires Redis lock(s) before enrolling so concurrent requests never double-enroll or
      simultaneously overwrite the same Volcengine `S_...` speaker slot.
    - Records an independent `voice_enroll` audit entry via `record_completed_audit` without
      clobbering any active `current_audit_handle_var`.
    """
    uid = (requester_user_id or "").strip()
    if not uid:
        raise ValueError("声音复刻需要有效的用户身份（禁止匿名或跨账号复刻）")
    if not raw_audio_bytes:
        raise ValueError("参考音频数据为空，无法进行声音复刻")

    prov, bare_model = _normalize_enroll_provider_and_model(provider_name, target_model)
    eff_speaker_id = (
        (speaker_id or models.settings.volcengine_icl_speaker_id or "").strip()
        if prov == "volcengine"
        else ""
    )
    if prov == "volcengine" and not eff_speaker_id:
        raise ValueError(
            "火山语音 ICL 2.0 复刻训练需要提供音色槽位 ID（`S_...`），"
            "请在参数中填写或在「个人设置 → 模型服务」中配置默认 ICL Speaker ID"
        )

    ext = (source_audio_ext or ".wav").strip().lower()
    if not ext.startswith("."):
        ext = f".{ext}"
    if len(ext) > 10 or not ext[1:].isalnum():
        ext = ".wav"

    def _run_prep() -> tuple[bytes, float, str]:
        with tempfile.TemporaryDirectory(prefix="lumen_vc_prep_") as td:
            td_path = Path(td)
            in_file = td_path / f"input{ext}"
            in_file.write_bytes(raw_audio_bytes)
            return prepare_voice_clone_sample_sync(
                imageio_ffmpeg.get_ffmpeg_exe(),
                in_file,
                td_path,
                start_sec=start_sec,
                end_sec=end_sec,
            )

    await release_readonly_tx(db)
    wav_bytes, actual_dur_sec, sha256_hex = await asyncio.to_thread(_run_prep)

    # Fast-path DB cache check (strictly scoped to `requester_user_id`)
    cached = await _find_cached_ready_clone(
        db,
        requester_user_id=uid,
        provider=prov,
        target_model=bare_model,
        sha256_hex=sha256_hex,
        speaker_id=eff_speaker_id if prov == "volcengine" else None,
    )
    if cached is not None:
        return cached, True

    # Release readonly transaction before acquiring distributed lock / calling external vendor
    await release_readonly_tx(db)

    sha_lock_key = f"lumen:voice_clone:lock:{uid}:{prov}:{bare_model}:{sha256_hex}"
    slot_lock_key = (
        f"lumen:voice_clone:slot:{uid}:{eff_speaker_id}"
        if prov == "volcengine" and eff_speaker_id
        else None
    )

    async with contextlib.AsyncExitStack() as lock_stack:
        # Deterministic lock ordering: Volcengine speaker slot lock first, then sha lock
        slot_lock_distributed = True
        if slot_lock_key:
            slot_lock_distributed = await lock_stack.enter_async_context(
                _acquire_distributed_lock(slot_lock_key, ttl_seconds=360, wait_timeout_seconds=60.0)
            )
        sha_lock_distributed = await lock_stack.enter_async_context(
            _acquire_distributed_lock(sha_lock_key, ttl_seconds=300, wait_timeout_seconds=60.0)
        )
        is_distributed = bool(slot_lock_distributed and sha_lock_distributed)

        # Double-check DB cache inside the lock!
        cached_after_lock = await _find_cached_ready_clone(
            db,
            requester_user_id=uid,
            provider=prov,
            target_model=bare_model,
            sha256_hex=sha256_hex,
            speaker_id=eff_speaker_id if prov == "volcengine" else None,
        )
        if cached_after_lock is not None:
            return cached_after_lock, True

        # Preflight-check Volcengine ICL 2.0 training creds BEFORE mutating DB or inserting clone_row
        if prov == "volcengine":
            volc_app_id = (models.settings.volcengine_speech_app_id or "").strip()
            volc_access_token = (models.settings.volcengine_speech_access_token or "").strip()
            if not volc_app_id or not volc_access_token:
                raise ValueError(
                    "应用内训练火山 ICL 2.0 音色需要先在「个人设置 → 模型服务 → 火山语音」中填写"
                    "「App ID」与「Access Token」（如您已在火山控制台完成训练，可直接填 `S_...` 音色 ID 免训练直连合成）"
                )

        # Reap orphaned/stale `enrolling` rows while exclusively holding the SHA/slot lock
        stale_stmt = select(UserVoiceClone).where(
            UserVoiceClone.user_id == uid,
            UserVoiceClone.provider == prov,
            UserVoiceClone.target_model == bare_model,
            UserVoiceClone.status == "enrolling",
        )
        if prov == "volcengine" and eff_speaker_id:
            stale_stmt = stale_stmt.where(UserVoiceClone.vendor_voice_id == eff_speaker_id)
        else:
            stale_stmt = stale_stmt.where(UserVoiceClone.source_audio_sha256 == sha256_hex)
        if not is_distributed:
            stale_stmt = stale_stmt.where(
                UserVoiceClone.updated_at
                < datetime.now(UTC) - timedelta(seconds=_STALE_ENROLLING_FALLBACK_AGE_SECONDS)
            )
        stale_rows = list(
            (await db.scalars(stale_stmt.execution_options(populate_existing=True))).all()
        )
        if stale_rows:
            reaped_at = datetime.now(UTC).isoformat()
            for stale_r in stale_rows:
                stale_r.status = "failed"
                stale_r.meta = {
                    **dict(stale_r.meta or {}),
                    "error": "stale_enrolling_recovered",
                    "recovered_at": reaped_at,
                }
                flag_modified(stale_r, "meta")
            await db.commit()

        # Volcengine ICL 2.0 overwrite guard & train_count tracking on the same `S_...` slot
        prior_slot_rows: list[UserVoiceClone] = []
        next_train_count = 1
        if prov == "volcengine":
            prior_slot_rows = list(
                (
                    await db.scalars(
                        select(UserVoiceClone)
                        .where(
                            UserVoiceClone.user_id == uid,
                            UserVoiceClone.provider == "volcengine",
                            UserVoiceClone.vendor_voice_id == eff_speaker_id,
                            UserVoiceClone.status.in_(["ready", "deleted"]),
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            active_slot_rows = [r for r in prior_slot_rows if r.status == "ready"]
            max_prior_count = max((int(r.train_count or 1) for r in prior_slot_rows), default=0)
            if max_prior_count >= VOLCENGINE_ICL_MAX_TRAIN_COUNT:
                raise ValueError(
                    f"槽位 {eff_speaker_id} 已达平台记录的 {VOLCENGINE_ICL_MAX_TRAIN_COUNT} 次训练上限，"
                    "请更换新槽位或确认火山控制台剩余额度"
                )
            if active_slot_rows:
                # Active slot already trained with a DIFFERENT sha256 (same sha256 would have hit cache above)
                if require_overwrite_confirm and not confirm_overwrite:
                    raise VoiceCloneOverwriteConfirmRequiredError(
                        speaker_id=eff_speaker_id,
                        train_count=max(1, max_prior_count),
                        existing_name=str(active_slot_rows[0].name or ""),
                    )
                next_train_count = max_prior_count + 1
            elif max_prior_count > 0:
                next_train_count = max_prior_count + 1

        clean_name = (name or "").strip()[:120] or f"复刻音色 {sha256_hex[:6]}"
        clone_row = UserVoiceClone(
            id=generate_id("vcl"),
            user_id=uid,
            provider=prov,
            target_model=bare_model,
            vendor_voice_id=eff_speaker_id if prov == "volcengine" else "",
            name=clean_name,
            source_audio_sha256=sha256_hex,
            source_asset_id=(source_asset_id or "").strip()[:64] or None,
            source_audio_url=(source_audio_url or "").strip()[:2048] or None,
            source_duration_sec=actual_dur_sec,
            status="enrolling",
            train_count=next_train_count,
            meta={
                "sample_rate": VOICE_CLONE_SAMPLE_RATE,
                "wav_bytes": len(wav_bytes),
            },
        )
        try:
            async with db.begin_nested():
                db.add(clone_row)
                await db.flush()
        except IntegrityError as ie:
            raced = await _find_cached_ready_clone(
                db,
                requester_user_id=uid,
                provider=prov,
                target_model=bare_model,
                sha256_hex=sha256_hex,
                speaker_id=eff_speaker_id if prov == "volcengine" else None,
            )
            if raced is not None:
                return raced, True
            raise RuntimeError("该参考音频正在复刻注册中，请稍后重试") from ie
        await db.commit()

        clone_id = clone_row.id
        enroll_started_at = datetime.now(UTC)
        enroll_mono = time.monotonic()
        if prov == "dashscope":
            enroll_audit_model = (
                "qwen-voice-enrollment"
                if is_qwen_tts_vc_model(bare_model)
                else "voice-enrollment"
            )
        else:
            enroll_audit_model = SEED_ICL_2_0_MODEL_ID

        # Release DB connection before calling vendor network I/O
        await release_readonly_tx(db)

        enroll_res: dict[str, Any]
        try:
            if prov == "dashscope":
                ds_audio, _ = models.resolve_audio(f"dashscope:{bare_model}")
                if not isinstance(ds_audio, DashScopeAudioProvider):
                    raise RuntimeError("DashScopeAudioProvider 未正确注册")
                if is_qwen_tts_vc_model(bare_model):
                    enroll_res = await ds_audio.enroll_qwen_voice(
                        wav_bytes,
                        preferred_name=clean_name,
                        target_model=bare_model,
                    )
                elif is_cosyvoice_model(bare_model):
                    pub_url = (
                        source_audio_url
                        if (
                            allow_public_url_for_cosyvoice
                            and source_audio_url
                            and _is_public_http_url(source_audio_url)
                            and start_sec is None
                            and end_sec is None
                        )
                        else None
                    )
                    enroll_res = await ds_audio.enroll_cosyvoice(
                        wav_bytes,
                        prefix=clean_name,
                        target_model=bare_model,
                        audio_url=pub_url,
                    )
                else:
                    raise ValueError(f"不支持的阿里云百炼声音复刻模型：{bare_model}")
                vendor_voice_id = str(enroll_res.get("voice_id") or "").strip()
            else:
                volc_audio, _ = models.resolve_audio(f"volcengine:{SEED_ICL_2_0_MODEL_ID}")
                if not isinstance(volc_audio, VolcengineAudioProvider):
                    raise RuntimeError("VolcengineAudioProvider 未正确注册")
                enroll_res = await volc_audio.enroll_icl_2_0(
                    wav_bytes,
                    speaker_id=eff_speaker_id,
                    audio_format="wav",
                )
                vendor_voice_id = str(enroll_res.get("speaker_id") or eff_speaker_id).strip()
        except BaseException as exc:
            enroll_latency_ms = int((time.monotonic() - enroll_mono) * 1000)
            captured_exc = exc
            captured_err_str = str(captured_exc)[:500] or type(captured_exc).__name__
            captured_status = (
                "cancelled" if isinstance(captured_exc, asyncio.CancelledError) else "failed"
            )
            cleanup_engine = _resolve_isolated_async_engine(db)

            async def _mark_enroll_failed(err_text: str) -> None:
                if cleanup_engine is None:
                    return
                try:
                    async with AsyncSession(
                        bind=cleanup_engine, expire_on_commit=False
                    ) as cleanup_db:
                        failed_row = await cleanup_db.get(UserVoiceClone, clone_id)
                        if failed_row is not None and failed_row.status == "enrolling":
                            failed_row.status = "failed"
                            failed_row.meta = {
                                **dict(failed_row.meta or {}),
                                "error": err_text,
                                "failed_at": datetime.now(UTC).isoformat(),
                            }
                            flag_modified(failed_row, "meta")
                            await cleanup_db.commit()
                except Exception:
                    logger.debug(
                        "Failed to mark voice clone %s as failed", clone_id, exc_info=True
                    )

            async def _run_mark_failed_bounded(err_text: str) -> None:
                try:
                    await asyncio.wait_for(_mark_enroll_failed(err_text), timeout=5.0)
                except Exception:
                    logger.debug(
                        "Timed out or failed marking voice clone %s as failed",
                        clone_id,
                        exc_info=True,
                    )

            cleanup_task = asyncio.create_task(_run_mark_failed_bounded(captured_err_str))
            _PENDING_FAIL_CLEANUP_TASKS.add(cleanup_task)
            cleanup_task.add_done_callback(_PENDING_FAIL_CLEANUP_TASKS.discard)
            try:
                await asyncio.shield(cleanup_task)
            except BaseException:
                pass

            try:
                await record_completed_audit(
                    category="voice_enroll",
                    provider=prov,
                    model_id=enroll_audit_model,
                    action="voice_enroll",
                    status=captured_status,
                    input_summary=f"音色复刻注册: {clean_name} ({bare_model})",
                    params={
                        "target_model": bare_model,
                        "sha256": sha256_hex[:16],
                        "duration_sec": actual_dur_sec,
                        **({"speaker_id": eff_speaker_id} if eff_speaker_id else {}),
                    },
                    duration_sec=actual_dur_sec,
                    latency_ms=enroll_latency_ms,
                    started_at=enroll_started_at,
                    error=captured_exc,
                    user_id=uid,
                    canvas_id=canvas_id,
                    node_id=node_id,
                )
            except BaseException:
                pass
            raise

        enroll_latency_ms = int((time.monotonic() - enroll_mono) * 1000)
        vendor_req_id = str(enroll_res.get("request_id") or "").strip() or None

        # On cache miss for trimmed/video source, persist clean 24kHz mono WAV to storage (no DB tx held)
        persisted_clean_wav_url: str | None = None
        persisted_clean_wav_key: str | None = None
        if storage is not None and persist_clean_wav_category:
            try:
                clean_obj_key = storage.build_object_key(
                    category=persist_clean_wav_category,
                    filename="voice_clone_ref.wav",
                    content_type="audio/wav",
                )
                stored_clean = await storage.put_bytes(
                    wav_bytes,
                    object_key=clean_obj_key,
                    content_type="audio/wav",
                )
                persisted_clean_wav_url = (stored_clean.public_url or "").strip()[:2048] or None
                persisted_clean_wav_key = stored_clean.object_key
            except Exception as store_exc:
                logger.warning(
                    "Failed to persist clean voice clone WAV under %s: %s",
                    persist_clean_wav_category,
                    store_exc,
                )

        # Persist ready row and supersede older Volcengine rows on same slot
        try:
            async with db.begin_nested():
                fresh_row = await db.scalar(
                    select(UserVoiceClone)
                    .where(UserVoiceClone.id == clone_id)
                    .execution_options(populate_existing=True)
                )
                if fresh_row is None:
                    fresh_row = clone_row
                    db.add(fresh_row)
                fresh_row.vendor_voice_id = vendor_voice_id
                fresh_row.status = "ready"
                if persisted_clean_wav_url:
                    fresh_row.source_audio_url = persisted_clean_wav_url
                    fresh_row.source_asset_id = None
                fresh_row.meta = {
                    **dict(fresh_row.meta or {}),
                    "request_id": vendor_req_id,
                    "enrolled_at": datetime.now(UTC).isoformat(),
                    **(
                        {"clean_wav_object_key": persisted_clean_wav_key}
                        if persisted_clean_wav_key
                        else {}
                    ),
                    **(
                        {"demo_audio": enroll_res.get("demo_audio")}
                        if enroll_res.get("demo_audio")
                        else {}
                    ),
                    **(
                        {"version": enroll_res.get("version")}
                        if enroll_res.get("version") is not None
                        else {}
                    ),
                }
                flag_modified(fresh_row, "meta")

                if prov == "volcengine" and eff_speaker_id:
                    old_active = list(
                        (
                            await db.scalars(
                                select(UserVoiceClone)
                                .where(
                                    UserVoiceClone.user_id == uid,
                                    UserVoiceClone.provider == "volcengine",
                                    UserVoiceClone.vendor_voice_id == eff_speaker_id,
                                    UserVoiceClone.status == "ready",
                                    UserVoiceClone.id != fresh_row.id,
                                    UserVoiceClone.source_audio_sha256 != sha256_hex,
                                )
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    )
                    for old_r in old_active:
                        old_r.status = "deleted"
                        old_r.meta = {
                            **dict(old_r.meta or {}),
                            "superseded_by": fresh_row.id,
                        }
                        flag_modified(old_r, "meta")
                await db.flush()
            await db.commit()
            await db.refresh(fresh_row)
        except IntegrityError:
            if not db.is_active:
                await db.rollback()
            raced_ready = await _find_cached_ready_clone(
                db,
                requester_user_id=uid,
                provider=prov,
                target_model=bare_model,
                sha256_hex=sha256_hex,
                speaker_id=eff_speaker_id if prov == "volcengine" else None,
            )
            if raced_ready is not None:
                return raced_ready, True
            raise

        # Log independent `voice_enroll` audit record WITHOUT touching `current_audit_handle_var`!
        with contextlib.suppress(Exception):
            await record_completed_audit(
                category="voice_enroll",
                provider=prov,
                model_id=enroll_audit_model,
                action="voice_enroll",
                status="success",
                input_summary=f"音色复刻注册: {clean_name} ({bare_model})",
                params={
                    "target_model": bare_model,
                    "sha256": sha256_hex[:16],
                    "duration_sec": actual_dur_sec,
                    "train_count": fresh_row.train_count,
                    **({"speaker_id": eff_speaker_id} if eff_speaker_id else {}),
                },
                output_summary=f"{fresh_row.id} -> {vendor_voice_id}",
                output_payload={
                    "voice_clone_id": fresh_row.id,
                    "vendor_voice_id": vendor_voice_id,
                    "target_model": bare_model,
                },
                vendor_request_id=vendor_req_id,
                media_count=1,
                duration_sec=actual_dur_sec,
                latency_ms=enroll_latency_ms,
                started_at=enroll_started_at,
                user_id=uid,
                canvas_id=canvas_id,
                node_id=node_id,
            )

        return fresh_row, False
