"""Unit tests for the pure Timeline Studio core (`app.services.timeline_spec`)."""

from __future__ import annotations

import copy
import json
import math
import re
import xml.etree.ElementTree as ET

import pytest

from app.services.timeline_spec import (
    MAX_SPEC_BYTES,
    MAX_VIDEO_CLIPS,
    TIMELINE_OP_TYPES,
    MediaRefInfo,
    MediaRefReport,
    SfxRefInfo,
    TimelineSpec,
    TimelineSubtitleCue,
    apply_timeline_ops,
    build_initial_timeline_spec,
    build_timeline_spec_from_legacy_request,
    bump_revision,
    clamp_to_media,
    collect_timeline_media_refs,
    compute_timeline_layout,
    export_timeline_to_fcpxml,
    map_source_anchors_to_timeline,
    normalize_sfx_uri,
    normalize_timeline_spec,
    parse_srt_to_cues,
    remap_timeline_node_ids,
    resolve_timeline_anchors,
    serialize_cues_to_srt,
    spec_to_storage_dict,
    split_video_clip,
    strip_timeline_snapshots,
    summarize_timeline_for_agent,
    timeline_brief_marker,
    validate_media_refs,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

NODES: dict[str, MediaRefInfo] = {
    "nod_v1": MediaRefInfo("nod_v1", "video", 1, 4.0, True, "镜头1"),
    "nod_v2": MediaRefInfo("nod_v2", "video", 2, 5.0, True, "镜头2"),
    "nod_v3": MediaRefInfo("nod_v3", "video", 1, 3.0, True, "镜头3"),
    "nod_v4": MediaRefInfo("nod_v4", "video", 1, 6.0, True, "镜头4"),
    "nod_vx": MediaRefInfo("nod_vx", "video", 1, None, False, "未生成"),
    "nod_a1": MediaRefInfo("nod_a1", "audio", 1, 6.0, True, "旁白1"),
    "nod_a2": MediaRefInfo("nod_a2", "audio", 1, 2.0, True, "旁白2"),
    "nod_bgm": MediaRefInfo("nod_bgm", "audio", 3, 20.0, True, "悬疑弦乐"),
    "nod_txt": MediaRefInfo("nod_txt", "text", None, None, True, "字幕"),
}
ALIASES = {
    "@V1": "nod_v1",
    "@V2": "nod_v2",
    "@V3": "nod_v3",
    "@V4": "nod_v4",
    "@A1": "nod_a1",
    "@A2": "nod_a2",
    "@B": "nod_bgm",
}
SFX = {
    "sfx://whoosh_fast_01": SfxRefInfo("sfx://whoosh_fast_01", "快速 Whoosh", 0.75),
    "sfx://boom_low_01": SfxRefInfo("sfx://boom_low_01", "低频 Boom", 1.5),
    "sfx://drone_scifi_01": SfxRefInfo("sfx://drone_scifi_01", "科幻嗡鸣", 8.0),
}


def node_resolver(ref: str) -> MediaRefInfo | None:
    ref = ALIASES.get(ref, ref)
    return NODES.get(ref)


def sfx_resolver(ref: str) -> SfxRefInfo | None:
    uri = normalize_sfx_uri(ref)
    return SFX.get(uri) if uri else None


def V(cid: str, node: str, out: float, **kw) -> dict:
    return {"clip_id": cid, "node_id": node, "out_sec": out, **kw}


def base_dict(**kw) -> dict:
    d = {
        "video_clips": [
            V("v_01", "nod_v1", 4.0, source_duration_sec=4.0, source_version=1),
            V("v_02", "nod_v2", 5.0, source_duration_sec=5.0, source_version=2),
            V("v_03", "nod_v3", 3.0, source_duration_sec=3.0, source_version=1),
        ]
    }
    d.update(kw)
    return d


def make(**kw) -> TimelineSpec:
    spec, _ = normalize_timeline_spec(base_dict(**kw))
    return spec


def ops(spec: TimelineSpec, *op_list: dict, anchor_provider=None):
    return apply_timeline_ops(
        spec,
        list(op_list),
        node_resolver=node_resolver,
        sfx_resolver=sfx_resolver,
        anchor_provider=anchor_provider,
    )


def starts(spec: TimelineSpec) -> list[float]:
    return [c.start_sec for c in compute_timeline_layout(spec).clips]


# ---------------------------------------------------------------------------
# Layout math
# ---------------------------------------------------------------------------


def test_layout_sequential_no_transitions():
    layout = compute_timeline_layout(make())
    assert [c.start_sec for c in layout.clips] == [0.0, 4.0, 9.0]
    assert [c.end_sec for c in layout.clips] == [4.0, 9.0, 12.0]
    assert layout.total_duration_sec == 12.0
    assert set(layout.by_id) == {"v_01", "v_02", "v_03"}


def test_layout_speed_and_hold():
    spec = make(video_clips=[V("v_01", "nod_v1", 4.0, speed=2.0, hold_sec=1.0), V("v_02", "nod_v2", 5.0)])
    layout = compute_timeline_layout(spec)
    assert layout.clips[0].effective_duration_sec == pytest.approx(3.0)
    assert layout.clips[1].start_sec == pytest.approx(3.0)
    assert layout.total_duration_sec == pytest.approx(8.0)


def test_layout_min_effective_duration():
    spec = make(video_clips=[V("v_01", "nod_v1", 0.1, speed=2.0)])
    assert compute_timeline_layout(spec).clips[0].effective_duration_sec == pytest.approx(0.2)


def test_xfade_clamped_by_short_neighbour():
    spec = make(
        video_clips=[
            V("v_01", "nod_v1", 4.0),
            V("v_02", "nod_v2", 1.0, transition_in={"type": "dissolve", "duration_sec": 1.0}),
        ]
    )
    cl = compute_timeline_layout(spec).clips[1]
    assert cl.transition_type == "dissolve"
    assert cl.transition_sec == pytest.approx(0.35)
    assert cl.start_sec == pytest.approx(4.0 - 0.35)


def test_xfade_clamped_to_1_5_max():
    spec = make(
        video_clips=[
            V("v_01", "nod_v4", 6.0, hold_sec=4.0),
            V("v_02", "nod_v4", 6.0, hold_sec=4.0, transition_in={"type": "wipeleft", "duration_sec": 1.5}),
        ]
    )
    raw = spec.model_copy(deep=True)
    raw.video_clips[1].transition_in.duration_sec = 5.0  # bypass normalize clamp
    cl = compute_timeline_layout(raw).clips[1]
    assert cl.transition_sec == pytest.approx(1.5)
    assert compute_timeline_layout(raw).total_duration_sec == pytest.approx(20 - 1.5)


def test_fade_black_has_no_overlap():
    spec = make(video_clips=[V("v_01", "nod_v1", 4.0), V("v_02", "nod_v2", 5.0, transition_in="fade")])
    cl = compute_timeline_layout(spec).clips[1]
    assert cl.transition_type == "fade_black"
    assert cl.start_sec == pytest.approx(4.0)
    assert cl.transition_sec == pytest.approx(0.25)


def test_first_clip_transition_forced_none():
    spec, warns = normalize_timeline_spec(
        base_dict(video_clips=[V("v_01", "nod_v1", 4.0, transition_in={"type": "dissolve", "duration_sec": 1})])
    )
    assert spec.video_clips[0].transition_in.type == "none"
    assert any("首镜" in w for w in warns)


def test_xfade_zero_duration_defaults_and_tiny_becomes_cut():
    spec = make(video_clips=[V("v_01", "nod_v1", 4.0), V("v_02", "nod_v2", 5.0, transition_in={"type": "dissolve"})])
    assert spec.video_clips[1].transition_in.duration_sec == pytest.approx(0.5)
    raw = spec.model_copy(deep=True)
    raw.video_clips[1].transition_in.duration_sec = 0.01
    assert compute_timeline_layout(raw).clips[1].transition_type == "none"


# ---------------------------------------------------------------------------
# Anchors
# ---------------------------------------------------------------------------


def test_anchor_positive_negative_and_clamped_offsets():
    spec = make(
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 2.0,
                "anchor_clip_id": "v_02",
                "anchor_offset_sec": 0.2,
            },
            {
                "clip_id": "vo_02",
                "node_id": "nod_a2",
                "out_sec": 1.0,
                "anchor_clip_id": "v_01",
                "anchor_offset_sec": -1.0,
            },
        ],
        sfx_clips=[
            {
                "clip_id": "sfx_01",
                "sfx_id": "whoosh_fast_01",
                "out_sec": 0.75,
                "anchor_clip_id": "v_02",
                "anchor_offset_sec": -0.15,
            }
        ],
    )
    resolved, warns = resolve_timeline_anchors(spec)
    assert warns == []
    assert resolved.voice_clips[0].start_sec == pytest.approx(4.2)
    assert resolved.voice_clips[1].start_sec == 0.0
    assert resolved.sfx_clips[0].start_sec == pytest.approx(3.85)
    assert resolved.sfx_clips[0].sfx_id == "sfx://whoosh_fast_01"


