"""Unit and real FFmpeg integration tests for `app/services/timeline_renderer.py`."""

from __future__ import annotations

import math
import subprocess
import time
from pathlib import Path

import imageio_ffmpeg
import pytest

from app.services.image_studio import SubprocessCancelToken
from app.services.sfx_catalog import resolve_sfx_path
from app.services.timeline_jobs import start_cancel_watchdog_thread
from app.services.timeline_renderer import (
    SUBTITLE_PRESET_STYLES,
    TimelineRenderCancelled,
    render_timeline_media_sync,
)
from app.services.timeline_spec import (
    TimelineBgmSpec,
    TimelineSfxClip,
    TimelineSpec,
    TimelineSubtitleCue,
    TimelineSubtitleSpec,
    TimelineTransition,
    TimelineVideoClip,
    TimelineVoiceClip,
)


def _ff() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def _make_video(
    path: Path,
    *,
    color: str = "blue",
    size: str = "160x90",
    duration: float = 1.5,
    fps: int = 24,
    freq_hz: int | None = 440,
) -> Path:
    exe = _ff()
    cmd = [
        exe,
        "-y",
        "-hide_banner",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={size}:d={duration}:r={fps}",
    ]
    if freq_hz is not None:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency={freq_hz}:duration={duration}"])
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
        ]
    )
    if freq_hz is not None:
        cmd.extend(["-c:a", "aac", "-ar", "44100", "-ac", "2", "-shortest"])
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _make_audio(
    path: Path,
    *,
    duration: float = 1.5,
    freq_hz: int = 660,
    volume_db: float = 0.0,
) -> Path:
    exe = _ff()
    af = ["-af", f"volume={volume_db}dB"] if abs(volume_db) > 1e-6 else []
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:duration={duration}",
            *af,
            "-ar",
            "44100",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _make_two_tone_bgm(path: Path) -> Path:
    """1.2s stereo WAV: [0..0.6s) 260 Hz low tone, [0.6..1.2s) 1600 Hz high tone."""
    exe = _ff()
    fc = (
        "sine=frequency=260:duration=0.6[a0];"
        "sine=frequency=1600:duration=0.6[a1];"
        "[a0][a1]concat=n=2:v=0:a=1,aformat=sample_rates=44100:channel_layouts=stereo[out]"
    )
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-filter_complex",
            fc,
            "-map",
            "[out]",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _probe_band_rms_db(path: Path, start_s: float, end_s: float, highpass_hz: int | None = None) -> float:
    """Measure RMS level (dB) of an audio segment, optionally high-passed."""
    exe = _ff()
    chain = [f"atrim=start={start_s}:end={end_s}", "asetpts=PTS-STARTPTS"]
    if highpass_hz is not None:
        chain.append(f"highpass=f={highpass_hz},highpass=f={highpass_hz}")
    chain.append("astats=measure_perchannel=none:measure_overall=RMS_level")
    r = subprocess.run(
        [exe, "-hide_banner", "-i", str(path), "-af", ",".join(chain), "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    for ln in (r.stderr or "").splitlines():
        if "RMS level dB:" in ln:
            raw = ln.split("RMS level dB:", 1)[1].strip()
            try:
                v = float(raw)
                return v if math.isfinite(v) else -90.0
            except ValueError:
                return -90.0
    return -90.0


@pytest.fixture(scope="module")
def synth_media(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("tl_renderer_media")
    return {
        "silent_v": _make_video(base / "silent_blue.mp4", color="blue", duration=2.0, freq_hz=None),
        "voiced_v": _make_video(base / "voiced_red.mp4", color="red", duration=2.0, freq_hz=440),
        "vfr_15_v": _make_video(base / "fps15_green.mp4", color="green", duration=1.6, fps=15, freq_hz=520),
        "vert_v": _make_video(base / "vert_gold.mp4", color="yellow", size="90x160", duration=1.2, freq_hz=330),
        "vo_a": _make_audio(base / "voice.wav", duration=1.4, freq_hz=700, volume_db=3.0),
        "hot_a": _make_audio(base / "hot.wav", duration=1.0, freq_hz=500, volume_db=22.0),
        "two_tone_bgm": _make_two_tone_bgm(base / "two_tone_bgm.wav"),
    }


def test_stage1_trim_speed_hold_silent_fallback_and_fade_black(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    # Clip 1: silent source, trimmed 0.2..1.2 (1.0s) @ 2.0x = 0.5s play + 0.7s hold = 1.2s
    # Clip 2: voiced source, trimmed 0.0..1.0 (1.0s) @ 1.0x = 1.0s, fade_black 0.2s
    spec = TimelineSpec(
        fps=24,
        resolution="720p",
        canvas_ratio="auto",
        clip_audio_mode="keep",
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_silent",
                in_sec=0.2,
                out_sec=1.2,
                speed=2.0,
                hold_sec=0.7,
            ),
            TimelineVideoClip(
                clip_id="v_02",
                node_id="nod_voiced",
                in_sec=0.0,
                out_sec=1.0,
                speed=1.0,
                volume_db=-3.0,
                transition_in=TimelineTransition(type="fade_black", duration_sec=0.2),
            ),
        ],
    )
    progress_events: list[tuple[int, str]] = []
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={
            "nod_silent": synth_media["silent_v"],
            "nod_voiced": synth_media["voiced_v"],
        },
        work_dir=tmp_path / "w1",
        quality="final",
        progress_cb=lambda p, s: progress_events.append((p, s)),
    )
    assert res.path.is_file() and res.path.stat().st_size > 1000
    assert (res.width, res.height, res.ratio) == (1280, 720, "16:9")
    assert res.qc["planned_duration_sec"] == pytest.approx(2.2, abs=0.02)
    assert abs(res.qc["duration_drift_sec"]) <= 0.15
    assert progress_events and progress_events[-1][0] == 100
    assert [p for p, _ in progress_events] == sorted(p for p, _ in progress_events)


def test_stage2_xfade_transitions_and_batched_over_six_clips(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    # 8 clips (> 6 group cap) mixing 15fps & 24fps inputs and multiple xfade transition types + hard cut
    transitions = [
        "none",
        "dissolve",
        "fadewhite",
        "wipeleft",
        "none",
        "slideleft",
        "circleopen",
        "dissolve",
    ]
    clips = []
    for i, tr_name in enumerate(transitions):
        nid = "nod_15" if i % 2 == 0 else "nod_24"
        clips.append(
            TimelineVideoClip(
                clip_id=f"v_{i + 1:02d}",
                node_id=nid,
                in_sec=0.0,
                out_sec=0.9,
                transition_in=TimelineTransition(
                    type=tr_name,  # type: ignore[arg-type]
                    duration_sec=0.25 if tr_name != "none" else 0.0,
                ),
            )
        )
    spec = TimelineSpec(
        fps=25,
        canvas_ratio="16:9",
        video_clips=clips,
    )
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={
            "nod_15": synth_media["vfr_15_v"],
            "nod_24": synth_media["voiced_v"],
        },
        work_dir=tmp_path / "w_xfade8",
        quality="proxy",
    )
    # 8 * 0.9s - 6 xfades * 0.25s = 7.2 - 1.5 = 5.7s
    assert res.qc["planned_duration_sec"] == pytest.approx(5.7, abs=0.03)
    assert abs(res.qc["duration_drift_sec"]) <= 0.25
    assert (res.width, res.height) == (854, 480)


def test_stage3_voice_batched_sfx_bgm_loop_model_ducking_and_loudnorm(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    sfx_path = resolve_sfx_path("sfx://whoosh_fast_01")
    assert sfx_path is not None and sfx_path.is_file()

    # 14 SFX clips (> 12 batch limit!) + 2 voice clips (start=0 without adelay, start=0.5 with adelay)
    sfx_clips = [
        TimelineSfxClip(
            clip_id=f"sfx_{i + 1:02d}",
            source_type="builtin_sfx",
            sfx_id="sfx://whoosh_fast_01",
            lane=i % 4,
            start_sec=round(0.08 * i, 3),
            in_sec=0.0,
            out_sec=0.25,
            volume_db=-12.0,
            fade_in_sec=0.02,
            fade_out_sec=0.05,
        )
        for i in range(14)
    ]
    spec = TimelineSpec(
        clip_audio_mode="duck",
        loudness_normalize=True,
        video_clips=[
            TimelineVideoClip(clip_id="v_01", node_id="nod_v", in_sec=0.0, out_sec=1.8),
        ],
        voice_clips=[
            TimelineVoiceClip(
                clip_id="vo_01",
                node_id="nod_vo",
                start_sec=0.0,
                in_sec=0.0,
                out_sec=0.5,
                fade_out_sec=0.05,
            ),
            TimelineVoiceClip(
                clip_id="vo_02",
                node_id="nod_vo",
                start_sec=0.7,
                in_sec=0.1,
                out_sec=0.8,
                volume_db=1.5,
                fade_in_sec=0.05,
            ),
        ],
        sfx_clips=sfx_clips,
        bgm=TimelineBgmSpec(
            source_type="canvas_node",
            node_id="nod_bgm",
            source_duration_sec=1.2,
            in_sec=0.6,
            volume_db=-14.0,
            ducking=True,
            loop=True,
            fade_in_sec=0.1,
            fade_out_sec=0.2,
        ),
    )
    work_dir = tmp_path / "w_audio"
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={
            "nod_v": synth_media["voiced_v"],
            "nod_vo": synth_media["vo_a"],
            "nod_bgm": synth_media["two_tone_bgm"],
            "sfx://whoosh_fast_01": sfx_path,
        },
        work_dir=work_dir,
        quality="proxy",
    )
    assert res.path.is_file()
    # Verify >12 SFX clips produced 2 intermediate batch WAVs + merged sfx_bus.wav
    assert (work_dir / "sfx_batch_00.wav").is_file()
    assert (work_dir / "sfx_batch_01.wav").is_file()
    assert (work_dir / "sfx_bus.wav").is_file()

    # Verify loudnorm resampled back to 44100 Hz stereo AAC
    probe = subprocess.run(
        [_ff(), "-hide_banner", "-i", str(res.path)],
        capture_output=True,
        text=True,
    )
    assert "44100 Hz" in (probe.stderr or "")


def test_bgm_loop_model_first_pass_in_sec_then_full_zero_to_dur(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    """W1 loop contract: BGM with `in_sec=0.6` on 1.2s two-tone file (0..0.6=260Hz, 0.6..1.2=1600Hz)
    must play 1600Hz in [0, 0.6) and loop back to 260Hz in [0.6, 1.2), then 1600Hz again in [1.2, 1.8)."""
    spec = TimelineSpec(
        clip_audio_mode="mute",
        video_clips=[
            TimelineVideoClip(clip_id="v_01", node_id="nod_silent", in_sec=0.0, out_sec=1.8),
        ],
        bgm=TimelineBgmSpec(
            source_type="canvas_node",
            node_id="nod_bgm",
            source_duration_sec=1.2,
            in_sec=0.6,
            volume_db=-6.0,
            ducking=False,
            loop=True,
            fade_in_sec=0.0,
            fade_out_sec=0.0,
        ),
    )
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={
            "nod_silent": synth_media["silent_v"],
            "nod_bgm": synth_media["two_tone_bgm"],
        },
        work_dir=tmp_path / "w_bgm_loop",
        quality="proxy",
    )
    # High-pass @ 900 Hz isolates the 1600 Hz second half vs the 260 Hz first half!
    hi_seg1 = _probe_band_rms_db(res.path, 0.1, 0.5, highpass_hz=900)  # [0.6, 1.2) -> 1600 Hz loud
    hi_seg2 = _probe_band_rms_db(res.path, 0.7, 1.1, highpass_hz=900)  # [0.0, 0.6) -> 260 Hz quiet above 900 Hz
    hi_seg3 = _probe_band_rms_db(res.path, 1.3, 1.7, highpass_hz=900)  # [0.6, 1.2) -> 1600 Hz loud again
    assert hi_seg1 > hi_seg2 + 12.0, (hi_seg1, hi_seg2)
    assert hi_seg3 > hi_seg2 + 12.0, (hi_seg3, hi_seg2)


@pytest.mark.parametrize("preset", list(SUBTITLE_PRESET_STYLES.keys()))
def test_stage4_all_four_cjk_subtitle_presets_and_proxy_vertical(
    tmp_path: Path,
    synth_media: dict[str, Path],
    preset: str,
) -> None:
    spec = TimelineSpec(
        canvas_ratio="auto",
        video_clips=[
            TimelineVideoClip(clip_id="v_01", node_id="nod_vert", in_sec=0.0, out_sec=1.0),
        ],
        subtitle=TimelineSubtitleSpec(
            enabled=True,
            style_preset=preset,  # type: ignore[arg-type]
            cues=[
                TimelineSubtitleCue(
                    id="sub_01",
                    start_sec=0.05,
                    end_sec=0.95,
                    anchor_clip_id="v_01",
                    anchor_offset_sec=0.05,
                    text="肃静！现在开庭审理本案。",
                )
            ],
        ),
    )
    wdir = tmp_path / f"w_sub_{preset}"
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={"nod_vert": synth_media["vert_v"]},
        work_dir=wdir,
        quality="proxy",
    )
    assert res.path.is_file()
    assert (res.width, res.height, res.ratio) == (480, 854, "9:16")
    assert (wdir / "subs.srt").is_file()
    assert "肃静！现在开庭审理本案。" in (wdir / "subs.srt").read_text(encoding="utf-8")


