"""Tests for media_anchors: onset/BPM/silence/waveform on synthetic audio, scene cuts, cache behaviour."""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
from pathlib import Path

import imageio_ffmpeg
import pytest

from app.services import media_anchors as ma

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def _ff(*args: str) -> None:
    subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-y", *args], check=True, timeout=60)


@pytest.fixture(scope="module")
def click_track(tmp_path_factory) -> Path:
    """8 s @ 120 BPM: kick-like click (60 Hz body + 1 kHz click) every 0.5 s over quiet noise,
    with a 2 s gap of near silence from 4.0 s to 6.0 s."""
    out = tmp_path_factory.mktemp("anchors") / "click120.wav"
    click = (
        "(0.8*sin(2*PI*60*mod(t,0.5))*exp(-mod(t,0.5)*25)+0.5*sin(2*PI*1000*t)*exp(-mod(t,0.5)*60))*(1-between(t,4,6))"
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc=exprs='{click}':s=44100:d=8",
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=c=pink:a=0.003:d=8:r=44100:s=3",
        "-filter_complex",
        "[0][1]amix=inputs=2:normalize=0",
        "-c:a",
        "pcm_s16le",
        str(out),
    )
    return out


@pytest.fixture(scope="module")
def two_color_video(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("anchors_v") / "two_color.mp4"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=320x180:r=24:d=3",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x180:r=24:d=3",
        "-f",
        "lavfi",
        "-i",
        "sine=f=440:d=6:r=44100",
        "-filter_complex",
        "[0][1]concat=n=2:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        "2:a",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(out),
    )
    return out


def test_audio_onsets_bpm_silence_waveform(click_track: Path) -> None:
    res = ma.analyze_audio_anchors_sync(click_track)
    assert res["kind"] == "audio" and res["has_audio"] is True
    assert abs(res["duration_sec"] - 8.0) < 0.05
    assert res["peaks_per_sec"] == ma.WAVEFORM_PEAKS_PER_SEC == 20

    expected = [i * 0.5 for i in range(16) if not (4.0 <= i * 0.5 < 6.0)]
    onsets = [o["t"] for o in res["onset_peaks_sec"]]
    assert 0 < len(onsets) <= ma.MAX_ONSETS
    for t in onsets:
        assert min(abs(t - e) for e in expected) <= 0.05, (t, onsets)
    # most clicks are detected
    hit = sum(1 for e in expected[1:] if any(abs(e - t) <= 0.05 for t in onsets))
    assert hit >= len(expected[1:]) - 2
    assert all(0.0 < o["strength"] <= 1.0 for o in res["onset_peaks_sec"])
    assert onsets == sorted(onsets)
    gaps = [b - a for a, b in zip(onsets, onsets[1:], strict=False)]
    assert all(g >= 0.25 - 1e-6 for g in gaps)

    beats = [b["t"] for b in res["beat_peaks_sec"]]
    assert len(beats) >= 8
    for t in beats:
        assert min(abs(t - e) for e in expected) <= 0.05

    assert res["estimated_bpm"] is not None
    assert abs(res["estimated_bpm"] - 120.0) <= 3.0

    sil = res["silence_ranges"]
    assert any(s <= 4.4 and e >= 5.6 for s, e in sil), sil

    wf = res["waveform_peaks"]
    assert len(wf) == math.ceil(res["duration_sec"] * 20)
    assert all(isinstance(v, int) and 0 <= v <= 255 for v in wf)
    assert max(wf) == 255
    # silent gap buckets are much quieter than click buckets
    gap = wf[int(4.3 * 20) : int(5.7 * 20)]
    assert max(gap) < 30


def test_audio_kind_on_file_without_audio(two_color_video: Path, tmp_path: Path) -> None:
    silent = tmp_path / "noaudio.mp4"
    _ff("-i", str(two_color_video), "-an", "-c:v", "copy", str(silent))
    res = ma.analyze_audio_anchors_sync(silent)
    assert res["has_audio"] is False
    assert res["waveform_peaks"] == [] and res["onset_peaks_sec"] == []


