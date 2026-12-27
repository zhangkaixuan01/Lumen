"""Cross-client project invariants and local FFmpeg output checks. No remote media."""

from __future__ import annotations

import io
import json
import re
import subprocess
import wave
import xml.etree.ElementTree as ET
from pathlib import Path

import imageio_ffmpeg
import pytest
from fastapi import HTTPException

from app.api.v1.timeline import _parse_and_resolve_spec
from app.services.audio_clip import _run_audio_process_sync
from app.services.clip_range import clip_window, valid_clip_span
from app.services.timeline_audio import native_duck_filter, tail_warnings
from app.services.timeline_renderer import render_timeline_media_sync
from app.services.timeline_spec import (
    TimelineBgmSpec,
    TimelineSpec,
    TimelineSubtitleCue,
    TimelineSubtitleSpec,
    TimelineTransition,
    TimelineVideoClip,
    TimelineVoiceClip,
    apply_timeline_ops,
    compute_timeline_layout,
    export_timeline_to_fcpxml,
    normalize_timeline_spec,
    parse_srt_to_cues,
    resolve_timeline_anchors,
    split_video_clip,
)
from app.services.video_clip import _run_video_clips_pipeline_sync, build_normalized_srt

CASES = json.loads((Path(__file__).parent / "fixtures/timeline_cases.json").read_text())


def _project(length=4, **args):
    return TimelineSpec(
        video_clips=[TimelineVideoClip(clip_id="one", node_id="v", out_sec=length, **args)], loudness_normalize=False
    )


def _voice(start=2, length=1, **args):
    return TimelineVoiceClip(clip_id="voice", node_id="wav", start_sec=start, out_sec=length, **args)


@pytest.mark.parametrize("case", CASES["splits"])
def test_split_is_contiguous_without_padding(case):
    spec = _project(speed=case["speed"], hold_sec=case["hold"])
    before = compute_timeline_layout(spec)
    if not case["ok"]:
        with pytest.raises(ValueError):
            split_video_clip(spec, "one", case["at"])
        assert len(spec.video_clips) == 1
        return
    split, _ = split_video_clip(spec, "one", case["at"])
    result, _ = normalize_timeline_spec(split)
    left, right = result.video_clips
    assert left.out_sec == right.in_sec == pytest.approx(case["at"] * case["speed"])
    assert compute_timeline_layout(result).total_duration_sec == before.total_duration_sec


@pytest.mark.parametrize("case", CASES["transitions"])
def test_transition_threshold_and_anchors(case):
    spec = _project()
    spec.video_clips.append(
        TimelineVideoClip(
            clip_id="two",
            node_id="v",
            out_sec=4,
            transition_in=TimelineTransition(type="dissolve", duration_sec=case["seconds"]),
        )
    )
    spec.voice_clips = [_voice(anchor_clip_id="two", anchor_offset_sec=0.5)]
    projected, _ = resolve_timeline_anchors(spec)
    assert compute_timeline_layout(projected).total_duration_sec == case["total"]
    assert projected.voice_clips[0].start_sec == case["voice"]


def _set_subtitle(spec, text):
    return apply_timeline_ops(
        spec, [{"type": "set_subtitle", "srt": text}], node_resolver=lambda *_: None, sfx_resolver=lambda *_: None
    ).spec


def test_target_language_multiline_and_old_broken_nodes():
    spec = _set_subtitle(_project(), CASES["bilingual"])
    assert [c.text for c in spec.subtitle.cues] == ["Hello"]
    assert [c.text for c in parse_srt_to_cues(CASES["multiline"], 4)] == ["寄给明天\n请看[1-3]页", "海[2024-2025]"]
    assert "00:00:00,240 --> 00:00:00,540" in build_normalized_srt("[240-410]寄[410-540]给", 4)
    for body in CASES["residue"]:
        with pytest.raises(ValueError, match="时间"):
            _set_subtitle(spec, "1\n00:00:00,240 --> 00:00:00,410\n" + body)
        assert spec.subtitle.cues[0].text == "Hello"
        old = spec.model_copy(deep=True)
        old.subtitle.cues[0].text = body
        assert _parse_and_resolve_spec(old.model_dump()).subtitle.cues[0].text == body
        with pytest.raises(HTTPException, match="时间码"):
            _parse_and_resolve_spec(old.model_dump(), exporting=True)