def test_qc_clipping_detection_limiter_protection_clamping_and_unexpected_silence(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    # 1) Two hot tracks summing > 0 dBFS before alimiter + out_sec overrun (5.0s > 2.0s)
    hot_spec = TimelineSpec(
        clip_audio_mode="keep",
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_voiced",
                in_sec=0.0,
                out_sec=5.0,  # exceeds 2.0s source -> clamped!
                volume_db=12.0,
            ),
        ],
        voice_clips=[
            TimelineVoiceClip(
                clip_id="vo_01",
                node_id="nod_hot",
                start_sec=0.0,
                in_sec=0.0,
                out_sec=1.0,
                volume_db=12.0,
            )
        ],
    )
    hot_res = render_timeline_media_sync(
        spec=hot_spec,
        media_paths={
            "nod_voiced": synth_media["voiced_v"],
            "nod_hot": synth_media["hot_a"],
        },
        work_dir=tmp_path / "w_qc_hot",
        quality="proxy",
    )
    assert "v_01" in hot_res.qc["clamped"]
    assert hot_res.qc["peak_db_pre_limiter"] > 0.0
    assert hot_res.qc["clip_count_clipped"] > 0

    # 2) Unexpected >2s dead-air silence: 0.4s voice followed by 2.6s silence on silent video
    gap_spec = TimelineSpec(
        clip_audio_mode="keep",
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_silent",
                in_sec=0.0,
                out_sec=2.0,
                hold_sec=1.2,  # 3.2s total
            )
        ],
        voice_clips=[
            TimelineVoiceClip(
                clip_id="vo_01",
                node_id="nod_vo",
                start_sec=0.0,
                in_sec=0.0,
                out_sec=0.4,
            )
        ],
    )
    gap_res = render_timeline_media_sync(
        spec=gap_spec,
        media_paths={
            "nod_silent": synth_media["silent_v"],
            "nod_vo": synth_media["vo_a"],
        },
        work_dir=tmp_path / "w_qc_gap",
        quality="proxy",
    )
    assert len(gap_res.qc["unexpected_silences"]) >= 1
    s0, e0 = gap_res.qc["unexpected_silences"][0]
    assert e0 - s0 >= 2.0