def test_dangling_anchor_detached_keeps_absolute():
    spec = make(
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 2.0,
                "start_sec": 7.5,
                "anchor_clip_id": "v_99",
                "anchor_offset_sec": 1.0,
            }
        ]
    )
    resolved, warns = resolve_timeline_anchors(spec)
    vo = resolved.voice_clips[0]
    assert vo.anchor_clip_id is None and vo.start_sec == pytest.approx(7.5)
    assert any("v_99" in w and "解除锚定" in w for w in warns)


def test_subtitle_cue_follows_anchor_and_keeps_duration():
    spec = make(
        subtitle={
            "cues": [
                {
                    "id": "sub_01",
                    "start_sec": 4.5,
                    "end_sec": 6.0,
                    "text": "你好",
                    "anchor_clip_id": "v_02",
                    "anchor_offset_sec": 0.5,
                },
                {"id": "sub_02", "start_sec": 1.0, "end_sec": 2.0, "text": "绝对", "anchor_clip_id": None},
            ]
        }
    )
    res = ops(spec, {"type": "trim_video", "clip_id": "v_01", "out_sec": 3.0})
    cue = next(c for c in res.spec.subtitle.cues if c.id == "sub_01")
    assert cue.start_sec == pytest.approx(3.5)
    assert cue.end_sec == pytest.approx(5.0)
    other = next(c for c in res.spec.subtitle.cues if c.id == "sub_02")
    assert other.start_sec == pytest.approx(1.0)


def test_dangling_subtitle_anchor_warning():
    spec = make(subtitle={"cues": [{"id": "s1", "start_sec": 1, "end_sec": 2, "text": "x", "anchor_clip_id": "gone"}]})
    resolved, warns = resolve_timeline_anchors(spec)
    assert resolved.subtitle.cues[0].anchor_clip_id is None
    assert any("字幕" in w for w in warns)


def test_anchor_follows_reorder():
    spec = make(
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 2.0,
                "anchor_clip_id": "v_03",
                "anchor_offset_sec": 0.5,
            }
        ]
    )
    res = ops(spec, {"type": "reorder_videos", "order": ["v_03", "v_01", "v_02"]})
    assert res.spec.voice_clips[0].start_sec == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------


def _split_fixture() -> TimelineSpec:
    return make(
        video_clips=[V("v_01", "nod_v1", 4.0, hold_sec=1.0, transition_in="none"), V("v_02", "nod_v2", 5.0)],
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 1.0,
                "anchor_clip_id": "v_01",
                "anchor_offset_sec": 1.0,
            }
        ],
        sfx_clips=[
            {
                "clip_id": "sfx_01",
                "sfx_id": "boom_low_01",
                "out_sec": 1.0,
                "anchor_clip_id": "v_01",
                "anchor_offset_sec": 3.0,
            }
        ],
        subtitle={
            "cues": [
                {
                    "id": "sub_01",
                    "start_sec": 2.5,
                    "end_sec": 3.5,
                    "text": "后半",
                    "anchor_clip_id": "v_01",
                    "anchor_offset_sec": 2.5,
                }
            ]
        },
    )


def test_split_reanchors_by_absolute_start():
    spec, warns = split_video_clip(_split_fixture(), "v_01", 2.0)
    ids = [c.clip_id for c in spec.video_clips]
    assert ids == ["v_01", "v_03", "v_02"]
    first, second = spec.video_clips[0], spec.video_clips[1]
    assert first.out_sec == pytest.approx(2.0) and first.hold_sec == 0.0
    assert second.in_sec == pytest.approx(2.0) and second.out_sec == pytest.approx(4.0)
    assert second.hold_sec == pytest.approx(1.0)
    assert second.transition_in.type == "none"
    assert spec.voice_clips[0].anchor_clip_id == "v_01" and spec.voice_clips[0].start_sec == pytest.approx(1.0)
    sfx = spec.sfx_clips[0]
    assert sfx.anchor_clip_id == "v_03" and sfx.anchor_offset_sec == pytest.approx(1.0)
    assert sfx.start_sec == pytest.approx(3.0)
    cue = spec.subtitle.cues[0]
    assert cue.anchor_clip_id == "v_03" and cue.start_sec == pytest.approx(2.5) and cue.end_sec == pytest.approx(3.5)
    assert compute_timeline_layout(spec).total_duration_sec == pytest.approx(10.0)


def test_split_with_speed_maps_source_time():
    spec = make(video_clips=[V("v_01", "nod_v4", 6.0, speed=2.0)])
    out, _ = split_video_clip(spec, "v_01", 1.0, new_clip_id="v_b")
    assert out.video_clips[0].out_sec == pytest.approx(2.0)
    assert out.video_clips[1].clip_id == "v_b" and out.video_clips[1].in_sec == pytest.approx(2.0)


@pytest.mark.parametrize("at", [0.0, 0.05, 3.95, 4.5, 99.0])
def test_split_rejects_bad_points(at):
    with pytest.raises(ValueError):
        split_video_clip(_split_fixture(), "v_01", at)


def test_split_unknown_clip_and_duplicate_id():
    with pytest.raises(ValueError, match="找不到"):
        split_video_clip(_split_fixture(), "nope", 1.0)
    with pytest.raises(ValueError, match="已存在"):
        split_video_clip(_split_fixture(), "v_01", 1.0, new_clip_id="v_02")


# ---------------------------------------------------------------------------
# Normalize
# ---------------------------------------------------------------------------


def test_normalize_clamps_and_warns():
    raw = base_dict(
        fps=60,
        canvas_ratio="7:3",
        video_clips=[
            V("v_01", "nod_v1", 9.0, source_duration_sec=4.0, speed=5.0, volume_db=-100, hold_sec=20),
            V("v_01", "nod_v2", 1.0, in_sec=1.0),
        ],
        sfx_clips=[
            {"clip_id": "sfx_01", "sfx_id": "sfx://whoosh_fast_01", "out_sec": 0.7, "lane": 9, "fade_in_sec": 30}
        ],
    )
    spec, warns = normalize_timeline_spec(raw)
    c0, c1 = spec.video_clips
    assert c0.speed == 2.0 and c0.volume_db == -48.0 and c0.hold_sec == 10.0
    assert c0.out_sec == 4.0
    assert c1.clip_id != "v_01"
    assert c1.out_sec == pytest.approx(1.1)
    assert spec.fps == 30
    assert spec.canvas_ratio == "auto"
    assert spec.sfx_clips[0].lane == 3
    assert spec.sfx_clips[0].fade_in_sec <= 0.7
    assert len(warns) >= 6


def test_normalize_fps_rounding_and_default():
    assert normalize_timeline_spec(base_dict(fps=23.976))[0].fps == 24
    assert normalize_timeline_spec(base_dict(fps=25))[0].fps == 25


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_normalize_rejects_nan_inf(bad):
    raw = base_dict()
    raw["video_clips"][0]["out_sec"] = bad
    with pytest.raises(ValueError, match="格式无效"):
        normalize_timeline_spec(raw)


def test_normalize_rejects_empty_and_garbage():
    with pytest.raises(ValueError, match="至少需要一个视频"):
        normalize_timeline_spec({"video_clips": []})
    with pytest.raises(ValueError, match="至少需要一个视频"):
        normalize_timeline_spec({})
    with pytest.raises(ValueError):
        normalize_timeline_spec("nope")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        normalize_timeline_spec({"video_clips": [{"clip_id": "v"}]})


def test_normalize_count_limits():
    raw = {"video_clips": [V(f"v_{i}", "nod_v1", 1.0) for i in range(MAX_VIDEO_CLIPS + 1)]}
    with pytest.raises(ValueError, match="上限"):
        normalize_timeline_spec(raw)
    raw = base_dict(sfx_clips=[{"clip_id": f"s{i}", "sfx_id": "boom_low_01", "out_sec": 1} for i in range(49)])
    with pytest.raises(ValueError, match="音效"):
        normalize_timeline_spec(raw)


def test_normalize_total_duration_limit():
    raw = {"video_clips": [V(f"v_{i}", "nod_v1", 30.0) for i in range(21)]}
    with pytest.raises(ValueError, match="600"):
        normalize_timeline_spec(raw)


def test_normalize_size_cap():
    cues = [{"id": f"sub_{i}", "start_sec": i, "end_sec": i + 0.5, "text": "字" * 500} for i in range(150)]
    with pytest.raises(ValueError, match="过大"):
        normalize_timeline_spec(base_dict(subtitle={"cues": cues}))
    small, _ = normalize_timeline_spec(base_dict(subtitle={"cues": cues[:5]}))
    assert len(json.dumps(spec_to_storage_dict(small)).encode()) < MAX_SPEC_BYTES


def test_normalize_invalid_sfx_id_rejected():
    with pytest.raises(ValueError):
        normalize_timeline_spec(base_dict(sfx_clips=[{"clip_id": "s", "sfx_id": "../etc/passwd", "out_sec": 1}]))


