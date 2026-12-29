"""Offline, repeatable creation and revision checks with actual local media."""

import io
import subprocess
from pathlib import Path

import imageio_ffmpeg
import pytest
from PIL import Image

from app.services.video_clip import extract_video_frame_sync


@pytest.fixture
def variable_clip(tmp_path: Path) -> Path:
    # Red at 2s, green at 2.1s, blue at 2.5s. There is no frame boundary at 2.31s.
    clip = tmp_path / "offset.mp4"
    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            "32x32",
            "-r",
            "10",
            "-i",
            "pipe:0",
            "-vf",
            "setpts='2/TB+if(eq(N,2),5,N)'",
            "-fps_mode",
            "vfr",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            str(clip),
        ],
        input=b"".join(Image.new("RGB", (32, 32), c).tobytes() for c in ("red", "lime", "blue")),
        check=True,
    )
    return clip


def test_exact_frame_means_displayed_at_requested_time(variable_clip):
    png, _, _ = extract_video_frame_sync(variable_clip, which="timestamp", timestamp_sec=0.31, exact=True)
    assert Image.open(io.BytesIO(png)).getpixel((10, 10))[1] > 220


def test_selected_revision_cannot_be_replaced_by_parent():
    from types import SimpleNamespace

    from app.agents.execution_scope import bind_scope

    blue = SimpleNamespace(id="blue", title="雾蓝版本", node_type="image", version=1, output={"url": "blue.png"})
    scope = bind_scope("再浅一点，其他都别动", [blue], ["blue"])
    assert scope.local_edit and scope.edit_base == "blue"


@pytest.mark.parametrize(
    "which,seconds,index",
    [("first", None, 0), ("last", None, 2), ("timestamp", 0.5, 2), ("before", 0.5, 1), ("before", 0.31, 1)],
)
def test_presentation_receipt_and_event_boundary(variable_clip, which, seconds, index):
    info = {}
    png, _, _ = extract_video_frame_sync(
        variable_clip, which=which, timestamp_sec=seconds, exact=True, sample_info=info
    )
    assert info["frame_index"] == index
    assert info["pts_sec"] == pytest.approx(2 + [0, 0.1, 0.5][index])
    assert info["presentation_sec"] == pytest.approx([0, 0.1, 0.5][index])
    assert Image.open(io.BytesIO(png)).getpixel((10, 10))[index] > 220


def test_frame_before_missing_event_rejected():
    from app.agents.execution_scope import instruction_scope
    from app.agents.ops.media_clip_plan import frame_position

    assert instruction_scope("取1.50秒正在显示的画面").frame_only
    assert instruction_scope("截取关门前一帧").frame_only
    with pytest.raises(ValueError, match="位置无效"):
        frame_position({"which": False})
    assert frame_position({"which": "before", "timestamp_sec": 1.37}) == ("before", 1.37, True, False)
    for op in ({"exact": True}, {"timestamp_sec": None}):
        with pytest.raises(ValueError, match="默认取尾帧"):
            frame_position(op)
    for arg in (None, 0, -1, "inf"):
        with pytest.raises(ValueError):
            frame_position({"which": "before", "timestamp_sec": arg})


def png_bytes(color, size=(80, 40)):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, "PNG")
    return output.getvalue()