def test_cancel_token_and_watchdog_kill_mid_render(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    # Pre-cancelled token aborts immediately before spawning FFmpeg
    tok_pre = SubprocessCancelToken()
    tok_pre.cancel_and_kill_all()
    spec = TimelineSpec(video_clips=[TimelineVideoClip(clip_id="v_01", node_id="nod_v", in_sec=0.0, out_sec=1.5)])
    with pytest.raises(TimelineRenderCancelled):
        render_timeline_media_sync(
            spec=spec,
            media_paths={"nod_v": synth_media["voiced_v"]},
            work_dir=tmp_path / "w_cancel_pre",
            cancel_token=tok_pre,
        )

    # Watchdog thread triggers cancel mid-flight during a multi-clip xfade render
    many_clips = [
        TimelineVideoClip(
            clip_id=f"v_{i + 1:02d}",
            node_id="nod_v",
            in_sec=0.0,
            out_sec=1.8,
            hold_sec=2.0,
            transition_in=TimelineTransition(
                type="dissolve" if i > 0 else "none",
                duration_sec=0.3 if i > 0 else 0.0,
            ),
        )
        for i in range(12)
    ]
    heavy_spec = TimelineSpec(resolution="1080p", video_clips=many_clips)
    tok_live = SubprocessCancelToken()
    t_start = time.monotonic()
    t_stage1_started: list[float] = []

    def _on_progress(pct: int, _stage: str) -> None:
        if pct >= 8 and not t_stage1_started:
            t_stage1_started.append(time.monotonic())

    def _flag_after_inflight() -> bool:
        now = time.monotonic()
        if t_stage1_started:
            return (now - t_stage1_started[0]) >= 0.15
        return (now - t_start) >= 2.0

    stop_ev, wd = start_cancel_watchdog_thread(
        tok_live,
        _flag_after_inflight,
        poll_interval_sec=0.08,
    )
    try:
        with pytest.raises(TimelineRenderCancelled):
            render_timeline_media_sync(
                spec=heavy_spec,
                media_paths={"nod_v": synth_media["voiced_v"]},
                work_dir=tmp_path / "w_cancel_live",
                quality="final",
                progress_cb=_on_progress,
                cancel_token=tok_live,
            )
    finally:
        stop_ev.set()
        wd.join(timeout=5.0)
    t_ref = t_stage1_started[0] if t_stage1_started else t_start
    assert (time.monotonic() - t_ref) < 15.0


def test_p1_3_short_sfx_clamp_sub50ms_overrun_and_audio_overhang_tail_trim_xfade(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    # 1) 0.10s short SFX (> 0.02s threshold, < old 0.15s threshold) + 30ms video overrun (<= 50ms)
    short_sfx = _make_audio(tmp_path / "click_100ms.wav", duration=0.10, freq_hz=1200)
    spec_short = TimelineSpec(
        clip_audio_mode="keep",
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_v",
                in_sec=0.0,
                out_sec=2.03,  # 30ms overrun past 2.00s video -> clamped even though <= +0.05s!
            )
        ],
        sfx_clips=[
            TimelineSfxClip(
                clip_id="sfx_short",
                source_type="canvas_node",
                node_id="nod_click",
                start_sec=0.1,
                in_sec=0.0,
                out_sec=0.45,  # exceeds 0.10s -> clamped to 0.10s!
            )
        ],
    )
    res_short = render_timeline_media_sync(
        spec=spec_short,
        media_paths={
            "nod_v": synth_media["voiced_v"],
            "nod_click": short_sfx,
        },
        work_dir=tmp_path / "w_p1_3_short",
        quality="proxy",
    )
    assert res_short.path.is_file()
    assert "sfx_short" in res_short.qc["clamped"]
    assert "v_01" in res_short.qc["clamped"]

    # 2) Video with audio overhang (1.40s video + 1.64s audio, muxed WITHOUT -shortest):
    # trimming [1.48, 1.64] lands past last video frame PTS -> Stage 1 retries stepped-back in_s
    # so Stage 2 xfade does not crash on a 0-video-frame segment!
    overhang_mp4 = tmp_path / "audio_overhang.mp4"
    subprocess.run(
        [
            _ff(),
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "color=c=purple:s=160x90:d=1.40:r=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=480:duration=1.64",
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
            "-ar",
            "44100",
            "-ac",
            "2",
            str(overhang_mp4),
        ],
        check=True,
        capture_output=True,
    )
    spec_overhang = TimelineSpec(
        fps=24,
        video_clips=[
            TimelineVideoClip(
                clip_id="v_tail",
                node_id="nod_overhang",
                in_sec=1.48,
                out_sec=1.64,
                hold_sec=0.35,
            ),
            TimelineVideoClip(
                clip_id="v_next",
                node_id="nod_v2",
                in_sec=0.0,
                out_sec=0.8,
                transition_in=TimelineTransition(type="dissolve", duration_sec=0.15),
            ),
        ],
    )
    res_overhang = render_timeline_media_sync(
        spec=spec_overhang,
        media_paths={
            "nod_overhang": overhang_mp4,
            "nod_v2": synth_media["voiced_v"],
        },
        work_dir=tmp_path / "w_p1_3_overhang",
        quality="proxy",
    )
    assert res_overhang.path.is_file()
    assert "v_tail" in res_overhang.qc["clamped"]
    assert any("回退入点" in w for w in res_overhang.qc["warnings"])