def test_normalize_drops_blank_cues_and_fixes_end():
    spec, warns = normalize_timeline_spec(
        base_dict(
            subtitle={
                "style_preset": "weird",
                "cues": [
                    {"id": "a", "start_sec": 2, "end_sec": 1, "text": "x"},
                    {"id": "b", "start_sec": 0, "end_sec": 1, "text": "   "},
                ],
            }
        )
    )
    assert spec.subtitle.style_preset == "cinema_clean"
    assert len(spec.subtitle.cues) == 1 and spec.subtitle.cues[0].end_sec == pytest.approx(2.5)
    assert warns


def test_normalize_legacy_transition_aliases():
    spec = make(
        video_clips=[
            V("v_01", "nod_v1", 4),
            V("v_02", "nod_v2", 5, transition_in="cut"),
            V("v_03", "nod_v3", 3, transition_in="crossfade"),
        ]
    )
    assert spec.video_clips[1].transition_in.type == "none"
    assert spec.video_clips[2].transition_in.type == "dissolve"


# ---------------------------------------------------------------------------
# apply_timeline_ops — video ops
# ---------------------------------------------------------------------------


def test_op_add_video_by_alias_with_position_and_transition():
    res = ops(
        make(),
        {
            "type": "add_video",
            "target": "@V4",
            "after_clip_id": "v_01",
            "transition": "dissolve",
            "transition_sec": 0.6,
        },
    )
    ids = [c.clip_id for c in res.spec.video_clips]
    assert ids == ["v_01", "v_04", "v_02", "v_03"]
    added = res.spec.video_clips[1]
    assert added.node_id == "nod_v4" and added.out_sec == 6.0 and added.source_version == 1
    assert added.transition_in.type == "dissolve" and added.transition_in.duration_sec == pytest.approx(0.6)
    assert res.change_summary and "v_04" in res.change_summary[0]


def test_op_add_video_rejects_bad_nodes():
    with pytest.raises(ValueError, match="需要视频节点"):
        ops(make(), {"type": "add_video", "node_id": "nod_a1"})
    with pytest.raises(ValueError, match="尚未生成"):
        ops(make(), {"type": "add_video", "node_id": "nod_vx"})
    with pytest.raises(ValueError, match="找不到画布节点"):
        ops(make(), {"type": "add_video", "node_id": "nod_missing"})


def test_op_remove_video_detaches_anchored_audio():
    spec = make(
        voice_clips=[
            {"clip_id": "vo_01", "node_id": "nod_a1", "out_sec": 2, "anchor_clip_id": "v_02", "anchor_offset_sec": 0.5}
        ]
    )
    res = ops(spec, {"type": "remove_video", "clip_id": "v_02"})
    assert [c.clip_id for c in res.spec.video_clips] == ["v_01", "v_03"]
    vo = res.spec.voice_clips[0]
    assert vo.anchor_clip_id is None and vo.start_sec == pytest.approx(4.5)
    assert any("解除锚定" in w for w in res.warnings)


def test_op_remove_last_video_rejected():
    spec = make(video_clips=[V("v_01", "nod_v1", 4.0)])
    with pytest.raises(ValueError, match="最后一个"):
        ops(spec, {"type": "remove_video", "clip_id": "v_01"})


def test_op_reorder_variants():
    res = ops(make(), {"type": "reorder_videos", "clip_id": "v_03", "to_index": 0})
    assert [c.clip_id for c in res.spec.video_clips] == ["v_03", "v_01", "v_02"]
    with pytest.raises(ValueError, match="缺少"):
        ops(make(), {"type": "reorder_videos", "order": ["v_02", "v_01"]})
    with pytest.raises(ValueError, match="重复"):
        ops(make(), {"type": "reorder_videos", "order": ["v_02", "v_02", "v_01"]})


def test_op_reorder_moves_transition_off_first_clip():
    spec = make(video_clips=[V("v_01", "nod_v1", 4), V("v_02", "nod_v2", 5, transition_in="dissolve")])
    res = ops(spec, {"type": "reorder_videos", "order": ["v_02", "v_01"]})
    assert res.spec.video_clips[0].transition_in.type == "none"


def test_op_trim_and_clamp():
    res = ops(make(), {"type": "trim_video", "clip_id": "v_02", "in_sec": 0.5, "out_sec": 9.0, "hold_sec": 0.6})
    c = res.spec.video_clips[1]
    assert (c.in_sec, c.out_sec, c.hold_sec) == (0.5, 5.0, 0.6)
    assert any("截断" in w for w in res.warnings)
    res2 = ops(make(), {"type": "trim_video", "clip_id": "v_02", "duration_sec": 2.0})
    assert res2.spec.video_clips[1].out_sec == pytest.approx(2.0)
    with pytest.raises(ValueError):
        ops(make(), {"type": "trim_video", "clip_id": "v_02", "in_sec": 3.0, "out_sec": 3.05})
    with pytest.raises(ValueError):
        ops(make(), {"type": "trim_video", "clip_id": "v_02"})


def test_op_set_speed_clamped():
    res = ops(make(), {"type": "set_video_speed", "clip_id": "v_01", "speed": 4})
    assert res.spec.video_clips[0].speed == 2.0
    assert any("钳制" in w for w in res.warnings)


def test_op_set_video_audio():
    res = ops(
        make(),
        {"type": "set_video_audio", "clip_id": "v_01", "muted": True, "volume_db": -3},
        {"type": "set_video_audio", "clip_audio_mode": "keep"},
    )
    c = res.spec.video_clips[0]
    assert c.muted is True and c.volume_db == -3
    assert res.spec.clip_audio_mode == "keep"
    with pytest.raises(ValueError):
        ops(make(), {"type": "set_video_audio", "clip_audio_mode": "loud"})


def test_op_set_transition_all_and_first_clip():
    res = ops(make(), {"type": "set_transition", "all": True, "transition": "slideleft", "duration_sec": 0.4})
    assert [c.transition_in.type for c in res.spec.video_clips] == ["none", "slideleft", "slideleft"]
    res2 = ops(make(), {"type": "set_transition", "clip_id": "v_01", "transition": "dissolve"})
    assert res2.spec.video_clips[0].transition_in.type == "none"
    assert any("首镜" in w for w in res2.warnings)
    with pytest.raises(ValueError, match="不支持的转场"):
        ops(make(), {"type": "set_transition", "clip_id": "v_02", "transition": "spin3d"})


def test_op_set_transition_clamp_warning():
    spec = make(video_clips=[V("v_01", "nod_v1", 4), V("v_02", "nod_v2", 1.0)])
    res = ops(spec, {"type": "set_transition", "clip_id": "v_02", "transition": "dissolve", "duration_sec": 1.2})
    assert any("实际为 0.35" in w for w in res.warnings)


def test_op_split_video():
    res = ops(_split_fixture(), {"type": "split_video", "clip_id": "v_01", "at_sec": 2.0})
    assert [c.clip_id for c in res.spec.video_clips] == ["v_01", "v_03", "v_02"]
    assert res.spec.sfx_clips[0].anchor_clip_id == "v_03"


def test_ambiguous_node_reference_lists_candidates():
    spec = make(video_clips=[V("v_01", "nod_v1", 4), V("v_02", "nod_v1", 4)])
    with pytest.raises(ValueError, match=r"v_01、v_02"):
        ops(spec, {"type": "trim_video", "target": "@V1", "out_sec": 3})
    with pytest.raises(ValueError, match="多个"):
        ops(spec, {"type": "trim_video", "target": "nod_v1", "out_sec": 3})
    res = ops(make(), {"type": "trim_video", "target": "@V2", "out_sec": 3})
    assert res.spec.video_clips[1].out_sec == 3


def test_unknown_ref_and_op_type_errors():
    with pytest.raises(ValueError, match="找不到视频片段"):
        ops(make(), {"type": "trim_video", "clip_id": "v_99", "out_sec": 1})
    with pytest.raises(ValueError, match="不受支持"):
        ops(make(), {"type": "explode"})
    with pytest.raises(ValueError, match="不能为空"):
        ops(make())
    with pytest.raises(ValueError, match="第 2 个操作"):
        ops(
            make(),
            {"type": "set_video_speed", "clip_id": "v_01", "speed": 1.5},
            {"type": "set_video_speed", "clip_id": "v_01", "speed": "fast"},
        )


def test_ops_are_pure_and_do_not_bump_revision():
    spec = make(revision=7)
    before = spec.model_dump()
    res = ops(spec, {"type": "remove_video", "clip_id": "v_03"})
    assert spec.model_dump() == before
    assert res.spec.revision == 7
    assert bump_revision(res.spec).revision == 8


def test_all_contract_op_types_registered():
    expected = {
        "add_video",
        "remove_video",
        "reorder_videos",
        "trim_video",
        "shift_cut_frames",
        "set_video_speed",
        "set_video_audio",
        "set_transition",
        "add_voice",
        "update_voice",
        "remove_voice",
        "add_sfx",
        "update_sfx",
        "remove_sfx",
        "add_transition_sfx",
        "fit_video_to_voice",
        "snap_to_anchors",
        "set_bgm",
        "clear_bgm",
        "shift_subtitle",
        "set_subtitle",
        "set_canvas_format",
        "split_video",
    }
    assert expected == set(TIMELINE_OP_TYPES)