def test_source_scope_and_masked_pixel_protection():
    from app.agents.execution_scope import bind_scope
    from app.agents.image_revision import bind_edit_source, edit_notice
    from app.models.canvas import CanvasNode
    from app.orchestration.image_evidence import apply_region, compare_images, measure_region
    from app.orchestration.media_processing import _synthesize_bbox_mask_bytes_sync

    def image(name, url):
        return CanvasNode(
            id=name, title=name, node_type="image", status="done", version=1, output={"url": url, "ratio": "2:1"}
        )

    a, b, c = image("黄盆", "a"), image("雾蓝", "b"), image("新稿", "")
    nodes = {n.id: n for n in [a, b, c]}
    scope = bind_scope("再浅一点", [a, b], [b.id])
    with pytest.raises(ValueError, match="选中"):
        bind_edit_source(scope, c, {a.id}, nodes, {}, None)
    with pytest.raises(ValueError, match="标注"):
        bind_edit_source(scope, c, {b.id}, nodes, {}, {"source_image_url": "a"})
    with pytest.raises(ValueError, match="选区"):
        bind_edit_source(scope, c, {b.id}, nodes, {}, {"mask_bbox_pct": {"x0": 0}})
    params = {"reference_images": [a.id]}
    ep = bind_edit_source(scope, c, {a.id, b.id}, nodes, params, {"point_tags": ["<point>1 2</point>"]})
    assert ep["source_image_url"] == "b" and "近似" in edit_notice([ep], nodes)
    assert params["ratio"] == "2:1"
    restart = bind_scope("从黄盆重新来，只改盆的色调", [a, b], [b.id])
    assert bind_edit_source(restart, c, {a.id, b.id}, nodes, {}, None)["source_image_url"] == "a"
    quoted = bind_scope("从「黄盆」重新来", [a, b], [b.id])
    assert bind_edit_source(quoted, c, {a.id, b.id}, nodes, {}, None)["source_image_url"] == "a"
    with pytest.raises(ValueError, match="底图"):
        bind_edit_source(quoted, c, {b.id}, {b.id: b, c.id: c}, {}, None)
    keep = bind_scope("不要从黄盆重新来，只改当前颜色", [a, b], [b.id])
    assert bind_edit_source(keep, c, {a.id, b.id}, nodes, {}, None)["source_image_url"] == "b"
    assert bind_scope("把这张的背包换成绿色", [b], [b.id]).local_edit
    assert not bind_scope("用同一人物画新场景", [b], [b.id]).local_edit
    whole = bind_scope("可以整张重绘，其他都不变", [a, b], [b.id])
    assert bind_edit_source(whole, c, set(), nodes, {}, None) is None
    base = png_bytes("orange")
    new = png_bytes("green", (160, 80))
    mask = _synthesize_bbox_mask_bytes_sync(80, 40, 25, 25, 75, 75)
    assert measure_region(base, mask) == {"size": [80, 40], "bounds": [20, 10, 60, 30], "coverage": 0.25}
    data, _ = apply_region(base, new, mask)
    diff = compare_images(base, data)
    assert diff["changed_fraction"] == pytest.approx(0.25, abs=0.04) and diff["changed_bounds"] == [20, 10, 60, 30]
    assert Image.open(io.BytesIO(data)).size == (160, 80)
    assert not compare_images(base, png_bytes("red", (40, 80)))["comparable"]
    for bad in (png_bytes("black"), png_bytes("white", (40, 80))):
        with pytest.raises(ValueError):
            measure_region(base, bad)


def test_video_without_track_is_not_a_silent_recording(variable_clip):
    from app.agents.audio_evidence import probe_audio_signal

    assert probe_audio_signal(variable_clip, None).state == "no_track"


@pytest.mark.parametrize("fps", [24, 25, 30])
def test_move_one_cut_no_ripple(fps):
    from app.agents.execution_scope import instruction_scope
    from app.agents.ops.timeline_scope import verify_timeline_scope
    from app.services.timeline_spec import TimelineSpec, apply_timeline_ops, compute_timeline_layout

    before = TimelineSpec(
        fps=fps,
        revision=1,
        video_clips=[
            {"clip_id": "a", "node_id": "first", "out_sec": 3},
            {"clip_id": "b", "node_id": "second", "in_sec": 1, "out_sec": 3},
            {"clip_id": "c", "node_id": "third", "out_sec": 2},
        ],
        voice_clips=[{"clip_id": "v", "node_id": "voice", "start_sec": 1, "out_sec": 5}],
    )
    scope = instruction_scope("把第一个切点再提前两帧，保留声音")

    def move(n):
        return apply_timeline_ops(
            before,
            [{"op": "shift_cut_frames", "clip_id": "b", "frames": n}],
            node_resolver=lambda *_: None,
            sfx_resolver=lambda *_: None,
        )

    res = move(-2)
    playback = instruction_scope("切点再提早两帧，旁白别动。请在原工程内调整，给我能继续改的工程和播放文件。")
    assert playback.playback_file
    verify_timeline_scope(playback, "project", before, res.spec)
    with pytest.raises(ValueError, match="工程"):
        verify_timeline_scope(playback, "project", before, move(-1).spec)
    verify_timeline_scope(scope, "project", before, res.spec)
    layout = compute_timeline_layout(res.spec)
    assert round(layout.clips[1].start_sec * fps) == 3 * fps - 2
    assert layout.clips[2].start_sec == 5 and layout.total_duration_sec == 7
    assert before.voice_clips == res.spec.voice_clips and before.video_clips[0].out_sec == 3
    assert str(3 * fps - 2) in res.change_summary[0]
    with pytest.raises(ValueError, match="工程"):
        verify_timeline_scope(scope, "project", before, move(-1).spec)
    with pytest.raises(ValueError, match="足够"):
        move(-2 * fps)
    verify_timeline_scope(scope, "project", res.spec, res.spec.model_copy(deep=True), render_only=True)
    with pytest.raises(ValueError, match="切点"):
        verify_timeline_scope(scope, "project", res.spec, res.spec.model_copy(deep=True))
    with pytest.raises(ValueError, match="工程"):
        verify_timeline_scope(instruction_scope("第一个切点提前两帧，不要联动"), "project", before, move(-1).spec)
    with pytest.raises(ValueError, match="保留切点"):
        verify_timeline_scope(instruction_scope("不要移动切点"), "project", before, res.spec)
    res.spec.voice_clips[0].start_sec = 1.1
    with pytest.raises(ValueError, match="声音"):
        verify_timeline_scope(scope, "project", before, res.spec)
    for invalid in [True, 0.5, "2", 0]:
        with pytest.raises(ValueError, match="非零整数"):
            move(invalid)