def test_partial_import_refused_and_original_track_preserved():
    def make(n):
        return "\n\n".join(
            f"{i + 1}\n00:{i // 60:02d}:{i % 60:02d},000 --> 00:{i // 60:02d}:{i % 60:02d},600\n句{i + 1}"
            for i in range(n)
        )

    spec = _project(300)
    spec.subtitle = TimelineSubtitleSpec(cues=[TimelineSubtitleCue(id="sub", text="原文", start_sec=0, end_sec=1)])
    assert len(_set_subtitle(spec, make(200)).subtitle.cues) == 200
    for sample in (make(201), make(1) + "字" * 500, make(1) + "\n\n2\n00:05:00,000 --> 00:05:01,000\n超时"):
        with pytest.raises(ValueError):
            _set_subtitle(spec, sample)
        assert spec.subtitle.cues[0].text == "原文"


@pytest.mark.parametrize(("length", "start", "loop"), [(0.5, 0, True), (0.473, 0.09, True), (0.473, 0.09, False)])
def test_fcpxml_music_covers_absolute_frames(length, start, loop):
    project = CASES["project"]
    spec = _project(project["length"])
    spec.bgm = TimelineBgmSpec(node_id="bgm", in_sec=start, loop=loop)
    media = {
        "v": {"duration_sec": project["length"], "rel_path": "media/v.mp4"},
        "bgm": {"rel_path": "media/a.wav", "duration_sec": length},
    }
    root = ET.fromstring(export_timeline_to_fcpxml(spec, media))
    music = root.findall(".//asset-clip[@audioRole='music']")

    def frames(s):
        return 0 if s == "0s" else int(s.split("/")[0])

    cursor = 0
    for i, seg in enumerate(music):
        assert frames(seg.get("offset")) == cursor
        assert frames(seg.get("start")) == round((start if i == 0 else 0) * project["fps"])
        cursor += frames(seg.get("duration"))
    assert cursor == (project["frames"] if loop else round((length - start) * project["fps"]))
    if length == project["music"]:
        assert len(music) == project["repeats"]


def test_duck_and_overrun_bounds():
    assert native_duck_filter([_voice(muted=True), _voice(4)], 4) is None
    assert native_duck_filter([_voice(), _voice(2.5)], 4) == native_duck_filter([_voice(length=1.5)], 4)
    spec = _project()
    spec.voice_clips = [_voice(3, 2), _voice(4.5, 1.5), _voice(3, 2, muted=True), _voice(3, 1)]
    warnings = tail_warnings(spec, 4)
    assert len(warnings) == 2 and "1.000" in warnings[0] and "1.500" in warnings[1]


def _ff(*args):
    return subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y", *map(str, args)],
        capture_output=True,
        check=True,
        timeout=30,
    )


def _video(path, video=4, audio=4):
    _ff(
        "-f",
        "lavfi",
        "-i",
        f"color=blue:s=160x90:d={video}:r=24",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={audio}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-ac",
        "2",
        path,
    )
    return path


def _rms(path, start):
    output = _ff("-ss", start, "-t", "0.4", "-i", path, "-af", "volumedetect", "-f", "null", "-")
    return float(re.search(r"mean_volume: ([-0-9.]+) dB", output.stderr.decode()).group(1))


def test_rendered_native_level_recovers_around_voice_and_ignores_bgm(tmp_path):
    paths = {"v": _video(tmp_path / "v.mp4"), "wav": tmp_path / "silence.wav"}
    # Silent voice/BGM fixtures isolate the native track's measured gain.
    _ff("-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", 1, paths["wav"])

    def mix(name, mode, voice, bgm):
        spec = _project()
        spec.clip_audio_mode = mode
        spec.voice_clips = voice
        spec.bgm = bgm
        output = render_timeline_media_sync(spec=spec, media_paths=paths, work_dir=tmp_path / name, quality="proxy")
        return [_rms(output.path, t) for t in (0.5, 2.25, 3.25)]

    keep = mix("keep", "keep", [_voice()], None)
    assert min(keep) > -45
    duck = mix("duck", "duck", [_voice()], None)
    assert duck == pytest.approx([keep[0], keep[1] - 10.46, keep[2]], abs=0.8)
    bgm = mix("bgm", "duck", [_voice(muted=True)], TimelineBgmSpec(node_id="wav"))
    assert bgm == pytest.approx(keep, abs=0.8)


def test_qc_records_decodable_tail_retry_range(tmp_path):
    # Longer audio track makes the reported container tail exceed the last decodable frame.
    video = _video(tmp_path / "tail.mp4", video=1.8, audio=2)
    spec = _project(2, in_sec=1.9, title="尾镜")
    result = render_timeline_media_sync(
        spec=spec, media_paths={"v": video}, work_dir=tmp_path / "render", quality="proxy"
    )
    source = result.qc["video_sources"][0]
    assert source["requested_in_sec"] == 1.9 and source["requested_out_sec"] == 2
    assert source["title"] == "尾镜" and source["clip_id"] == "one"
    assert source["in_sec"] < 1.9 and "one" in result.qc["clamped"]