# ---------------------------------------------------------------------------
# apply_timeline_ops — audio ops
# ---------------------------------------------------------------------------


def test_op_add_voice_anchored_and_auto_anchor():
    res = ops(
        make(),
        {"type": "add_voice", "target": "@A1", "anchor_clip_id": "@V2", "anchor_offset_sec": 0.3},
        {"type": "add_voice", "node_id": "nod_a2", "start_sec": 10.0},
        {"type": "add_voice", "node_id": "nod_a2", "start_sec": 1.0, "anchor": False},
    )
    v1, v2, v3 = res.spec.voice_clips
    assert (v1.clip_id, v1.anchor_clip_id, v1.start_sec, v1.out_sec) == ("vo_01", "v_02", 4.3, 6.0)
    assert v2.anchor_clip_id == "v_03" and v2.anchor_offset_sec == pytest.approx(1.0)
    assert v3.anchor_clip_id is None and v3.start_sec == 1.0
    with pytest.raises(ValueError, match="需要音频节点"):
        ops(make(), {"type": "add_voice", "node_id": "nod_v1"})


def test_op_update_voice_variants():
    spec = make(
        voice_clips=[
            {"clip_id": "vo_01", "node_id": "nod_a1", "out_sec": 2, "anchor_clip_id": "v_02", "anchor_offset_sec": 0.5}
        ]
    )
    res = ops(spec, {"type": "update_voice", "clip_id": "vo_01", "start_sec": 5.0, "volume_db": -3})
    vo = res.spec.voice_clips[0]
    assert vo.anchor_clip_id == "v_02" and vo.anchor_offset_sec == pytest.approx(1.0) and vo.volume_db == -3
    res = ops(spec, {"type": "update_voice", "clip_id": "vo_01", "shift_sec": -0.25})
    assert res.spec.voice_clips[0].start_sec == pytest.approx(4.25)
    res = ops(spec, {"type": "update_voice", "clip_id": "vo_01", "anchor_clip_id": None})
    vo = res.spec.voice_clips[0]
    assert vo.anchor_clip_id is None and vo.start_sec == pytest.approx(4.5)
    res = ops(spec, {"type": "update_voice", "target": "@A1", "anchor_clip_id": "v_03"})
    vo = res.spec.voice_clips[0]
    assert (
        vo.anchor_clip_id == "v_03"
        and vo.start_sec == pytest.approx(4.5)
        and vo.anchor_offset_sec == pytest.approx(-4.5)
    )
    with pytest.raises(ValueError, match="未提供"):
        ops(spec, {"type": "update_voice", "clip_id": "vo_01"})


def test_op_remove_voice():
    spec = make(voice_clips=[{"clip_id": "vo_01", "node_id": "nod_a1", "out_sec": 2}])
    res = ops(spec, {"type": "remove_voice", "clip_id": "vo_01"})
    assert res.spec.voice_clips == []


def test_op_add_sfx_builtin_and_node_auto_lane():
    res = ops(
        make(),
        {"type": "add_sfx", "sfx_id": "boom_low_01", "start_sec": 4.0},
        {"type": "add_sfx", "sfx_id": "sfx://whoosh_fast_01", "start_sec": 4.2},
        {"type": "add_sfx", "node_id": "@A2", "start_sec": 9.0, "volume_db": -10},
    )
    s1, s2, s3 = res.spec.sfx_clips
    assert s1.sfx_id == "sfx://boom_low_01" and s1.lane == 0 and s1.anchor_clip_id == "v_02"
    assert s2.lane == 1
    assert s3.source_type == "canvas_node" and s3.node_id == "nod_a2" and s3.volume_db == -10
    with pytest.raises(ValueError, match="格式无效"):
        ops(make(), {"type": "add_sfx", "sfx_id": "Bad ID!"})
    with pytest.raises(ValueError, match="找不到内置音效"):
        ops(make(), {"type": "add_sfx", "sfx_id": "sfx://nope_01"})


def test_op_update_and_remove_sfx():
    spec = make(
        sfx_clips=[
            {"clip_id": "sfx_01", "sfx_id": "boom_low_01", "out_sec": 1.5, "start_sec": 2},
            {"clip_id": "sfx_02", "sfx_id": "whoosh_fast_01", "out_sec": 0.7, "start_sec": 6},
        ]
    )
    res = ops(spec, {"type": "update_sfx", "clip_id": "sfx_01", "lane": 2, "muted": True})
    assert res.spec.sfx_clips[0].lane == 2 and res.spec.sfx_clips[0].muted
    res = ops(spec, {"type": "update_sfx", "target": "sfx://whoosh_fast_01", "volume_db": -12})
    assert res.spec.sfx_clips[1].volume_db == -12
    res = ops(spec, {"type": "remove_sfx", "clip_ids": ["sfx_01", "sfx_02"]})
    assert res.spec.sfx_clips == []


def test_op_add_transition_sfx_and_restraint():
    res = ops(make(), {"type": "add_transition_sfx", "sfx_id": "whoosh_fast_01"})
    assert len(res.spec.sfx_clips) == 2
    a, b = res.spec.sfx_clips
    assert (a.anchor_clip_id, a.anchor_offset_sec, a.start_sec) == ("v_02", -0.15, 3.85)
    assert (b.anchor_clip_id, b.start_sec) == ("v_03", 8.85)
    again = ops(res.spec, {"type": "add_transition_sfx"})
    assert len(again.spec.sfx_clips) == 2
    assert any("跳过 2" in s for s in again.change_summary)
    assert any("未新增" in w for w in again.warnings)


def test_op_add_transition_sfx_skips_crowded_cut_only():
    spec = make(sfx_clips=[{"clip_id": "sfx_07", "sfx_id": "boom_low_01", "out_sec": 1.5, "start_sec": 9.1}])
    res = ops(spec, {"type": "add_transition_sfx", "offset_sec": -0.2})
    new = [s for s in res.spec.sfx_clips if s.clip_id != "sfx_07"]
    assert len(new) == 1 and new[0].anchor_clip_id == "v_02" and new[0].clip_id == "sfx_08"
    res2 = ops(make(), {"type": "add_transition_sfx", "cuts": ["v_01", "v_03"]})
    assert [s.anchor_clip_id for s in res2.spec.sfx_clips] == ["v_03"]
    assert any("首镜" in w for w in res2.warnings)


def test_op_add_transition_sfx_xfade_centres_on_overlap():
    spec = make(
        video_clips=[
            V("v_01", "nod_v1", 4),
            V("v_02", "nod_v2", 5, transition_in={"type": "dissolve", "duration_sec": 1.0}),
        ]
    )
    res = ops(spec, {"type": "add_transition_sfx"})
    s = res.spec.sfx_clips[0]
    assert s.start_sec == pytest.approx(3.0 + 0.5 - 0.15)
    assert s.anchor_offset_sec == pytest.approx(0.35)


def test_op_fit_video_to_voice_hold_mode():
    spec = make(
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 6.0,
                "anchor_clip_id": "v_01",
                "anchor_offset_sec": 0.0,
            }
        ]
    )
    res = ops(spec, {"type": "fit_video_to_voice", "voice_clip_id": "vo_01"})
    assert res.spec.video_clips[0].hold_sec == pytest.approx(2.0)
    assert starts(res.spec)[1] == pytest.approx(6.0)
    res_all = ops(spec, {"type": "fit_video_to_voice"})
    assert res_all.spec.video_clips[0].hold_sec == pytest.approx(2.0)


def test_op_fit_video_to_voice_speed_mode_and_limits():
    spec = make(voice_clips=[{"clip_id": "vo_01", "node_id": "nod_a1", "out_sec": 5.0, "anchor_clip_id": "v_01"}])
    res = ops(spec, {"type": "fit_video_to_voice", "clip_id": "v_01", "mode": "speed"})
    c = res.spec.video_clips[0]
    assert c.speed == pytest.approx(0.8) and c.hold_sec == 0.0
    long_spec = make(
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 6.0,
                "anchor_clip_id": "v_03",
                "anchor_offset_sec": 1.0,
            }
        ]
    )
    res = ops(long_spec, {"type": "fit_video_to_voice", "clip_id": "v_03", "mode": "speed"})
    c = res.spec.video_clips[2]
    assert c.speed == 0.5 and c.hold_sec == pytest.approx(1.0)
    assert any("钳制" in w for w in res.warnings)
    with pytest.raises(ValueError, match="mode"):
        ops(spec, {"type": "fit_video_to_voice", "mode": "stretch"})
    res = ops(make(), {"type": "fit_video_to_voice", "clip_id": "v_02"})
    assert any("没有锚定的配音" in w for w in res.warnings)