async def test_motion_notes_do_not_claim_constant_velocity(tmp_path):
    from app.agents.perception import build_video_keyframes_sheet
    from app.services.video_evidence import motion_summary

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    for moving in (True, False):
        clip = tmp_path / f"motion{moving}.mp4"
        raw = b""
        for i in range(16):
            frame = Image.new("L", (96, 54))
            x = 5 + 4 * i if moving else 5
            frame.paste(255, (x, 23, x + 10, 32))
            raw += frame.tobytes()
        subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-s",
                "96x54",
                "-r",
                "8",
                "-i",
                "pipe:0",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(clip),
            ],
            input=raw,
            check=True,
        )
        if moving:
            notes = []
            assert await build_video_keyframes_sheet(clip, motion_notes=notes)
            assert "重心" in notes[0] and "不能" in notes[0] and "16 张" in notes[0]
        else:
            data = motion_summary(clip, exe)
            assert "0.00 / 0.00 / 0.00" in data and "重心" not in data


def test_velocity_only_when_one_compact_patch_can_be_followed():
    from app.services.video_evidence import _color_path

    frames = []
    for x in (4, 6, 8, 10, 15, 20, 25, 27, 29, 31):
        image = Image.new("RGB", (96, 54), "grey")
        image.paste("orange", (x, 20, x + 8, 26))
        frames.append(image.tobytes())
    assert "+16.7 / +41.7 / +16.7" in _color_path(frames)
    assert not _color_path([*frames[:3], Image.new("RGB", (96, 54)).tobytes(), *frames[4:]])


def test_source_and_geometry_validation_before_edit():
    from app.agents.execution_scope import bind_scope
    from app.agents.image_revision import (
        _compute_bbox_pct_from_annotation,
        _extract_point_999_from_annotation,
        bind_edit_source,
    )
    from app.core.media_versions import effective_version
    from app.models.canvas import CanvasNode

    assert (
        effective_version({"url": "candidate", "active_version": 1, "versions": [{"version": 1, "url": "other"}]}, 1)
        is None
    )
    for pt in ({"x_pct": 5}, {"x": -1, "y": 0.1}, {"x": True, "y": 1}):
        with pytest.raises(ValueError, match="点标"):
            _extract_point_999_from_annotation({"point_norm": pt})
    assert _extract_point_999_from_annotation({"point_norm": {"x": 0.5, "y": 0.25}}) == (500, 250)
    with pytest.raises(ValueError, match="选区"):
        _compute_bbox_pct_from_annotation({"mask_bbox_pct": {"x0": 2, "y0": 10, "x1": 20}})
    with pytest.raises(ValueError, match="越界"):
        _compute_bbox_pct_from_annotation({"region_norm": {"x": 0.95, "y": 0, "w": 0.3, "h": 0.3}})
    base = CanvasNode(id="orig", node_type="image", title="雨站", output={"url": "a"}, status="done", version=1)
    scope = bind_scope("只改背包，不可以整张重绘", [base], [base.id])
    assert bind_edit_source(scope, base, set(), {base.id: base}, {}, None)["edit_source"]["version"] == 1
    with pytest.raises(ValueError, match="蒙版"):
        bind_edit_source(scope, base, set(), {base.id: base}, {}, {"mask_url": "a"})
    with pytest.raises(ValueError, match="底图已经换版"):
        bind_edit_source(scope, base, set(), {base.id: base}, {}, {"edit_source": {"id": "orig", "version": 2}})
    with pytest.raises(ValueError, match="精确"):
        from app.agents.ops.media_clip_plan import frame_position

        frame_position({"which": "before", "timestamp_sec": 0.5, "exact": False})