def test_p3_3_all_video_clips_muted_treated_as_intentionally_silent(
    tmp_path: Path,
    synth_media: dict[str, Path],
) -> None:
    spec = TimelineSpec(
        clip_audio_mode="keep",
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_voiced",
                in_sec=0.0,
                out_sec=1.6,
                muted=True,
            ),
            TimelineVideoClip(
                clip_id="v_02",
                node_id="nod_voiced",
                in_sec=0.0,
                out_sec=1.6,
                muted=True,
            ),
        ],
    )
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={"nod_voiced": synth_media["voiced_v"]},
        work_dir=tmp_path / "w_p3_3_muted",
        quality="proxy",
    )
    assert res.path.is_file()
    assert res.qc["unexpected_silences"] == []


def test_agent_qc_distinguishes_97_frame_source_from_96_frame_project(tmp_path: Path) -> None:
    """Recreate the 480p source / four-second 720p timeline from the field test."""
    from app.agents.ops.timeline_rules import _format_timeline_qc_for_agent

    source = _make_video(tmp_path / "source.mp4", size="854x480", duration=4.04, freq_hz=None)
    result = render_timeline_media_sync(
        spec=TimelineSpec(
            resolution="720p",
            fps=24,
            canvas_ratio="16:9",
            video_clips=[TimelineVideoClip(clip_id="v1", node_id="n1", in_sec=0.0, out_sec=4.0)],
        ),
        media_paths={"n1": source},
        work_dir=tmp_path / "output",
    )
    assert imageio_ffmpeg.count_frames_and_secs(str(source))[0] == 97
    assert imageio_ffmpeg.count_frames_and_secs(str(result.path))[0] == 96
    report = _format_timeline_qc_for_agent(result.qc)
    assert "源视频1 854×480 4.04s" in report
    assert "工程取段 0.000–4.000s" in report
    assert "导出 1280×720 4.00s" in report
    assert "像素尺寸有变化" in report
    assert "未逐帧验证" in report
    assert str(tmp_path) not in report