def test_clip_precision_untrimmed_tail_and_empty_burn(tmp_path):
    assert clip_window(0.5, 0.7, 4) == (0.5, 0.7)
    assert not valid_clip_span(0.5, 0.699)
    with pytest.raises(ValueError):
        clip_window(0.0005, 0.20049, 1)  # FFmpeg sees 0.001–0.200, only 199 ms.
    assert not valid_clip_span(1e308, 1e308)
    video = _video(tmp_path / "source.mp4", video=4.04, audio=4.04)
    options = dict(
        ffmpeg_exe=imageio_ffmpeg.get_ffmpeg_exe(),
        src_video_path=video,
        has_audio=True,
        clip_specs=[(0, 4, "clip")],
        raw_subtitle_text="1\n00:00:05,000 --> 00:00:06,000\n超时",
        work_dir=tmp_path,
        through_eof=True,
    )
    with pytest.raises(ValueError, match="没有可烧录"):
        _run_video_clips_pipeline_sync(**options, require_subtitles=True)
    outputs = _run_video_clips_pipeline_sync(**options)
    clip = tmp_path / "trimmed.mp4"
    clip.write_bytes(outputs[0][1])
    frames = _ff("-i", clip, "-vf", "scale=1:1", "-pix_fmt", "gray", "-f", "rawvideo", "-").stdout
    assert len(frames) == 97
    audio = tmp_path / "tail.wav"
    with wave.open(str(audio), "wb") as w:
        w.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        w.writeframes(b"\x00\x00" * 154350 + b"\x00\x40" * 1764)
    data, _ = _run_audio_process_sync(
        ffmpeg_exe=imageio_ffmpeg.get_ffmpeg_exe(),
        in_path=audio,
        start_sec=0,
        eff_end=3.5,
        through_eof=True,
        fade_in_sec=0,
        fade_out_sec=0,
        volume_gain_db=0,
        normalize_loudness=False,
        output_format="wav",
        work_dir=tmp_path,
    )
    with wave.open(io.BytesIO(data)) as w:
        assert w.getnframes() == 156114
        w.setpos(156113)
        assert w.readframes(1) == b"\x00\x40"


def test_extract_audio_honors_the_first_millisecond(tmp_path):
    from app.services.audio_clip import _run_extract_audio_from_video_sync

    source = tmp_path / "millisecond.wav"
    with wave.open(str(source), "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        w.writeframes(b"\x00\x40" * 24 + b"\x00\x00" * 4800)
    audio, _ = _run_extract_audio_from_video_sync(
        ffmpeg_exe=imageio_ffmpeg.get_ffmpeg_exe(), in_path=source, start_sec=0.001, work_dir=tmp_path
    )
    with wave.open(io.BytesIO(audio)) as w:
        assert w.getnframes() == 4800
        assert w.readframes(1) == b"\x00\x00"


def test_windowed_alignment_does_not_fail_on_the_next_shots_words():
    text = "[0-1]开场[1-4]正片"
    result = build_normalized_srt(text, 1, clip_start_sec=0, clip_end_sec=1)
    assert "开场" in result and "正片" not in result


@pytest.mark.parametrize("mode", ["global", "shot", "music"])
def test_rough_cut_native_level_is_independent_of_music_and_recovers_after_narration(tmp_path, mode):
    from app.services.rough_cut import _run_ffmpeg_pipeline_sync

    video = _video(tmp_path / "legacy.mp4", video=2, audio=2)
    silence = tmp_path / "empty.wav"
    _ff("-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", 1, silence)
    final, _ = _run_ffmpeg_pipeline_sync(
        ffmpeg_exe=imageio_ffmpeg.get_ffmpeg_exe(),
        clip_paths=[video],
        audio_path=silence if mode == "global" else None,
        clip_voiceover_paths=[silence] if mode == "shot" else None,
        bgm_path=silence if mode != "shot" else None,
        clip_audio_mode="duck",
        width=160,
        height=90,
        work_dir=tmp_path,
    )
    reference = _rms(video, 1.4)
    assert _rms(final, 1.4) == pytest.approx(reference, abs=0.8)
    assert _rms(final, 0.2) == pytest.approx(reference - (0 if mode == "music" else 10.46), abs=0.8)