def test_native_speech_timing_around_inserted_gap():
    from app.services.audio_clip_dialogue import edited_dialogue
    from app.services.subtitle_timing import insert_timed_gap

    output = {
        "subtitle": {
            "sentences": [
                {"text": "第一句", "start_time": 0, "end_time": 2000},
                {"text": "第二句", "start_time": 2000, "end_time": 4000},
            ]
        }
    }
    fields = edited_dialogue(output, start=0, end=None, duration=4, speed=1, output_duration=4.3, gap=(2, 0.3))
    assert "00:00:00,000 --> 00:00:02,000" in fields["subtitle_srt"]
    assert "00:00:02,300 --> 00:00:04,300" in fields["subtitle_srt"]
    assert "00:00:03,300" in insert_timed_gap("[1.0s–3.0s] 同一句", 4, 2, 0.3)


@pytest.mark.parametrize(("source_rate", "fps"), [(24, 24), (25, 25), (30, 30), (30, 24)])
def test_rendered_cut_is_on_the_project_frame_with_no_audio_encoder_delay(tmp_path, source_rate, fps):
    from app.services.timeline_renderer import render_timeline_media_sync
    from app.services.timeline_spec import TimelineSpec, apply_timeline_ops
    from app.services.video_evidence import _samples

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    paths = {}
    for key in ("red", "blue"):
        paths[key] = tmp_path / f"{key}.mp4"
        frames = [Image.new("RGB", (64, 36), key).tobytes()] * (source_rate * 2)
        if key == "blue" and source_rate == fps:
            # The first visible source frame after moving the right in-point.
            frames[source_rate - 2] = Image.new("RGB", (64, 36), "lime").tobytes()
        subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                "64x36",
                "-r",
                str(source_rate),
                "-i",
                "pipe:0",
                "-f",
                "lavfi",
                "-i",
                "sine=duration=2",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(paths[key]),
            ],
            input=b"".join(frames),
            check=True,
        )
    spec = TimelineSpec(
        fps=fps,
        clip_audio_mode="keep",
        video_clips=[
            {"clip_id": "a", "node_id": "red", "out_sec": 1},
            {"clip_id": "b", "node_id": "blue", "in_sec": 1, "out_sec": 2},
        ],
    )
    moved = apply_timeline_ops(
        spec,
        [{"op": "shift_cut_frames", "clip_id": "b", "frames": -2}],
        node_resolver=lambda *_: None,
        sfx_resolver=lambda *_: None,
    ).spec
    out = render_timeline_media_sync(
        spec=moved, media_paths=paths, work_dir=tmp_path / "render", quality="proxy" if source_rate == fps else "final"
    )
    decoded = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-i",
            str(out.path),
            "-an",
            "-vf",
            "showinfo=checksum=0,scale=2:2",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    )
    clock, rows = _samples(decoded.stderr.decode())
    assert len(rows) == 2 * fps
    assert all(pts * clock * fps == n for n, pts, _ in rows)
    raw = decoded.stdout
    colors = [max(range(3), key=raw[i : i + 3].__getitem__) for i in range(0, len(raw), 12)]
    cut = fps - 2
    assert colors[:cut] == [0] * cut
    assert colors[cut] == (1 if source_rate == fps else 2)
    assert colors[cut + 1 :] == [2] * (fps + 1)


async def test_user_loop_without_mask_cannot_be_replaced_by_a_rectangular_guess():
    from types import SimpleNamespace

    from app.agents.tools.generation_tools import _maybe_inherit_spatial_annotation_mask
    from app.models.canvas import CanvasNode

    node = CanvasNode(id="pic", node_type="image", output={"url": "original"})
    deps = SimpleNamespace(
        selected_node_ids=["pic"],
        aliases=SimpleNamespace(resolve=lambda token, **kw: token),
        spatial_annotations=[
            {"node_id": "pic", "kind": "loop", "region_norm": {"x": 0.1, "y": 0.1, "w": 0.6, "h": 0.5}}
        ],
    )
    with pytest.raises(ValueError, match="手绘选区"):
        await _maybe_inherit_spatial_annotation_mask(
            nd=node,
            deps=deps,
            merged_params={},
            upstream_by_target={},
            raw_item={"params": {"mask_bbox_pct": {"x0": 0, "x1": 100, "y0": 0, "y1": 100}}},
        )