def test_op_snap_to_anchors():
    spec = make(
        sfx_clips=[
            {
                "clip_id": "sfx_01",
                "sfx_id": "boom_low_01",
                "out_sec": 1.5,
                "anchor_clip_id": "v_02",
                "anchor_offset_sec": 0.2,
            },
            {"clip_id": "sfx_02", "sfx_id": "boom_low_01", "out_sec": 1.5, "start_sec": 11.0, "anchor_clip_id": None},
        ]
    )
    calls = []

    def provider(s: TimelineSpec) -> list[dict]:
        calls.append(s)
        return [
            {"t": 4.45, "kind": "beat", "clip_id": None, "role": "bgm"},
            {"t": 4.1, "kind": "motion", "clip_id": "v_02", "role": "video"},
            {"t": 4.21, "kind": "onset", "clip_id": "sfx_01", "role": "sfx"},
            {"t": float("nan"), "kind": "beat"},
        ]

    res = ops(
        spec, {"type": "snap_to_anchors", "clip_ids": ["sfx_01", "sfx_02"], "kinds": ["beat"]}, anchor_provider=provider
    )
    s1, s2 = res.spec.sfx_clips
    assert (
        s1.start_sec == pytest.approx(4.45)
        and s1.anchor_clip_id == "v_02"
        and s1.anchor_offset_sec == pytest.approx(0.45)
    )
    assert s2.start_sec == 11.0
    assert any("sfx_02" in w for w in res.warnings)
    assert calls
    res2 = ops(spec, {"type": "snap_to_anchors", "clip_id": "sfx_01"}, anchor_provider=provider)
    assert res2.spec.sfx_clips[0].start_sec == pytest.approx(4.1)  # own onset excluded
    with pytest.raises(ValueError, match="锚点"):
        ops(spec, {"type": "snap_to_anchors", "clip_id": "sfx_01"})


# ---------------------------------------------------------------------------
# apply_timeline_ops — global ops
# ---------------------------------------------------------------------------


def test_op_bgm_lifecycle():
    res = ops(make(), {"type": "set_bgm", "target": "@B", "volume_db": -16})
    b = res.spec.bgm
    assert b.node_id == "nod_bgm" and b.volume_db == -16 and b.source_version == 3 and b.source_duration_sec == 20.0
    res = ops(res.spec, {"type": "set_bgm", "ducking": False})
    assert res.spec.bgm.ducking is False and res.spec.bgm.volume_db == -16
    res = ops(res.spec, {"type": "set_bgm", "sfx_id": "drone_scifi_01"})
    assert res.spec.bgm.source_type == "builtin_sfx" and res.spec.bgm.volume_db == -16
    res = ops(res.spec, {"type": "clear_bgm"})
    assert res.spec.bgm is None
    with pytest.raises(ValueError, match="没有配乐"):
        ops(make(), {"type": "set_bgm", "volume_db": -10})
    loud = ops(make(), {"type": "set_bgm", "node_id": "nod_bgm", "volume_db": -4})
    assert any("偏高" in w for w in loud.warnings)


def test_op_set_subtitle_text_and_cues():
    srt = "1\n00:00:00,500 --> 00:00:02,000\n第一句\n\n2\n00:00:05,000 --> 00:00:06,000\n第二句\n"
    res = ops(make(), {"type": "set_subtitle", "srt": srt, "style_preset": "bold_short", "source_node_id": "nod_txt"})
    sub = res.spec.subtitle
    assert sub.style_preset == "bold_short" and sub.source_node_id == "nod_txt"
    assert [c.anchor_clip_id for c in sub.cues] == ["v_01", "v_02"]
    assert sub.cues[1].anchor_offset_sec == pytest.approx(1.0)
    res2 = ops(res.spec, {"type": "trim_video", "clip_id": "v_01", "out_sec": 3.0})
    assert res2.spec.subtitle.cues[1].start_sec == pytest.approx(4.0)
    res3 = ops(
        make(),
        {
            "type": "set_subtitle",
            "cues": [
                {"start_sec": 1, "end_sec": 2, "text": "a"},
                {
                    "id": "x",
                    "start_sec": 0,
                    "end_sec": 1,
                    "text": "b",
                    "anchor_clip_id": "v_02",
                    "anchor_offset_sec": 0.5,
                },
            ],
        },
    )
    cues = res3.spec.subtitle.cues
    assert [c.text for c in cues] == ["a", "b"]
    assert cues[1].start_sec == pytest.approx(4.5)
    with pytest.raises(ValueError, match="字幕样式"):
        ops(make(), {"type": "set_subtitle", "style_preset": "neon"})
    cleared = ops(res.spec, {"type": "set_subtitle", "clear": True})
    assert cleared.spec.subtitle.cues == []


def test_op_set_canvas_format():
    res = ops(
        make(),
        {"type": "set_canvas_format", "ratio": "9:16", "resolution": "1080p", "fps": 30, "loudness_normalize": True},
    )
    s = res.spec
    assert (s.canvas_ratio, s.resolution, s.fps, s.loudness_normalize) == ("9:16", "1080p", 30, True)
    with pytest.raises(ValueError, match="画幅"):
        ops(make(), {"type": "set_canvas_format", "ratio": "2:1"})
    with pytest.raises(ValueError, match="fps"):
        ops(make(), {"type": "set_canvas_format", "fps": 60})


def test_generated_ids_avoid_collisions():
    spec = make(voice_clips=[{"clip_id": "vo_05", "node_id": "nod_a1", "out_sec": 1}])
    res = ops(spec, {"type": "add_voice", "node_id": "nod_a2"}, {"type": "add_voice", "node_id": "nod_a2"})
    assert [v.clip_id for v in res.spec.voice_clips] == ["vo_05", "vo_06", "vo_07"]
    with pytest.raises(ValueError, match="已存在"):
        ops(spec, {"type": "add_voice", "node_id": "nod_a2", "new_clip_id": "vo_05"})


def test_ops_hard_limit_propagates():
    spec = make(video_clips=[V(f"v_{i:02d}", "nod_v4", 6.0) for i in range(MAX_VIDEO_CLIPS)])
    with pytest.raises(ValueError, match="上限"):
        ops(spec, {"type": "add_video", "node_id": "nod_v1"})


# ---------------------------------------------------------------------------
# Media integrity / refs
# ---------------------------------------------------------------------------


def _media_spec() -> TimelineSpec:
    return make(
        voice_clips=[{"clip_id": "vo_01", "node_id": "nod_a1", "out_sec": 6.0, "source_version": 1}],
        sfx_clips=[
            {"clip_id": "sfx_01", "sfx_id": "boom_low_01", "out_sec": 1.5},
            {"clip_id": "sfx_02", "source_type": "canvas_node", "node_id": "nod_a1", "out_sec": 1.0},
        ],
        bgm={"node_id": "nod_bgm", "source_version": 1},
    )


def test_validate_media_refs_classifies_without_mutation():
    spec = _media_spec()
    before = spec.model_dump()
    refs = {
        "nod_v1": MediaRefInfo("nod_v1", "video", 1, 4.0, True),
        "nod_v2": MediaRefInfo("nod_v2", "video", 3, 4.0, True),  # updated & shorter
        "nod_v3": MediaRefInfo("nod_v3", "video", 1, 3.0, False),  # no media
        "nod_a1": MediaRefInfo("nod_a1", "audio", 1, 6.0, True),
        "nod_bgm": MediaRefInfo("nod_bgm", "audio", 3, 20.0, True),
    }
    rep = validate_media_refs(spec, refs)
    assert rep.offline == ["v_03"]
    assert rep.updated == ["v_02", "bgm"]
    assert rep.clamped == ["v_02"]
    assert spec.model_dump() == before
    rep2 = validate_media_refs(spec, {**refs, "nod_v1": MediaRefInfo("nod_v1", "audio", 1, 4.0, True)})
    assert "v_01" in rep2.offline
    rep3 = validate_media_refs(spec, {k: v for k, v in refs.items() if k != "nod_a1"})
    assert {"vo_01", "sfx_02"} <= set(rep3.offline)
    rep4 = validate_media_refs(
        spec, {**refs, "sfx://boom_low_01": MediaRefInfo("sfx://boom_low_01", "sfx", None, 1.5, False)}
    )
    assert "sfx_01" in rep4.offline


def test_clamp_to_media_and_refresh_snapshot():
    spec = _media_spec()
    refs = {"nod_v2": MediaRefInfo("nod_v2", "video", 3, 3.5, True)}
    out, warns = clamp_to_media(spec, refs)
    assert out.video_clips[1].out_sec == 3.5 and out.video_clips[1].source_version == 2
    assert warns and spec.video_clips[1].out_sec == 5.0
    out2, _ = clamp_to_media(spec, refs, refresh_snapshot=True)
    assert out2.video_clips[1].source_version == 3 and out2.video_clips[1].source_duration_sec == 3.5