def test_legacy_rough_cut_qc_compares_video_but_does_not_claim_audio_checks(tmp_path: Path) -> None:
    from app.agents.ops.timeline_rules import _format_timeline_qc_for_agent
    from app.services.rough_cut import render_rough_cut_media_sync

    source = _make_video(tmp_path / "input.mp4", size="320x180", duration=1, freq_hz=None)
    qc = {}
    render_rough_cut_media_sync(
        clip_paths=[source],
        audio_path=None,
        bgm_path=None,
        bgm_volume_db=-12,
        raw_subtitle_text="",
        resolution="720p",
        ratio="auto",
        transition="cut",
        work_dir=tmp_path,
        qc=qc,
    )
    report = _format_timeline_qc_for_agent(qc)
    assert "源视频1 320×180" in report
    assert "导出 1280×720" in report
    assert "意外静音" not in report


def test_qc_does_not_invent_file_metadata_from_project_settings() -> None:
    from app.agents.ops.timeline_rules import _format_timeline_qc_for_agent
    from app.services.rough_cut import measured_video_spec

    result = _format_timeline_qc_for_agent(
        {
            "video_sources": [measured_video_spec(0, 0, 0)],
            "video_output": measured_video_spec(0, 0, 0),
            "planned_duration_sec": 4,
            "actual_duration_sec": 4,  # renderer fallback
        }
    )
    assert "导出 尺寸未知 时长未知" in result
    assert "源视频1 尺寸未知 时长未知" in result
    assert "实际 4.00s" not in result
    assert "像素尺寸有变化" not in result
