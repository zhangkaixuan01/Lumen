"""Regression tests for Round-2 final review fixes across Timeline FFmpeg renderer,
ASS `**重点词**` wrapping/pause alignment, still-image `scale/pos_x/pos_y` zoompan,
and `video_clip.py` `Image.MAX_IMAGE_PIXELS` guard."""

from __future__ import annotations

import subprocess
from pathlib import Path

import imageio_ffmpeg
import pytest
from PIL import Image

from app.services.audio_clip import (
    _strip_trailing_clause_punct,
    align_script_to_audio_pauses_sync,
)
from app.services.image_studio import MAX_STUDIO_IMAGE_PIXELS
from app.services.timeline_renderer import (
    _build_image_zoompan_filter,
    _build_stage1_normalize_cmd,
    _build_video_clip_visual_filter,
    _escape_ass_text_with_highlights,
    _format_ass_text_with_highlights,
    _wrap_cjk_subtitle_text,
)
from app.services.timeline_spec import TimelineVideoClip
from app.services.video_clip import extract_video_frame_sync


def test_p1_2_cjk_subtitle_wrap_and_ass_highlight_escape_zero_stray_asterisks() -> None:
    boundary_cases = [
        "测试前缀刚好卡在边界上**重点词**后续文本",
        "测试前缀刚好卡在边界上**重点词**，后续文本",
        "**超长连续高亮重点词需要跨行折断测试**推进",
        "普通无高亮长句折行测试需要均匀断行不产生孤字",
        "前缀**A**单字高亮与**超过四十个字符的超长连续高亮重点句子确保正则扩展后绝不残留任何星号标记测试**收尾",
    ]
    widths = [6.0, 8.0, 9.5, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.5, 18.0]

    for raw in boundary_cases:
        for max_w in widths:
            wrapped = _wrap_cjk_subtitle_text(raw, max_w)
            assert wrapped
            assert "****" not in wrapped
            for ln in wrapped.split("\n"):
                assert ln.count("**") % 2 == 0, f"Unbalanced ** in line={ln!r} (max_w={max_w})"
                assert "****" not in ln

            escaped_default = _escape_ass_text_with_highlights(wrapped)
            escaped_bold = _format_ass_text_with_highlights(wrapped, "bold_short")
            assert "**" not in escaped_default, (
                f"Residual ** in ASS output={escaped_default!r} from wrapped={wrapped!r} (max_w={max_w})"
            )
            assert "**" not in escaped_bold
            if "**" in raw:
                assert r"{\1c&H004DE1FF&}" in escaped_default
                assert r"{\1c&H00FFFFFF&}" in escaped_bold


def test_p1_2_pause_aligner_balances_multi_clause_highlights_and_trailing_punct(
    tmp_path: Path,
) -> None:
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    wav_path = tmp_path / "pauses.wav"
    fc_audio = (
        "sine=f=420:d=0.80[b1];anullsrc=r=24000:cl=mono:d=0.22[s1];"
        "sine=f=500:d=0.65[b2];anullsrc=r=24000:cl=mono:d=0.22[s2];"
        "sine=f=560:d=0.85[b3];anullsrc=r=24000:cl=mono:d=0.22[s3];"
        "sine=f=450:d=0.65[b4];"
        "[b1][s1][b2][s2][b3][s3][b4]concat=n=7:v=0:a=1[a]"
    )
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-filter_complex",
            fc_audio,
            "-map",
            "[a]",
            "-ar",
            "24000",
            "-ac",
            "1",
            str(wav_path),
        ],
        check=True,
        capture_output=True,
    )
    wav_bytes = wav_path.read_bytes()

    # Direct helper checks for trailing clause punctuation inside and outside `**...**`
    assert _strip_trailing_clause_punct("**重点词**，") == "**重点词**"
    assert _strip_trailing_clause_punct("**重点词，**") == "**重点词**"
    assert _strip_trailing_clause_punct("**，**") == ""

    scripts = [
        "**你还在手动剪辑吗？太慢了！**赶紧试试**全自动粗剪，**一秒出片。",
        "今天告诉大家**一个超神技巧，**马上学起来",
        "第一句普通台词！**第二句整句高亮！**",
    ]
    for script in scripts:
        for max_chars in (15, 10):
            cues = align_script_to_audio_pauses_sync(
                wav_bytes,
                script,
                max_clause_chars=max_chars,
            )
            assert len(cues) >= 2
            for cue in cues:
                txt = cue["text"]
                assert txt
                assert "****" not in txt, f"Empty **** found in cue={txt!r}"
                assert txt.count("**") % 2 == 0, f"Unbalanced ** in cue={txt!r}"
                ass_out = _escape_ass_text_with_highlights(txt)
                assert "**" not in ass_out, f"Stray ** remained after ASS escape: {ass_out!r}"

    # Specifically verify comma-split highlight boundary has no trailing comma or leaked highlight
    cues_split = align_script_to_audio_pauses_sync(
        wav_bytes,
        "**你还在手动剪辑吗？太慢了！**赶紧试试**全自动粗剪，**一秒出片。",
        max_clause_chars=10,
    )
    assert [c["text"] for c in cues_split] == [
        "**你还在手动剪辑吗？**",
        "**太慢了！**",
        "赶紧试试**全自动粗剪**",
        "一秒出片",
    ]