def test_video_scene_cut_and_audio_fields(two_color_video: Path) -> None:
    res = ma.analyze_video_anchors_sync(two_color_video)
    assert res["kind"] == "video"
    assert abs(res["duration_sec"] - 6.0) < 0.1
    cuts = res["scene_cuts_sec"]
    assert len(cuts) == 1 and abs(cuts[0] - 3.0) <= 0.1
    # static colour → no motion peaks (the cut itself is excluded)
    assert res["motion_peaks_sec"] == []
    assert res["has_audio"] is True
    assert len(res["waveform_peaks"]) > 0
    assert "estimated_bpm" in res


def test_video_motion_peaks(tmp_path: Path) -> None:
    out = tmp_path / "motion.mp4"
    # a white box that jumps position at 2 s and 4 s on a black background
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=320x180:r=24:d=6",
        "-f",
        "lavfi",
        "-i",
        "color=c=white:s=40x40:r=24:d=6",
        "-filter_complex",
        "[0][1]overlay=x='if(lt(t,2),20,if(lt(t,4),200,100))':y=40:eval=frame[v]",
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        str(out),
    )
    res = ma.analyze_video_anchors_sync(out)
    moves = [m["t"] for m in res["motion_peaks_sec"]]
    assert res["scene_cuts_sec"] == []
    assert any(abs(t - 2.0) <= 0.13 for t in moves), res
    assert any(abs(t - 4.0) <= 0.13 for t in moves), res
    assert all(0.0 < m["strength"] <= 1.0 for m in res["motion_peaks_sec"])
    assert len(res["motion_peaks_sec"]) <= ma.MAX_MOTION_PEAKS


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        ma.analyze_audio_anchors_sync(tmp_path / "nope.wav")
    with pytest.raises(RuntimeError):
        ma.analyze_video_anchors_sync(tmp_path / "nope.mp4")


def test_compact_anchors_for_agent_respects_limit() -> None:
    anchors = {
        "duration_sec": 32.5,
        "estimated_bpm": 118.4,
        "scene_cuts_sec": [1.2 * i for i in range(1, 21)],
        "motion_peaks_sec": [{"t": 0.7 * i, "strength": 0.5} for i in range(15)],
        "onset_peaks_sec": [{"t": 0.33 * i, "strength": i / 20} for i in range(20)],
        "beat_peaks_sec": [{"t": 0.5 * i, "strength": 0.8} for i in range(60)],
        "silence_ranges": [[3.0, 3.6], [9.1, 9.8]],
        "waveform_peaks": [10] * 600,
    }
    text = ma.compact_anchors_for_agent(anchors, max_chars=200)
    assert len(text) <= 200
    assert "BPM≈118" in text and "时长32.5s" in text
    assert "waveform" not in text
    long_text = ma.compact_anchors_for_agent(anchors)
    assert len(long_text) <= 400
    assert ma.compact_anchors_for_agent({}) == "无锚点数据"


# ---------------------------------------------------------------------------
# Cache behaviour
# ---------------------------------------------------------------------------


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.sets: list[tuple[str, int | None]] = []

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self.store[key] = value
        self.sets.append((key, ex))
        return True


class _BrokenRedis:
    async def get(self, key: str):
        raise ConnectionError("redis down")

    async def set(self, key: str, value: str, ex: int | None = None):
        raise ConnectionError("redis down")


def _fake_result(kind: str, tag: str) -> dict:
    return {"version": ma.ANCHORS_VERSION, "kind": kind, "duration_sec": 1.0, "tag": tag}


@pytest.fixture(autouse=True)
def _clean_lru():
    ma.clear_media_anchors_lru()
    yield
    ma.clear_media_anchors_lru()