def test_collect_media_refs_dedup_and_keys():
    refs = collect_timeline_media_refs(_media_spec())
    keys = [r.key for r in refs]
    assert keys == ["nod_v1", "nod_v2", "nod_v3", "nod_a1", "sfx://boom_low_01", "nod_bgm"]
    sfx_ref = next(r for r in refs if r.key.startswith("sfx://"))
    assert sfx_ref.sfx_id == "sfx://boom_low_01" and sfx_ref.node_id is None and sfx_ref.role == "sfx"


def test_remap_node_ids_and_garbage_tolerance():
    raw = spec_to_storage_dict(_media_spec())
    raw["subtitle"] = {"source_node_id": "nod_txt", "cues": []}
    out = remap_timeline_node_ids(
        raw, {"nod_v1": "new_v1", "nod_a1": "new_a1", "nod_bgm": "new_bgm", "nod_txt": "new_txt"}
    )
    assert out["video_clips"][0]["node_id"] == "new_v1"
    assert out["voice_clips"][0]["node_id"] == "new_a1"
    assert out["sfx_clips"][1]["node_id"] == "new_a1"
    assert out["bgm"]["node_id"] == "new_bgm" and out["subtitle"]["source_node_id"] == "new_txt"
    assert raw["video_clips"][0]["node_id"] == "nod_v1"  # input untouched
    assert remap_timeline_node_ids(None, {"a": "b"}) is None  # type: ignore[arg-type]
    assert remap_timeline_node_ids([1, 2], {"a": "b"}) == [1, 2]  # type: ignore[arg-type]
    junk = {
        "video_clips": [None, 3, "x", {"node_id": 5}, {"node_id": "a"}],
        "bgm": "oops",
        "subtitle": [1],
        "voice_clips": "bad",
    }
    out = remap_timeline_node_ids(junk, {"a": "b"})
    assert out["video_clips"][4]["node_id"] == "b" and out["bgm"] == "oops"
    assert remap_timeline_node_ids({"video_clips": []}, None) == {"video_clips": []}  # type: ignore[arg-type]


def test_strip_timeline_snapshots():
    output = {
        "url": "u",
        "versions": [
            {"version": 1, "url": "a", "timeline_spec": {"revision": 1}},
            {"version": 2, "url": "b"},
            "garbage",
        ],
    }
    original = copy.deepcopy(output)
    out = strip_timeline_snapshots(output)
    assert out["versions"][0] == {"version": 1, "url": "a", "has_timeline_spec": True, "rendered_revision": 1}
    assert out["versions"][1] == {"version": 2, "url": "b"}
    assert out["versions"][2] == "garbage"
    assert output == original
    assert strip_timeline_snapshots(None) is None  # type: ignore[arg-type]
    assert strip_timeline_snapshots({"versions": "x"}) == {"versions": "x"}


def test_storage_dict_roundtrip():
    spec = _media_spec()
    d = spec_to_storage_dict(spec)
    json.dumps(d)
    again, warns = normalize_timeline_spec(d)
    assert again == spec and warns == []


# ---------------------------------------------------------------------------
# Builders (legacy parity)
# ---------------------------------------------------------------------------


def _infos(*durs: float | None) -> list[MediaRefInfo]:
    return [MediaRefInfo(f"nod_c{i}", "video", 1, d, True, f"C{i}") for i, d in enumerate(durs, start=1)]


def test_build_initial_per_clip_voice_freeze_pad():
    vids = _infos(4.0, 5.0, None)
    voices = [
        MediaRefInfo("nod_vo1", "audio", 1, 6.0, True, "VO1"),
        MediaRefInfo("nod_vo2", "audio", 1, 3.0, True, "VO2"),
        None,
    ]
    spec = build_initial_timeline_spec(video=vids, per_clip_voice=voices, global_voice=None, bgm=None)
    c1, c2, c3 = spec.video_clips
    assert c1.hold_sec == pytest.approx(2.0) and c2.hold_sec == 0.0
    assert c3.out_sec == 4.0  # unknown duration -> legacy 4.0s fallback
    vo1, vo2 = spec.voice_clips
    assert (vo1.anchor_clip_id, vo1.anchor_offset_sec, vo1.out_sec) == ("v_01", 0.0, 6.0)
    assert vo2.anchor_clip_id == "v_02" and vo2.start_sec == pytest.approx(6.0)
    # legacy planned total = sum(max(clip, vo)) = 6 + 5 + 4
    assert compute_timeline_layout(spec).total_duration_sec == pytest.approx(15.0)


def test_build_initial_global_voice_extends_last_clip():
    spec = build_initial_timeline_spec(
        video=_infos(4.0, 5.0),
        per_clip_voice=[],
        global_voice=MediaRefInfo("nod_g", "audio", 2, 12.5, True, "旁白"),
        bgm=MediaRefInfo("nod_b", "audio", 1, 30.0, True, "BGM"),
        bgm_volume_db=-40,
        transition="fade",
        ratio="9:16",
        resolution="1080p",
        clip_audio_mode="keep",
    )
    assert spec.video_clips[-1].hold_sec == pytest.approx(3.5)
    assert compute_timeline_layout(spec).total_duration_sec == pytest.approx(12.5)
    g = spec.voice_clips[0]
    assert g.anchor_clip_id == "v_01" and g.out_sec == 12.5 and g.source_version == 2
    assert spec.video_clips[0].transition_in.type == "none"
    assert spec.video_clips[1].transition_in.type == "fade_black"
    assert spec.bgm.volume_db == -36.0 and spec.bgm.node_id == "nod_b"
    assert (spec.canvas_ratio, spec.resolution, spec.clip_audio_mode) == ("9:16", "1080p", "keep")


def test_build_initial_subtitles_and_cut():
    spec = build_initial_timeline_spec(
        video=_infos(4.0, 4.0),
        per_clip_voice=[],
        global_voice=None,
        bgm=None,
        subtitle_text="第一句台词\n第二句台词",
        subtitle_node_id="nod_txt",
        transition="cut",
    )
    assert spec.video_clips[1].transition_in.type == "none"
    sub = spec.subtitle
    assert sub.source_node_id == "nod_txt" and len(sub.cues) == 2
    assert all(c.anchor_clip_id for c in sub.cues)
    with pytest.raises(ValueError):
        build_initial_timeline_spec(video=[], per_clip_voice=[], global_voice=None, bgm=None)


def test_legacy_request_wrapper():
    from app.services.rough_cut import RoughCutAudioSpec, RoughCutExportRequest

    req = RoughCutExportRequest(
        video_node_ids=["nod_c1", "nod_c2"],
        audio_node_id="nod_g",
        bgm_node_id="nod_b",
        bgm_clip=RoughCutAudioSpec(node_id="nod_b", volume_db=-20.0),
        transition="fade",
        ratio="16:9",
    )
    spec = build_timeline_spec_from_legacy_request(
        req,
        video_infos=_infos(4.0, 5.0),
        audio_info=MediaRefInfo("nod_g", "audio", 1, 10.0, True),
        bgm_info=MediaRefInfo("nod_b", "audio", 1, 30.0, True),
    )
    assert spec.bgm.volume_db == -20.0 and spec.bgm.fade_in_sec == 0.0
    assert spec.video_clips[1].transition_in.type == "fade_black"
    assert spec.video_clips[1].hold_sec == pytest.approx(1.0)
    assert compute_timeline_layout(spec).total_duration_sec == pytest.approx(10.0)
    req2 = RoughCutExportRequest(
        video_node_ids=["nod_c1"], bgm_volume_db=-8.0, bgm_clip=RoughCutAudioSpec(volume_db=-20.0)
    )
    spec2 = build_timeline_spec_from_legacy_request(
        req2, video_infos=_infos(4.0), bgm_info=MediaRefInfo("nod_b", "audio", 1, 9.0, True)
    )
    assert spec2.bgm.volume_db == -8.0
    assert spec2.voice_clips == []


# ---------------------------------------------------------------------------
# Source anchors -> timeline
# ---------------------------------------------------------------------------