@pytest.mark.parametrize("motion", ["ken_burns_in", "ken_burns_out"])
def test_p1_1_ffmpeg_video_ken_burns_crop_keeps_center_locked(
    tmp_path: Path,
    motion: str,
) -> None:
    """Empirically verify via real FFmpeg execution that `vf_crop` dynamically tracks per-frame
    scaled width/height instead of freezing `iw`/`ih` at `config_input()` time."""
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    target_w, target_h = 320, 180
    fps = 24
    dur = 1.0

    # Black 320x180 video with a crisp 8x8 bright white center marker centered at (160, 90)
    src_mp4 = tmp_path / f"center_dot_{motion}.mp4"
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            (
                f"color=c=black:s={target_w}x{target_h}:d={dur}:r={fps},"
                f"drawbox=x={target_w // 2 - 4}:y={target_h // 2 - 4}:w=8:h=8:color=white:t=fill"
            ),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "12",
            "-pix_fmt",
            "yuv420p",
            str(src_mp4),
        ],
        check=True,
        capture_output=True,
    )

    vclip = TimelineVideoClip(
        clip_id="v_kb",
        node_id="nod_src",
        media_type="video",
        motion=motion,  # type: ignore[arg-type]
        scale=1.15,
        pos_x=0.0,
        pos_y=0.0,
        in_sec=0.0,
        out_sec=dur,
    )
    vf = _build_video_clip_visual_filter(vclip, target_w, target_h, dur)
    assert "(iw-ow)" not in vf and "(ih-oh)" not in vf

    # Decode rendered frames directly as RGB24 rawvideo
    proc = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-nostats",
            "-i",
            str(src_mp4),
            "-vf",
            vf,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    frame_size = target_w * target_h * 3
    raw = proc.stdout
    n_frames = len(raw) // frame_size
    assert n_frames >= 20

    cx_target = target_w // 2
    cy_target = target_h // 2

    for label, f_idx in (("start", 0), ("middle", n_frames // 2), ("end", n_frames - 1)):
        frame_bytes = raw[f_idx * frame_size : (f_idx + 1) * frame_size]
        im = Image.frombytes("RGB", (target_w, target_h), frame_bytes)

        # 1) Exact center pixel (160, 90) must stay bright white (> 200) on start, mid, and end frames
        r_c, g_c, b_c = im.getpixel((cx_target, cy_target))
        assert min(r_c, g_c, b_c) > 200, (
            f"{motion} {label} frame center pixel drifted dark: RGB=({r_c},{g_c},{b_c})"
        )

        # 2) Compute bright-pixel centroid to verify sub-pixel centering stability
        xs: list[int] = []
        ys: list[int] = []
        gray = im.convert("L")
        px = gray.load()
        assert px is not None
        for y in range(target_h):
            for x in range(target_w):
                if px[x, y] > 128:
                    xs.append(x)
                    ys.append(y)
        assert xs and ys
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        assert abs(mean_x - (target_w - 1) * 0.5) <= 1.5, (
            f"{motion} {label} X centroid drifted: {mean_x:.2f}"
        )
        assert abs(mean_y - (target_h - 1) * 0.5) <= 1.5, (
            f"{motion} {label} Y centroid drifted: {mean_y:.2f}"
        )


def test_p2_3_image_zoompan_honors_scale_pos_x_pos_y(tmp_path: Path) -> None:
    # fx = 0.5 * (1 + 0.5) = 0.7500; fy = 0.5 * (1 - 0.5) = 0.2500
    zp_none = _build_image_zoompan_filter(
        motion="none",
        n_frames=24,
        target_w=640,
        target_h=360,
        fps=24,
        scale=1.4,
        pos_x=0.5,
        pos_y=-0.5,
    )
    assert "z='1.4000'" in zp_none
    assert "x='(iw-iw/zoom)*0.7500'" in zp_none
    assert "y='(ih-ih/zoom)*0.2500'" in zp_none

    zp_default_none = _build_image_zoompan_filter(
        motion="none",
        n_frames=24,
        target_w=640,
        target_h=360,
        fps=24,
        scale=1.0,
        pos_x=0.5,
        pos_y=-0.5,
    )
    assert "z='1':x='0':y='0'" in zp_default_none

    zp_kbi = _build_image_zoompan_filter(
        motion="ken_burns_in",
        n_frames=24,
        target_w=640,
        target_h=360,
        fps=24,
        scale=1.4,
        pos_x=0.5,
        pos_y=-0.5,
    )
    # z_lo = 1.4, z_hi = round(1.4 * 1.12, 4) = 1.568 -> dz = 0.1680
    assert "z='1.4000+0.1680*on/23'" in zp_kbi
    assert "x='(iw-iw/zoom)*0.7500'" in zp_kbi
    assert "y='(ih-ih/zoom)*0.2500'" in zp_kbi

    zp_pan = _build_image_zoompan_filter(
        motion="pan_left",
        n_frames=24,
        target_w=640,
        target_h=360,
        fps=24,
        scale=1.4,
        pos_x=0.5,
        pos_y=-0.5,
    )
    assert "z='1.4000'" in zp_pan
    assert "y='(ih-ih/zoom)*0.2500'" in zp_pan

    zp_shake = _build_image_zoompan_filter(
        motion="shake",
        n_frames=24,
        target_w=640,
        target_h=360,
        fps=24,
        scale=1.4,
        pos_x=0.5,
        pos_y=-0.5,
    )
    assert "z='1.4000'" in zp_shake
    assert "(iw-iw/zoom)*0.7500+" in zp_shake
    assert "(ih-ih/zoom)*0.2500+" in zp_shake

    # Stage-1 command builder must forward vclip.scale / pos_x / pos_y into _build_image_zoompan_filter
    vclip = TimelineVideoClip(
        clip_id="v_img",
        node_id="nod_img",
        media_type="image",
        motion="ken_burns_in",
        scale=1.4,
        pos_x=0.5,
        pos_y=-0.5,
        in_sec=0.0,
        out_sec=0.5,
    )
    src_png = tmp_path / "quadrants.png"
    norm_mp4 = tmp_path / "norm_img.mp4"
    im = Image.new("RGB", (640, 360), (20, 20, 20))
    # Paint upper-right quadrant bright green so framing bias (pos_x=0.5, pos_y=-0.5) is verifiable via FFmpeg
    for y in range(0, 180):
        for x in range(320, 640):
            im.putpixel((x, y), (30, 230, 60))
    im.save(src_png, format="PNG")

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = _build_stage1_normalize_cmd(
        ffmpeg_exe=exe,
        src_path=src_png,
        norm_path=norm_mp4,
        vclip=vclip,
        in_s=0.0,
        out_s=0.5,
        speed=1.0,
        target_d=0.5,
        target_w=320,
        target_h=180,
        fps=24,
        fade_in_black=0.0,
        fade_out_black=0.0,
        use_clip_audio=False,
        preset="ultrafast",
        crf="23",
        audio_bitrate="96k",
    )
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "(iw-iw/zoom)*0.7500" in fc
    assert "(ih-ih/zoom)*0.2500" in fc
    subprocess.run(cmd, check=True, capture_output=True)
    assert norm_mp4.is_file() and norm_mp4.stat().st_size > 512


def test_p1_3_video_clip_extract_frame_enforces_max_studio_image_pixels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    vid_path = tmp_path / "tiny.mp4"
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:d=0.4:r=12",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(vid_path),
        ],
        check=True,
        capture_output=True,
    )

    # Simulate an earlier caller setting a tiny Pillow pixel cap (smaller than 320*180 = 57,600)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10_000)
    png_bytes, w, h = extract_video_frame_sync(vid_path, which="first", exact=True)
    assert (w, h) == (320, 180)
    assert len(png_bytes) > 100
    assert Image.MAX_IMAGE_PIXELS == MAX_STUDIO_IMAGE_PIXELS