def test_cache_key_format() -> None:
    import hashlib

    key = ma.media_anchors_cache_key("canvas/abc.mp3")
    assert key == "media_anchors:v1:" + hashlib.sha1(b"canvas/abc.mp3").hexdigest()


def test_cache_redis_and_lru(monkeypatch, tmp_path: Path) -> None:
    fake = _FakeRedis()
    calls: list[str] = []

    def _fake_audio(path: Path) -> dict:
        calls.append(str(path))
        return _fake_result("audio", f"run{len(calls)}")

    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake)
    monkeypatch.setattr(ma, "analyze_audio_anchors_sync", _fake_audio)

    async def _go():
        r1 = await ma.get_media_anchors_for_path(tmp_path / "a.mp3", kind="audio", cache_key_src="obj/a")
        r2 = await ma.get_media_anchors_for_path(tmp_path / "a.mp3", kind="audio", cache_key_src="obj/a")
        return r1, r2

    r1, r2 = asyncio.run(_go())
    assert r1 == r2 and r1["tag"] == "run1"
    assert len(calls) == 1
    key = ma.media_anchors_cache_key("obj/a")
    assert fake.sets == [(key, ma.CACHE_TTL_SEC)]
    assert json.loads(fake.store[key])["tag"] == "run1"
    # returned dicts are independent copies
    r1["tag"] = "mutated"
    r3 = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "a.mp3", kind="audio", cache_key_src="obj/a"))
    assert r3["tag"] == "run1"

    # LRU cleared → served from redis without recomputation
    ma.clear_media_anchors_lru()
    r4 = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "a.mp3", kind="audio", cache_key_src="obj/a"))
    assert r4["tag"] == "run1" and len(calls) == 1


def test_cache_kind_mismatch_recomputes(monkeypatch, tmp_path: Path) -> None:
    fake = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake)
    monkeypatch.setattr(ma, "analyze_audio_anchors_sync", lambda p: _fake_result("audio", "a"))
    monkeypatch.setattr(ma, "analyze_video_anchors_sync", lambda p: _fake_result("video", "v"))
    a = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "x", kind="audio", cache_key_src="same"))
    v = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "x", kind="video", cache_key_src="same"))
    assert a["kind"] == "audio" and v["kind"] == "video"


def test_cache_tolerates_redis_failure(monkeypatch, tmp_path: Path) -> None:
    calls: list[int] = []

    def _fake_video(path: Path) -> dict:
        calls.append(1)
        return _fake_result("video", "ok")

    monkeypatch.setattr("app.core.redis.get_redis", lambda: _BrokenRedis())
    monkeypatch.setattr(ma, "analyze_video_anchors_sync", _fake_video)
    r = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "v.mp4", kind="video", cache_key_src="obj/v"))
    assert r["tag"] == "ok"
    # LRU still works without redis
    r2 = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "v.mp4", kind="video", cache_key_src="obj/v"))
    assert r2["tag"] == "ok" and len(calls) == 1

    def _raise():
        raise RuntimeError("no redis configured")

    ma.clear_media_anchors_lru()
    monkeypatch.setattr("app.core.redis.get_redis", _raise)
    r3 = asyncio.run(ma.get_media_anchors_for_path(tmp_path / "v.mp4", kind="video", cache_key_src="obj/v"))
    assert r3["tag"] == "ok" and len(calls) == 2