def test_map_anchors_w2_shape():
    spec = make(
        video_clips=[
            V("v_01", "nod_v1", 4.0),
            V("v_02", "nod_v2", 3.0, in_sec=1.0, speed=2.0, hold_sec=1.0),
        ],
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "in_sec": 0.5,
                "out_sec": 3.0,
                "start_sec": 1.0,
                "anchor_clip_id": None,
            }
        ],
        bgm={"node_id": "nod_bgm", "in_sec": 1.0, "loop": True},
    )
    # layout: v_01 0-4, v_02 4-6 (play 1s + hold 1s); total 6
    video_anchor = {
        "kind": "video",
        "version": 1,
        "analyzed_sec": 5.0,
        "duration_sec": 5.0,
        "has_audio": True,
        "scene_cuts_sec": [0.5, 2.0, 4.5],
        "motion_peaks_sec": [{"t": 2.5, "strength": 0.8}],
        "onset_peaks_sec": [{"t": 3.0, "strength": 0.5}],
        "beat_peaks_sec": [],
        "silence_ranges": [[0.2, 1.4]],
    }
    audio_anchor = {
        "kind": "audio",
        "version": 1,
        "duration_sec": 6.0,
        "onset_peaks_sec": [{"t": 0.2, "strength": 1.0}, {"t": 1.5, "strength": 0.9}, 2.0],
        "beat_peaks_sec": [{"t": 0.25, "strength": 0.4}],
        "silence_ranges": [],
    }
    bgm_anchor = {
        "kind": "audio",
        "duration_sec": 2.0,
        "beat_peaks_sec": [{"t": 0.5, "strength": 1.0}, {"t": 1.5, "strength": 1.0}],
        "onset_peaks_sec": [],
    }
    out = map_source_anchors_to_timeline(
        spec, {"nod_v1": video_anchor, "nod_v2": video_anchor, "nod_a1": audio_anchor, "nod_bgm": bgm_anchor}
    )
    assert out == sorted(out, key=lambda a: (a["t"], a["role"], a["kind"]))
    v2 = [a for a in out if a["clip_id"] == "v_02"]
    # v_02 keeps source [1, 3]: scene cut 2.0 -> 4 + 0.5 ; motion 2.5 -> 4.75 ; onset 3.0 -> 5.0 ;
    # silence_end 1.4 -> 4.2
    got = {(a["kind"], a["t"]) for a in v2}
    assert {("scene_cut", 4.5), ("motion", 4.75), ("onset", 5.0), ("silence_end", 4.2)} <= got
    assert all(a["role"] == "video" for a in v2)
    assert not any(a["kind"] == "scene_cut" and a["t"] == 4.25 for a in v2)  # 0.5 filtered (before in)
    vo = [a for a in out if a["role"] == "voice"]
    assert {(a["kind"], a["t"]) for a in vo} == {("onset", 2.0), ("onset", 2.5)}
    assert next(a for a in vo if a["t"] == 2.0)["strength"] == 0.9
    bgm = [a["t"] for a in out if a["role"] == "bgm"]
    # first pass: 1.5 -> 0.5 ; loops from t=1.0 every 2s: 1.5, 2.5, 3.5, 4.5, 5.5
    assert bgm == [0.5, 1.5, 2.5, 3.5, 4.5, 5.5]
    assert all(a["clip_id"] is None for a in out if a["role"] == "bgm")
    assert all(0 <= a["t"] <= 6.0 for a in out)


def test_map_anchors_tolerates_garbage():
    spec = make()
    out = map_source_anchors_to_timeline(
        spec,
        {
            "nod_v1": {"scene_cuts_sec": "x", "motion_peaks_sec": [None, {"t": "a"}, {"t": -1}, [1.0, 0.3]]},
            "nod_v2": None,
        },
    )
    assert out == [{"t": 1.0, "kind": "motion", "clip_id": "v_01", "role": "video", "strength": 0.3}]


# ---------------------------------------------------------------------------
# SRT
# ---------------------------------------------------------------------------


def test_srt_roundtrip():
    cues = [
        TimelineSubtitleCue(id="b", start_sec=3.25, end_sec=4.5, text="第二句"),
        TimelineSubtitleCue(id="a", start_sec=0.5, end_sec=2.0, text="第一句\n换行"),
        TimelineSubtitleCue(id="c", start_sec=5.0, end_sec=6.0, text=" "),
    ]
    srt = serialize_cues_to_srt(cues)
    assert srt.startswith("1\n00:00:00,500 --> 00:00:02,000\n第一句\n换行")
    parsed = parse_srt_to_cues(srt, 10.0)
    assert [(c.start_sec, c.end_sec, c.text) for c in parsed] == [(0.5, 2.0, "第一句\n换行"), (3.25, 4.5, "第二句")]
    assert [c.id for c in parsed] == ["sub_01", "sub_02"]
    assert serialize_cues_to_srt([]) == ""
    assert serialize_cues_to_srt([{"id": "x", "start_sec": 1, "end_sec": 2, "text": "dict"}]).count("dict") == 1


def test_parse_srt_plain_text_and_clamp():
    cues = parse_srt_to_cues("台词一\n台词二\n台词三", 6.0)
    assert len(cues) == 3 and cues[0].start_sec == 0.0 and cues[-1].end_sec == pytest.approx(6.0)
    beyond = parse_srt_to_cues("1\n00:00:01,000 --> 00:00:09,000\n长\n\n2\n00:00:20,000 --> 00:00:21,000\n外", 5.0)
    assert len(beyond) == 1 and beyond[0].end_sec == 5.0
    assert parse_srt_to_cues("", 5.0) == []


# ---------------------------------------------------------------------------
# FCPXML
# ---------------------------------------------------------------------------

_RT_RE = re.compile(r"^(0s|\d+/24s)$")


def test_fcpxml_structure_and_rational_times():
    spec = make(
        video_clips=[
            V("v_01", "nod_v1", 4.0),
            V("v_02", "nod_v2", 5.0, in_sec=1.0, transition_in={"type": "dissolve", "duration_sec": 1.0}),
            V("v_03", "nod_v3", 3.0, speed=1.5, hold_sec=0.5, muted=True),
        ],
        voice_clips=[
            {
                "clip_id": "vo_01",
                "node_id": "nod_a1",
                "out_sec": 3.0,
                "anchor_clip_id": "v_02",
                "anchor_offset_sec": 0.5,
                "volume_db": -2,
            }
        ],
        sfx_clips=[{"clip_id": "sfx_01", "sfx_id": "whoosh_fast_01", "out_sec": 0.75, "lane": 1, "start_sec": 3.4}],
        bgm={"node_id": "nod_bgm", "volume_db": -15},
    )
    media = {
        "nod_v1": {"rel_path": "media/v1.mp4", "duration_sec": 4.0, "width": 1920, "height": 1080, "has_audio": True},
        "nod_v2": {"rel_path": "media/v2.mp4", "duration_sec": 5.0, "width": 1920, "height": 1080, "has_audio": False},
        "nod_v3": {
            "rel_path": "media/v3 & x.mp4",
            "duration_sec": 3.0,
            "width": 1920,
            "height": 1080,
            "has_audio": True,
        },
        "nod_a1": {"rel_path": "media/a1.wav", "duration_sec": 6.0},
        "sfx://whoosh_fast_01": {"rel_path": "media/whoosh.mp3", "duration_sec": 0.75},
        "nod_bgm": {"rel_path": "media/bgm.mp3", "duration_sec": 4.0},
    }
    xml = export_timeline_to_fcpxml(spec, media)
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>')
    root = ET.fromstring(xml.encode("utf-8"))
    assert root.tag == "fcpxml" and root.get("version") == "1.10"
    fmt = root.find("./resources/format")
    assert fmt is not None and fmt.get("frameDuration") == "1/24s" and fmt.get("width") == "1280"
    assets = root.findall("./resources/asset")
    assert len(assets) == 6
    assert root.find("./resources/asset/media-rep").get("src") == "media/v1.mp4"
    assert any(a.find("media-rep").get("src") == "media/v3 & x.mp4" for a in assets)
    seq = root.find("./library/event/project/sequence")
    assert seq is not None and seq.get("format") == "r1"
    spine = seq.find("spine")
    clips = spine.findall("asset-clip")
    assert len(clips) == 3
    assert len(spine.findall("transition")) == 1
    assert clips[2].find("timeMap") is not None
    assert clips[2].find("adjust-volume").get("amount") == "-96dB"
    connected = [c for c in spine.iter("asset-clip") if c.get("lane")]
    lanes = sorted(int(c.get("lane")) for c in connected)
    assert lanes[0] == -6 and -1 in lanes and -3 in lanes and all(lane < 0 for lane in lanes)
    assert sum(1 for c in connected if c.get("audioRole") == "music") >= 2  # 4s bgm looped over ~11s
    for el in root.iter():
        for attr in ("offset", "duration", "start"):
            v = el.get(attr)
            if v is not None:
                assert _RT_RE.match(v), (el.tag, attr, v)
    # spine is contiguous and covers the sequence
    total_frames = sum(int(c.get("duration").split("/")[0]) for c in clips)
    assert f"{total_frames}/24s" == seq.get("duration")


def test_fcpxml_missing_media_becomes_gap_and_fps25():
    spec = make(fps=25, canvas_ratio="1:1", voice_clips=[{"clip_id": "vo_01", "node_id": "nod_a1", "out_sec": 2.0}])
    xml = export_timeline_to_fcpxml(spec, {"nod_v1": {"rel_path": "media/v1.mp4", "duration_sec": 4.0}})
    root = ET.fromstring(xml)
    spine = root.find("./library/event/project/sequence/spine")
    assert [el.tag for el in spine] == ["asset-clip", "gap", "gap"]
    assert root.find("./resources/format").get("frameDuration") == "1/25s"
    assert root.find("./resources/format").get("width") == "720"
    assert not [c for c in spine.iter("asset-clip") if c.get("lane")]


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------


