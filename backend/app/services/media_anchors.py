"""Time anchors & waveform extraction for timeline snapping (Timeline Studio).

All per-sample DSP happens inside FFmpeg (C layer); Python only post-processes a few
tens of thousands of numbers (20 ms energy windows, 8 fps frame-difference values):

* audio: ``aresample=8000`` → 20 ms windows (``asetnsamples=160``) → ``astats`` RMS/peak
  for a full band and a ``lowpass=f=180`` band (printed via ``ametadata``), plus
  ``silencedetect`` in the same decode pass. Python does positive-flux onset picking with
  an adaptive threshold (min gap 0.25 s), autocorrelation BPM estimation and 20 peaks/s
  waveform quantisation (0..255).
* video: ``scdet`` scene cuts + motion peaks from 8 fps 64x36 gray frame differences
  (``tblend=difference`` + ``signalstats`` YAVG), analysis capped at 600 s.

Results are cached in Redis (``media_anchors:v1:<sha1(src)>``, TTL 7 days) and an
in-process LRU (64 entries). Redis failures never break computation. Nothing is written
to ``Asset.meta``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Literal

from app.services.image_studio import run_ffmpeg_killable

logger = logging.getLogger(__name__)

WAVEFORM_PEAKS_PER_SEC = 20
MAX_WAVEFORM_POINTS = 12000
ANCHORS_VERSION = 1
ANALYSIS_CAP_SEC = 600.0
CACHE_PREFIX = "media_anchors:v1:"
CACHE_TTL_SEC = 7 * 24 * 3600
LRU_MAX_ENTRIES = 64

MAX_ONSETS = 20
MAX_BEATS = 200
MAX_SCENE_CUTS = 20
MAX_MOTION_PEAKS = 15
MAX_SILENCE_RANGES = 100

_WIN_SEC = 0.02  # 160 samples @ 8 kHz
_WIN_SAMPLES = 160
_MIN_GAP_SEC = 0.25
_DB_FLOOR = -90.0
_MOTION_FPS = 8

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*(Audio|Video):([^\n]*)")
_FRAME_RE = re.compile(r"^frame:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*(\S+)")
_SIL_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SIL_END_RE = re.compile(r"silence_end:\s*(-?[\d.]+)")
_SCD_RE = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")

_ANALYSIS_SEM = threading.BoundedSemaphore(2)


# ---------------------------------------------------------------------------
# FFmpeg helpers
# ---------------------------------------------------------------------------


def _ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def _probe_media(ffmpeg_exe: str, path: Path) -> tuple[float, bool, bool]:
    """Return ``(duration_sec, has_audio, has_video)`` by parsing ``ffmpeg -i`` stderr."""
    proc = run_ffmpeg_killable([ffmpeg_exe, "-hide_banner", "-i", str(path)], timeout=30)
    stderr = proc.stderr or ""
    dur = 0.0
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    has_audio = False
    has_video = False
    for kind, rest in _STREAM_RE.findall(stderr):
        if kind == "Audio":
            has_audio = True
        elif "attached pic" not in rest:
            has_video = True
    return max(0.0, dur), has_audio, has_video


def _safe_float(raw: str, default: float, *, pos_inf: float | None = None) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if math.isnan(val):
        return default
    if math.isinf(val):
        if val > 0 and pos_inf is not None:
            return pos_inf
        return default
    return val


def _parse_metadata_file(
    path: Path,
    keys: tuple[str, ...],
    *,
    pos_inf: float | None = 0.0,
) -> tuple[list[float], dict[str, list[float]]]:
    """Parse an ``ametadata/metadata mode=print`` dump into ``(pts_times, {key: values})``."""
    times: list[float] = []
    out: dict[str, list[float]] = {k: [] for k in keys}
    if not path.is_file():
        return times, out
    current: dict[str, float] = {}
    started = False

    def _flush() -> None:
        for k in keys:
            out[k].append(current.get(k, _DB_FLOOR))

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            fm = _FRAME_RE.match(line)
            if fm:
                if started:
                    _flush()
                started = True
                current = {}
                times.append(_safe_float(fm.group(3), 0.0))
                continue
            if "=" in line:
                k, _, v = line.partition("=")
                if k in out:
                    current[k] = _safe_float(v, _DB_FLOOR, pos_inf=pos_inf)
    if started:
        _flush()
    return times, out


# ---------------------------------------------------------------------------
# Peak picking / tempo
# ---------------------------------------------------------------------------


def _local_mean_std(values: list[float], half: int) -> tuple[list[float], list[float]]:
    n = len(values)
    ps = [0.0] * (n + 1)
    ps2 = [0.0] * (n + 1)
    for i, v in enumerate(values):
        ps[i + 1] = ps[i] + v
        ps2[i + 1] = ps2[i] + v * v
    means = [0.0] * n
    stds = [0.0] * n
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        cnt = hi - lo
        s = ps[hi] - ps[lo]
        mu = s / cnt
        var = max(0.0, (ps2[hi] - ps2[lo]) / cnt - mu * mu)
        means[i] = mu
        stds[i] = math.sqrt(var)
    return means, stds


def _positive_flux(levels: list[float]) -> list[float]:
    flux = [0.0] * len(levels)
    for i in range(1, len(levels)):
        d = levels[i] - levels[i - 1]
        if d > 0:
            flux[i] = d
    return flux


def _pick_peaks(
    signal: list[float],
    *,
    frame_sec: float,
    min_gap_sec: float,
    min_value: float,
    std_k: float = 1.0,
    mean_k: float = 1.5,
    local_half_frames: int = 25,
    neighborhood: int = 3,
    valid: list[bool] | None = None,
) -> list[tuple[int, float]]:
    """Adaptive-threshold peak picking → ``[(frame_index, value)]`` (greedy min-gap by value)."""
    n = len(signal)
    if n < 3:
        return []
    means, stds = _local_mean_std(signal, local_half_frames)
    cands: list[tuple[int, float]] = []
    for i in range(1, n):
        v = signal[i]
        if v < min_value:
            continue
        if valid is not None and not valid[i]:
            continue
        thr = max(min_value, means[i] * mean_k, means[i] + std_k * stds[i])
        if v < thr:
            continue
        lo = max(0, i - neighborhood)
        hi = min(n, i + neighborhood + 1)
        if v < max(signal[lo:hi]):
            continue
        cands.append((i, v))
    cands.sort(key=lambda c: (-c[1], c[0]))
    gap = max(1, int(round(min_gap_sec / frame_sec)))
    accepted: list[tuple[int, float]] = []
    taken: list[int] = []
    for idx, val in cands:
        if any(abs(idx - t) < gap for t in taken):
            continue
        taken.append(idx)
        accepted.append((idx, val))
    accepted.sort(key=lambda c: c[0])
    return accepted


def _peaks_to_items(
    peaks: list[tuple[int, float]], frame_sec: float, limit: int, offset_sec: float = 0.0
) -> list[dict[str, float]]:
    if not peaks:
        return []
    top = sorted(peaks, key=lambda p: (-p[1], p[0]))[:limit]
    vmax = max(p[1] for p in top) or 1.0
    top.sort(key=lambda p: p[0])
    return [
        {"t": round(idx * frame_sec + offset_sec, 2), "strength": round(min(1.0, val / vmax), 3)} for idx, val in top
    ]


def _estimate_bpm(envelope: list[float], frame_sec: float) -> float | None:
    """Autocorrelation tempo estimate in 60..200 BPM with a log-gaussian prior around 120."""
    max_frames = int(120.0 / frame_sec)
    env = envelope[:max_frames]
    n = len(env)
    if n < int(4.0 / frame_sec):
        return None
    mu = sum(env) / n
    x = [v - mu for v in env]
    r0 = sum(v * v for v in x)
    if r0 <= 1e-9:
        return None
    lag_min = max(2, int(math.floor(60.0 / 200.0 / frame_sec)))
    lag_max = int(math.ceil(60.0 / 60.0 / frame_sec))
    corr: dict[int, float] = {}
    for lag in range(lag_min - 1, lag_max + 2):
        if lag <= 0 or lag >= n:
            continue
        s = 0.0
        for i in range(n - lag):
            s += x[i] * x[i + lag]
        corr[lag] = s / r0
    best_lag = None
    best_score = -1e18
    for lag in range(lag_min, lag_max + 1):
        c = corr.get(lag)
        if c is None:
            continue
        bpm = 60.0 / (lag * frame_sec)
        weight = math.exp(-0.5 * (math.log2(bpm / 120.0) / 1.0) ** 2)
        score = c * weight
        if score > best_score:
            best_score = score
            best_lag = lag
    if best_lag is None or corr.get(best_lag, 0.0) < 0.08:
        return None
    # parabolic interpolation for sub-frame lag precision
    c0 = corr.get(best_lag - 1)
    c1 = corr[best_lag]
    c2 = corr.get(best_lag + 1)
    lag_f = float(best_lag)
    if c0 is not None and c2 is not None:
        denom = c0 - 2 * c1 + c2
        if abs(denom) > 1e-12:
            delta = 0.5 * (c0 - c2) / denom
            if -1.0 < delta < 1.0:
                lag_f += delta
    bpm = 60.0 / (lag_f * frame_sec)
    if not (40.0 <= bpm <= 240.0):
        return None
    return round(bpm, 1)


# ---------------------------------------------------------------------------
# Audio analysis
# ---------------------------------------------------------------------------


def _empty_audio_fields(duration: float) -> dict[str, Any]:
    return {
        "onset_peaks_sec": [],
        "beat_peaks_sec": [],
        "estimated_bpm": None,
        "silence_ranges": [],
        "waveform_peaks": [],
        "peaks_per_sec": WAVEFORM_PEAKS_PER_SEC,
    }


def _waveform_bucket_count(duration_sec: float) -> int:
    if duration_sec <= 0:
        return 0
    return min(MAX_WAVEFORM_POINTS, int(math.ceil(duration_sec * WAVEFORM_PEAKS_PER_SEC - 1e-6)))


def _compute_audio_fields(ffmpeg_exe: str, path: Path, duration_hint: float) -> dict[str, Any]:
    graph = (
        "[0:a:0]aresample=8000,aformat=sample_fmts=fltp:channel_layouts=mono,asplit=3[fa][la][sa];"
        f"[fa]asetnsamples=n={_WIN_SAMPLES}:p=0,"
        "astats=metadata=1:reset=1:measure_overall=RMS_level+Peak_level:measure_perchannel=none,"
        "ametadata=mode=print:file=full.txt,anullsink;"
        f"[la]lowpass=f=180,asetnsamples=n={_WIN_SAMPLES}:p=0,"
        "astats=metadata=1:reset=1:measure_overall=RMS_level:measure_perchannel=none,"
        "ametadata=mode=print:file=low.txt,anullsink;"
        "[sa]silencedetect=noise=-35dB:d=0.35[out]"
    )
    with tempfile.TemporaryDirectory(prefix="lumen_anchors_") as td:
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-nostats",
            "-t",
            f"{ANALYSIS_CAP_SEC:.0f}",
            "-i",
            str(path),
            "-vn",
            "-sn",
            "-dn",
            "-filter_complex",
            graph,
            "-map",
            "[out]",
            "-f",
            "null",
            "-",
        ]
        proc = run_ffmpeg_killable(cmd, cwd=td, timeout=120)
        rms_key = "lavfi.astats.Overall.RMS_level"
        peak_key = "lavfi.astats.Overall.Peak_level"
        _times, full = _parse_metadata_file(Path(td) / "full.txt", (rms_key, peak_key), pos_inf=0.0)
        _ltimes, low = _parse_metadata_file(Path(td) / "low.txt", (rms_key,), pos_inf=0.0)
    full_rms = full[rms_key]
    full_peak = full[peak_key]
    low_rms = low[rms_key]
    if not full_rms:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("音频分析失败：无法解码音频流" + (f"（{' / '.join(tail)[:200]}）" if tail else ""))

    n = len(full_rms)
    analyzed = min(ANALYSIS_CAP_SEC, duration_hint) if duration_hint > 0 else n * _WIN_SEC
    analyzed = max(analyzed, 0.0)

    def _clamp_levels(vals: list[float]) -> tuple[list[float], float]:
        clean = [v if v > _DB_FLOOR else _DB_FLOOR for v in vals]
        loud = max(clean) if clean else _DB_FLOOR
        floor = max(-80.0, loud - 50.0)
        return [v if v > floor else floor for v in clean], floor

    full_lv, full_floor = _clamp_levels(full_rms)
    low_lv, low_floor = _clamp_levels(low_rms) if low_rms else ([], _DB_FLOOR)

    # --- onsets (full band) ---
    full_flux = _positive_flux(full_lv)
    full_valid = [v > full_floor + 6.0 for v in full_lv]
    onset_peaks = _pick_peaks(full_flux, frame_sec=_WIN_SEC, min_gap_sec=_MIN_GAP_SEC, min_value=3.0, valid=full_valid)
    onsets = _peaks_to_items(onset_peaks, _WIN_SEC, MAX_ONSETS)

    # --- beats (low band) + BPM ---
    beats: list[dict[str, float]] = []
    bpm: float | None = None
    low_flux = _positive_flux(low_lv) if low_lv else []
    if low_flux:
        low_valid = [v > low_floor + 6.0 for v in low_lv]
        beat_peaks = _pick_peaks(low_flux, frame_sec=_WIN_SEC, min_gap_sec=_MIN_GAP_SEC, min_value=3.0, valid=low_valid)
        beats = _peaks_to_items(beat_peaks, _WIN_SEC, MAX_BEATS)
    env_len = min(len(full_flux), len(low_flux)) if low_flux else len(full_flux)
    envelope = [
        full_flux[i] * (1.0 if full_valid[i] else 0.0) + (low_flux[i] if low_flux else 0.0) for i in range(env_len)
    ]
    if len(onset_peaks) + len(beats) >= 6:
        bpm = _estimate_bpm(envelope, _WIN_SEC)

    # --- silence ranges ---
    silences: list[list[float]] = []
    pending: float | None = None
    for line in (proc.stderr or "").splitlines():
        ms = _SIL_START_RE.search(line)
        if ms:
            pending = max(0.0, _safe_float(ms.group(1), 0.0))
            continue
        me = _SIL_END_RE.search(line)
        if me and pending is not None:
            end = _safe_float(me.group(1), pending)
            if end > pending:
                silences.append([round(pending, 2), round(min(end, analyzed or end), 2)])
            pending = None
    if pending is not None and analyzed > pending + 0.35:
        silences.append([round(pending, 2), round(analyzed, 2)])
    silences = silences[:MAX_SILENCE_RANGES]

    # --- waveform: 20 peaks/s from 20 ms peak windows (bucket b <- windows with centre inside) ---
    nb = _waveform_bucket_count(analyzed)
    buckets = [0.0] * nb
    for i, db in enumerate(full_peak):
        b = (2 * i + 1) // 5  # (i*0.02 + 0.01) / 0.05
        if b >= nb:
            break
        if db <= _DB_FLOOR:
            continue
        amp = min(1.0, 10.0 ** (db / 20.0))
        if amp > buckets[b]:
            buckets[b] = amp
    amax = max(buckets) if buckets else 0.0
    if amax > 1e-6:
        waveform = [min(255, int(round(255.0 * a / amax))) for a in buckets]
    else:
        waveform = [0] * nb

    return {
        "onset_peaks_sec": onsets,
        "beat_peaks_sec": beats,
        "estimated_bpm": bpm,
        "silence_ranges": silences,
        "waveform_peaks": waveform,
        "peaks_per_sec": WAVEFORM_PEAKS_PER_SEC,
    }


def analyze_audio_anchors_sync(path: Path) -> dict[str, Any]:
    """Analyze an audio file → onset/beat/silence anchors + 20 peaks/s waveform."""
    path = Path(path)
    if not path.is_file():
        raise RuntimeError("音频分析失败：文件不存在")
    exe = _ffmpeg_exe()
    with _ANALYSIS_SEM:
        duration, has_audio, _has_video = _probe_media(exe, path)
        result: dict[str, Any] = {
            "version": ANCHORS_VERSION,
            "kind": "audio",
            "duration_sec": round(duration, 3),
            "analyzed_sec": round(min(duration, ANALYSIS_CAP_SEC), 3),
            "has_audio": has_audio,
        }
        if not has_audio:
            result.update(_empty_audio_fields(duration))
            return result
        fields = _compute_audio_fields(exe, path, duration)
    if duration <= 0:
        approx = len(fields["waveform_peaks"]) / float(WAVEFORM_PEAKS_PER_SEC)
        result["duration_sec"] = round(approx, 3)
        result["analyzed_sec"] = round(approx, 3)
    result.update(fields)
    return result


# ---------------------------------------------------------------------------
# Video analysis
# ---------------------------------------------------------------------------


def _compute_video_fields(ffmpeg_exe: str, path: Path) -> dict[str, Any]:
    graph = (
        "[0:v:0]scale=128:72:flags=fast_bilinear,format=yuv420p,split=2[sv][mv];"
        "[sv]scdet=threshold=10,nullsink;"
        f"[mv]fps={_MOTION_FPS},scale=64:36:flags=area,format=gray,"
        "tblend=all_mode=difference,signalstats,"
        "metadata=mode=print:key=lavfi.signalstats.YAVG:file=motion.txt[out]"
    )
    with tempfile.TemporaryDirectory(prefix="lumen_anchors_") as td:
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-nostats",
            "-t",
            f"{ANALYSIS_CAP_SEC:.0f}",
            "-i",
            str(path),
            "-an",
            "-sn",
            "-dn",
            "-filter_complex",
            graph,
            "-map",
            "[out]",
            "-f",
            "null",
            "-",
        ]
        proc = run_ffmpeg_killable(cmd, cwd=td, timeout=240)
        key = "lavfi.signalstats.YAVG"
        mtimes, mvals = _parse_metadata_file(Path(td) / "motion.txt", (key,), pos_inf=None)
    motion = [max(0.0, v) for v in mvals[key]]
    stderr = proc.stderr or ""
    if not motion and proc.returncode != 0:
        tail = stderr.strip().splitlines()[-3:]
        raise RuntimeError("视频分析失败：无法解码视频流" + (f"（{' / '.join(tail)[:200]}）" if tail else ""))

    # --- scene cuts ---
    raw_cuts: list[tuple[float, float]] = []
    for score_s, time_s in _SCD_RE.findall(stderr):
        t = _safe_float(time_s, -1.0)
        if t >= 0.05:
            raw_cuts.append((t, _safe_float(score_s, 0.0)))
    raw_cuts.sort(key=lambda c: -c[1])
    cuts: list[float] = []
    for t, _score in raw_cuts:
        if any(abs(t - c) < 0.25 for c in cuts):
            continue
        cuts.append(t)
        if len(cuts) >= MAX_SCENE_CUTS:
            break
    cuts = sorted(round(c, 2) for c in cuts)

    # --- motion peaks (exclude frame diffs caused by hard cuts) ---
    frame_sec = 1.0 / _MOTION_FPS
    sm = motion[:]
    if len(motion) >= 3:
        sm = [
            0.25 * motion[max(0, i - 1)] + 0.5 * motion[i] + 0.25 * motion[min(len(motion) - 1, i + 1)]
            for i in range(len(motion))
        ]
    valid = []
    for i in range(len(sm)):
        t = mtimes[i] if i < len(mtimes) else (i + 1) * frame_sec
        valid.append(all(abs(t - c) > 0.3 for c in cuts))
    peaks = _pick_peaks(
        sm,
        frame_sec=frame_sec,
        min_gap_sec=0.5,
        min_value=1.5,
        std_k=1.0,
        mean_k=1.3,
        local_half_frames=16,
        neighborhood=2,
        valid=valid,
    )
    motion_items: list[dict[str, float]] = []
    if peaks:
        top = sorted(peaks, key=lambda p: (-p[1], p[0]))[:MAX_MOTION_PEAKS]
        vmax = max(p[1] for p in top) or 1.0
        top.sort(key=lambda p: p[0])
        for idx, val in top:
            t = mtimes[idx] if idx < len(mtimes) else (idx + 1) * frame_sec
            motion_items.append({"t": round(t, 2), "strength": round(min(1.0, val / vmax), 3)})
    return {"scene_cuts_sec": cuts, "motion_peaks_sec": motion_items}


def analyze_video_anchors_sync(path: Path) -> dict[str, Any]:
    """Analyze a video file → scene cuts, motion peaks (+ audio anchors when it has audio)."""
    path = Path(path)
    if not path.is_file():
        raise RuntimeError("视频分析失败：文件不存在")
    exe = _ffmpeg_exe()
    with _ANALYSIS_SEM:
        duration, has_audio, has_video = _probe_media(exe, path)
        result: dict[str, Any] = {
            "version": ANCHORS_VERSION,
            "kind": "video",
            "duration_sec": round(duration, 3),
            "analyzed_sec": round(min(duration, ANALYSIS_CAP_SEC), 3),
            "has_audio": has_audio,
            "scene_cuts_sec": [],
            "motion_peaks_sec": [],
        }
        if has_video:
            result.update(_compute_video_fields(exe, path))
        if has_audio:
            try:
                result.update(_compute_audio_fields(exe, path, duration))
            except Exception as exc:  # audio track broken: keep the video anchors
                logger.warning("media_anchors: audio track analysis failed for %s: %s", path.name, exc)
                result.update(_empty_audio_fields(duration))
    return result


# ---------------------------------------------------------------------------
# Cache layer
# ---------------------------------------------------------------------------

_LRU: OrderedDict[str, str] = OrderedDict()
_LRU_LOCK = threading.Lock()


def media_anchors_cache_key(cache_key_src: str) -> str:
    return CACHE_PREFIX + hashlib.sha1(str(cache_key_src or "").encode("utf-8")).hexdigest()


def _lru_get(key: str) -> str | None:
    with _LRU_LOCK:
        val = _LRU.get(key)
        if val is not None:
            _LRU.move_to_end(key)
        return val


def _lru_put(key: str, payload: str) -> None:
    with _LRU_LOCK:
        _LRU[key] = payload
        _LRU.move_to_end(key)
        while len(_LRU) > LRU_MAX_ENTRIES:
            _LRU.popitem(last=False)


def clear_media_anchors_lru() -> None:
    with _LRU_LOCK:
        _LRU.clear()


def _decode_cached(payload: str | bytes | None, kind: str) -> dict[str, Any] | None:
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("kind") != kind or data.get("version") != ANCHORS_VERSION:
        return None
    return data


async def get_cached_media_anchors(
    *, kind: Literal["audio", "video"], cache_key_src: str
) -> dict[str, Any] | None:
    """Return cached media anchors from in-process LRU or Redis (2s timeout), or `None` on miss."""
    if kind not in ("audio", "video"):
        raise ValueError("kind 必须为 audio 或 video")
    key = media_anchors_cache_key(cache_key_src)

    hit = _decode_cached(_lru_get(key), kind)
    if hit is not None:
        return hit

    try:
        from app.core.redis import get_redis

        raw = await asyncio.wait_for(get_redis().get(key), timeout=2.0)
        cached = _decode_cached(raw, kind)
        if cached is not None:
            _lru_put(key, raw if isinstance(raw, str) else raw.decode("utf-8"))
            return cached
    except Exception as exc:
        logger.debug("media_anchors: redis get failed (%s); computing anyway", exc)
    return None


async def get_media_anchors_for_path(
    path: Path, *, kind: Literal["audio", "video"], cache_key_src: str
) -> dict[str, Any]:
    """Cached anchors for a local media file (Redis 7d + in-process LRU 64; Redis optional)."""
    cached = await get_cached_media_anchors(kind=kind, cache_key_src=cache_key_src)
    if cached is not None:
        return cached

    key = media_anchors_cache_key(cache_key_src)
    fn = analyze_audio_anchors_sync if kind == "audio" else analyze_video_anchors_sync
    result = await asyncio.to_thread(fn, Path(path))
    payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    _lru_put(key, payload)
    try:
        from app.core.redis import get_redis

        await asyncio.wait_for(get_redis().set(key, payload, ex=CACHE_TTL_SEC), timeout=2.0)
    except Exception as exc:
        logger.debug("media_anchors: redis set failed (%s)", exc)
    return json.loads(payload)


# ---------------------------------------------------------------------------
# Agent-facing compact text
# ---------------------------------------------------------------------------


def _times_of(items: Any) -> list[float]:
    out: list[float] = []
    for it in items or []:
        if isinstance(it, dict):
            t = it.get("t")
        else:
            t = it
        if isinstance(t, (int, float)) and math.isfinite(float(t)):
            out.append(float(t))
    return out


def _top_times(items: Any, n: int) -> list[float]:
    """Pick the ``n`` strongest items (by ``strength`` if present), returned time-sorted."""
    lst = [it for it in (items or []) if isinstance(it, (dict, int, float))]
    if lst and isinstance(lst[0], dict):
        lst = sorted(lst, key=lambda it: -float(it.get("strength") or 0.0))
    return sorted(_times_of(lst[:n]))


def compact_anchors_for_agent(anchors: dict, max_chars: int = 400) -> str:
    """Sparse, human-readable anchor summary (no waveform) within ``max_chars``."""
    if not isinstance(anchors, dict) or not anchors:
        return "无锚点数据"
    dur = anchors.get("duration_sec")
    bpm = anchors.get("estimated_bpm")

    def _fmt(ts: list[float]) -> str:
        return ",".join(f"{t:.2f}" for t in ts)

    def _build(n: int) -> str:
        parts: list[str] = []
        if isinstance(dur, (int, float)):
            parts.append(f"时长{float(dur):.1f}s")
        if isinstance(bpm, (int, float)):
            parts.append(f"BPM≈{float(bpm):.0f}(估计)")
        cuts = sorted(_times_of(anchors.get("scene_cuts_sec")))[:n]
        if cuts:
            parts.append(f"切镜[{_fmt(cuts)}]")
        motion = _top_times(anchors.get("motion_peaks_sec"), n)
        if motion:
            parts.append(f"动作峰[{_fmt(motion)}]")
        onsets = _top_times(anchors.get("onset_peaks_sec"), n)
        if onsets:
            parts.append(f"重音[{_fmt(onsets)}]")
        beats = _top_times(anchors.get("beat_peaks_sec"), n)
        if beats:
            parts.append(f"节拍[{_fmt(beats)}]")
        sil = []
        for r in (anchors.get("silence_ranges") or [])[: max(0, n // 2)]:
            if isinstance(r, (list, tuple)) and len(r) == 2:
                sil.append(f"{float(r[0]):.2f}-{float(r[1]):.2f}")
        if sil:
            parts.append(f"静音[{','.join(sil)}]")
        return " · ".join(parts) if parts else "无明显锚点"

    for n in (12, 10, 8, 6, 5, 4, 3, 2, 1, 0):
        text = _build(n)
        if len(text) <= max_chars:
            return text
    text = _build(0)
    return text[: max(0, max_chars - 1)] + "…" if len(text) > max_chars else text