def test_lru_eviction(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.core.redis.get_redis", lambda: _BrokenRedis())
    calls: list[str] = []

    def _fake_audio(path: Path) -> dict:
        calls.append(path.name)
        return _fake_result("audio", path.name)

    monkeypatch.setattr(ma, "analyze_audio_anchors_sync", _fake_audio)

    async def _go():
        for i in range(ma.LRU_MAX_ENTRIES + 1):
            await ma.get_media_anchors_for_path(tmp_path / f"f{i}", kind="audio", cache_key_src=f"k{i}")
        # most recent entry is cached, oldest evicted
        await ma.get_media_anchors_for_path(
            tmp_path / f"f{ma.LRU_MAX_ENTRIES}", kind="audio", cache_key_src=f"k{ma.LRU_MAX_ENTRIES}"
        )
        await ma.get_media_anchors_for_path(tmp_path / "f0", kind="audio", cache_key_src="k0")

    asyncio.run(_go())
    assert len(calls) == ma.LRU_MAX_ENTRIES + 2
    assert calls[-1] == "f0"
    assert len(ma._LRU) == ma.LRU_MAX_ENTRIES


def test_invalid_kind_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        asyncio.run(ma.get_media_anchors_for_path(tmp_path / "x", kind="image", cache_key_src="x"))  # type: ignore[arg-type]


def test_p2_5_safe_float_and_metadata_inf_nan_handling(tmp_path: Path) -> None:
    assert ma._safe_float("nan", -90.0, pos_inf=0.0) == -90.0
    assert ma._safe_float("-inf", -90.0, pos_inf=0.0) == -90.0
    assert ma._safe_float("inf", -90.0, pos_inf=0.0) == 0.0
    assert ma._safe_float("+inf", -90.0, pos_inf=0.0) == 0.0
    assert ma._safe_float("+inf", -1.0, pos_inf=None) == -1.0
    assert ma._safe_float("-inf", -1.0, pos_inf=None) == -1.0

    meta_file = tmp_path / "astats_inf.txt"
    meta_file.write_text(
        "\n".join(
            [
                "frame:0 pts:0 pts_time:0.00",
                "lavfi.astats.Overall.RMS_level=-inf",
                "lavfi.astats.Overall.Peak_level=-inf",
                "frame:1 pts:160 pts_time:0.02",
                "lavfi.astats.Overall.RMS_level=+inf",
                "lavfi.astats.Overall.Peak_level=inf",
                "frame:2 pts:320 pts_time:inf",
                "lavfi.astats.Overall.RMS_level=nan",
                "lavfi.astats.Overall.Peak_level=-12.5",
            ]
        ),
        encoding="utf-8",
    )
    rms_k = "lavfi.astats.Overall.RMS_level"
    pk_k = "lavfi.astats.Overall.Peak_level"
    times, parsed = ma._parse_metadata_file(meta_file, (rms_k, pk_k), pos_inf=0.0)
    assert times == [0.0, 0.02, 0.0]
    assert parsed[rms_k] == [-90.0, 0.0, -90.0]
    assert parsed[pk_k] == [-90.0, 0.0, -12.5]

    flux = ma._positive_flux(parsed[rms_k])
    means, stds = ma._local_mean_std(flux, 4)
    assert all(math.isfinite(x) for x in [*flux, *means, *stds])
    json.dumps({"times": times, "rms": parsed[rms_k], "flux": flux}, allow_nan=False)


def test_p1_1_get_cached_media_anchors_lookup_only(monkeypatch) -> None:
    fake = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake)

    async def _run():
        miss = await ma.get_cached_media_anchors(kind="video", cache_key_src="canvas/miss.mp4")
        assert miss is None

        key = ma.media_anchors_cache_key("canvas/hit.mp4")
        fake.store[key] = json.dumps(_fake_result("video", "from_redis"))
        hit_redis = await ma.get_cached_media_anchors(kind="video", cache_key_src="canvas/hit.mp4")
        assert hit_redis is not None and hit_redis["tag"] == "from_redis"

        # Subsequent lookup hits in-process LRU even when Redis is unreachable
        monkeypatch.setattr("app.core.redis.get_redis", lambda: _BrokenRedis())
        hit_lru = await ma.get_cached_media_anchors(kind="video", cache_key_src="canvas/hit.mp4")
        assert hit_lru is not None and hit_lru["tag"] == "from_redis"

    asyncio.run(_run())