def test_summary_contains_key_facts_and_respects_cap():
    spec = _media_spec()
    rep = MediaRefReport(offline=["v_03"], updated=["v_02"])
    text = summarize_timeline_for_agent(spec, report=rep)
    assert len(text) <= 2500
    for token in ("v_01", "v_02", "v_03", "vo_01", "sfx_01", "[离线]", "[已更新]", "配乐", "r0"):
        assert token in text
    big = make(
        video_clips=[V(f"v_{i:02d}", "nod_v4", 6.0, title="很长的镜头标题" * 5) for i in range(24)],
        subtitle={"cues": [{"id": f"s{i}", "start_sec": i, "end_sec": i + 1, "text": "台词" * 30} for i in range(100)]},
    )
    for cap in (2500, 600, 120, 10):
        out = summarize_timeline_for_agent(big, max_chars=cap)
        assert len(out) <= cap
    assert "截断" in summarize_timeline_for_agent(big, max_chars=600)
    assert summarize_timeline_for_agent(spec_to_storage_dict(spec)).startswith("成片工程 r0")


def test_brief_marker():
    spec = make(revision=7, sfx_clips=[{"clip_id": "sfx_01", "sfx_id": "boom_low_01", "out_sec": 1}])
    assert timeline_brief_marker(spec) == "成片工程 r7 · 3 镜 · 12.0s · SFX 1"
    rep = MediaRefReport(offline=["v_01"], updated=["v_02", "bgm"])
    assert timeline_brief_marker(spec, rep) == "成片工程 r7 · 3 镜 · 12.0s · SFX 1 · 2 处素材已更新 · 1 处素材离线"
    assert timeline_brief_marker(spec_to_storage_dict(make())) == "成片工程 r0 · 3 镜 · 12.0s"
    assert "异常" in timeline_brief_marker({"video_clips": "junk"})


def test_layout_values_are_finite():
    spec = make(video_clips=[V("v_01", "nod_v1", 4.0, speed=0.5), V("v_02", "nod_v2", 5.0, transition_in="circleopen")])
    layout = compute_timeline_layout(spec)
    assert all(math.isfinite(c.start_sec) and math.isfinite(c.end_sec) for c in layout.clips)


# ---------------------------------------------------------------------------
# Review regression tests (P2-3, P2-4, P2-7, P3-1, P3-2)
# ---------------------------------------------------------------------------


def test_p2_3_srt_blank_line_and_cr_collapse_and_cue_time_clamp():
    cue = TimelineSubtitleCue(
        id="sub\n_01\r",
        start_sec=1.0,
        end_sec=3.0,
        text="第一行\r\n\r\n第二行\r   \n\n\t\n第三行\x00",
    )
    assert cue.id == "sub_01"
    assert cue.text == "第一行\n第二行\n第三行"

    # Even if cue.text is mutated post-validation, serialize_cues_to_srt collapses blank lines
    mutated = cue.model_copy()
    mutated.text = "甲\r\n\n乙\r\r丙"
    srt = serialize_cues_to_srt([mutated])
    assert srt == "1\n00:00:01,000 --> 00:00:03,000\n甲\n乙\n丙\n"

    # Clamp extreme cue timestamps in normalize_timeline_spec while preserving end_sec > start_sec
    spec, warns = normalize_timeline_spec(
        base_dict(
            subtitle={
                "cues": [
                    {"id": "c1", "start_sec": 950.0, "end_sec": 1200.0, "text": "超界1"},
                    {"id": "c2", "start_sec": 700.0, "end_sec": 500.0, "text": "超界倒置"},
                ]
            }
        )
    )
    by_id = {c.id: c for c in spec.subtitle.cues}
    c1, c2 = by_id["c1"], by_id["c2"]
    assert c1.start_sec == pytest.approx(600.0)
    assert c1.end_sec == pytest.approx(660.0)
    assert c2.start_sec == pytest.approx(600.0)
    assert c2.end_sec == pytest.approx(600.5)
    assert any("开始时间超过上限" in w for w in warns)
    assert any("结束时间超过上限" in w for w in warns)


def test_p2_7_and_p3_2_control_chars_stripped_in_ids_titles_and_fcpxml():
    spec, _ = normalize_timeline_spec(
        {
            "video_clips": [
                V(
                    "v_01\n\r\x07",
                    "nod_v1\t\x00",
                    4.0,
                    title="镜头\x00一\x08\x0b\x0c\x1f\x7f",
                )
            ],
            "voice_clips": [
                {
                    "clip_id": "vo\r_01\n",
                    "node_id": "nod_a1\x1b",
                    "out_sec": 2.0,
                    "anchor_clip_id": "v_01\n",
                }
            ],
        }
    )
    assert spec.video_clips[0].clip_id == "v_01"
    assert spec.video_clips[0].node_id == "nod_v1"
    assert spec.video_clips[0].title == "镜头一"
    assert spec.voice_clips[0].clip_id == "vo_01"
    assert spec.voice_clips[0].node_id == "nod_a1"
    assert spec.voice_clips[0].anchor_clip_id == "v_01"

    xml = export_timeline_to_fcpxml(
        spec,
        {"nod_v1": {"rel_path": "./media/v1.mp4", "duration_sec": 4.0, "name": "脏\x01名\x0b称.mp4"}},
        project_name="工程\x00\x07标题\x1f",
    )
    root = ET.fromstring(xml.encode("utf-8"))
    proj = root.find("./library/event/project")
    assert proj is not None and proj.get("name") == "工程标题"
    asset = root.find("./resources/asset")
    assert asset is not None and asset.get("name") == "脏名称.mp4"


def test_p3_1_split_video_clip_with_xfade_clamp_reanchors_by_local_offset():
    # v_01: 0..4s; v_02: 4s duration with 1.0s dissolve -> starts at 3.0s..7.0s.
    # Anchor items on v_02 at local offset 0.5s (t=3.5s, left half) and 1.2s (t=4.2s, right half).
    # Splitting v_02 at t=4.0s (local=1.0s) shortens left half to 1.0s, clamping dissolve from 1.0s to 0.35s
    # so left half shifts to 3.65..4.65s and right half (v_03) starts at 4.65s!
    spec = make(
        video_clips=[
            V("v_01", "nod_v1", 4.0),
            V("v_02", "nod_v2", 4.0, transition_in={"type": "dissolve", "duration_sec": 1.0}),
        ],
        voice_clips=[
            {
                "clip_id": "vo_left",
                "node_id": "nod_a1",
                "out_sec": 0.5,
                "anchor_clip_id": "v_02",
                "anchor_offset_sec": 0.5,
            },
            {
                "clip_id": "vo_right",
                "node_id": "nod_a2",
                "out_sec": 1.0,
                "anchor_clip_id": "v_02",
                "anchor_offset_sec": 1.2,
            },
        ],
        subtitle={
            "cues": [
                {
                    "id": "sub_right",
                    "start_sec": 4.0,
                    "end_sec": 5.0,
                    "text": "右半段起点字幕",
                    "anchor_clip_id": "v_02",
                    "anchor_offset_sec": 1.0,
                }
            ]
        },
    )
    out, _ = split_video_clip(spec, "v_02", 4.0)
    layout = compute_timeline_layout(out)
    assert layout.by_id["v_02"].start_sec == pytest.approx(3.65)
    assert layout.by_id["v_03"].start_sec == pytest.approx(4.65)

    vo_left, vo_right = out.voice_clips
    assert vo_left.anchor_clip_id == "v_02"
    assert vo_left.anchor_offset_sec == pytest.approx(0.5)
    assert vo_left.start_sec == pytest.approx(4.15)

    assert vo_right.anchor_clip_id == "v_03"
    assert vo_right.anchor_offset_sec == pytest.approx(0.2)
    assert vo_right.start_sec == pytest.approx(4.85)

    cue_right = out.subtitle.cues[0]
    assert cue_right.anchor_clip_id == "v_03"
    assert cue_right.anchor_offset_sec == pytest.approx(0.0)
    assert cue_right.start_sec == pytest.approx(4.65)


def test_p2_4_strip_timeline_snapshots_cleans_orphan_has_timeline_spec():
    raw = {
        "versions": [
            {"version": 1, "url": "u1", "has_timeline_spec": True, "rendered_revision": 7},
            {"version": 2, "url": "u2", "timeline_spec": None, "has_timeline_spec": True},
            {"version": 3, "url": "u3", "timeline_spec": "invalid", "has_timeline_spec": True},
            {"version": 4, "url": "u4", "timeline_spec": {"revision": 2}},
        ]
    }
    cleaned = strip_timeline_snapshots(raw)
    assert "rendered_revision" not in cleaned["versions"][0]
    assert "has_timeline_spec" not in cleaned["versions"][0]
    assert "has_timeline_spec" not in cleaned["versions"][1]
    assert "timeline_spec" not in cleaned["versions"][1]
    assert "has_timeline_spec" not in cleaned["versions"][2]
    assert "timeline_spec" not in cleaned["versions"][2]
    assert cleaned["versions"][3] == {"version": 4, "url": "u4", "has_timeline_spec": True, "rendered_revision": 2}
