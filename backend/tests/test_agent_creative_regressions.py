"""Offline counterexamples from the 2E creative workflows. No provider or credentials needed."""

from types import SimpleNamespace

import pytest

from app.agents.execution_scope import instruction_scope, verify_text_edit
from app.agents.ops.timeline_scope import verify_timeline_scope
from app.agents.rework import stop_after_local_failure
from app.services.timeline_spec import TimelineSpec, apply_timeline_ops, summarize_timeline_for_agent


@pytest.mark.parametrize(
    ("source", "body", "goal"),
    [
        (
            "收尾文案\n\n① 平静 — 回家吧。\n② 轻暖 — 饭热好了，早点回家。\n③ 雀跃 — 回家啦！真好！\n\n字数：5 / 8 / 5",
            "饭热好了，早点回家。",
            "只改第二句，更口语。",
        ),
        (
            "回家\n\n1｜平静\n夜深了，慢慢回家。\n\n2｜回暖\n路灯亮了，回家正好。\n\n3｜雀跃\n回家啦！饭好了！\n\n——每句含回家",
            "路灯亮了，回家正好。",
            "只改第二句，其他保留",
        ),
        (
            "【独白】\n\n一\n「灯亮了。」\n\n二\n「雾来了。」\n\n三\n「三十七年，灯没灭过。」\n\n"
            "——\n台词量：3 句\n音色基准：低沉",
            "三十七年，灯没灭过。",
            "只重写最后一句，更克制。",
        ),
        ("第一句。“第二句！”第三句。", "第二句！", "只修改第二句"),
    ],
)
def test_limited_copy_edit_keeps_headings_labels_and_notes(source, body, goal):
    doc = SimpleNamespace(node_type="text", output={"text": source})
    scope = instruction_scope(goal)
    edited = source.replace(body, "灯还亮着。")
    verify_text_edit(scope, doc, {"text": edited})
    for invalid in [
        "改" + edited,
        edited + "改",
        edited.replace("灯还亮着。", ""),
        edited.replace("灯还亮着。", "甲。\n乙。"),
        edited.replace("灯还亮着。", "甲。乙。"),
    ]:
        with pytest.raises(ValueError):
            verify_text_edit(scope, doc, {"content": invalid})


def test_line_edits_cannot_silently_reformat_other_lines():
    doc = SimpleNamespace(node_type="text", output={"text": "序\r\n正文\r\n附注\r\n"})
    scope = instruction_scope("只改第二行")
    verify_text_edit(scope, doc, {"text": "序\r\n新版\r\n附注\r\n"})
    with pytest.raises(ValueError):
        verify_text_edit(scope, doc, {"text": "序\n新版\n附注"})


def project():
    return TimelineSpec(
        video_clips=[dict(clip_id="v", node_id="shot", out_sec=6)],
        subtitle=dict(
            cues=[
                dict(id="line1", text="末班车", start_sec=0.4, end_sec=1.7),
                dict(id="line2", text="请上车", start_sec=2.5, end_sec=4.5, anchor_clip_id="v", anchor_offset_sec=2.5),
            ]
        ),
        sfx_clips=[
            dict(
                clip_id="fx",
                source_type="canvas_node",
                node_id="sound",
                title="脚步声",
                start_sec=4,
                out_sec=0.3,
                volume_db=-6,
            )
        ],
    )


def edit(spec, *ops):
    return apply_timeline_ops(spec, list(ops), node_resolver=lambda *_: None, sfx_resolver=lambda *_: None).spec


def test_inspect_and_shift_one_caption_without_reconstructing_the_track():
    base = project()
    report = summarize_timeline_for_agent(base)
    assert "line2" in report and "4.500" in report and "shift_subtitle" in report
    after = edit(
        base,
        dict(type="shift_subtitle", cue_id="line2", delta_sec=-0.3),
        dict(type="update_sfx", clip_id="fx", start_sec=3, anchor=False),
    )
    scope = instruction_scope("只改选中的工程，把第二句字幕提前 0.3 秒，脚步声对齐关门动作。先留草稿，别导出。")
    verify_timeline_scope(scope, "p", base, after)
    assert after.subtitle.cues[0] == base.subtitle.cues[0]
    second = after.subtitle.cues[1]
    assert (second.start_sec, second.end_sec, second.anchor_clip_id, second.anchor_offset_sec) == (2.2, 4.2, "v", 2.2)
    assert after.sfx_clips[0].start_sec == 3
    assert base.subtitle.cues[1].start_sec == 2.5


@pytest.mark.parametrize(
    "args",
    [
        dict(cue_id="missing", delta_sec=-0.3),
        dict(cue_id="line1", delta_sec=-1),
        dict(cue_id="line2", delta_sec=2),
        dict(cue_id="line1", delta_sec=True),
        dict(cue_id="line1", delta_sec="nan"),
        dict(cue_id="line1"),
        dict(cue_id="line1", delta_sec=0.5, text="不可改"),
    ],
)
def test_shift_cue_rejects_invalid_or_ambiguous_input(args):
    with pytest.raises(ValueError):
        edit(project(), dict(type="shift_subtitle", **args))


@pytest.mark.parametrize(
    ("goal", "stop"),
    [
        ("在这一版关门前取一帧做封面，不要重新生成。", False),
        ("取帧，不要重试。", True),
        ("取帧，失败即停。", True),
        ("取帧，失败就停下，不要重新生成。", True),
        ("取帧，取不到请明说。", True),
        ("Extract a frame, don't regenerate.", False),
        ("Extract a frame, no retries.", True),
    ],
)
def test_regeneration_prohibition_does_not_prevent_fixing_local_arguments(goal, stop):
    deps = SimpleNamespace(latest_user_text=goal, failed_edit_instruction="")
    stop_after_local_failure(deps, [{"op": "extract_video_frame"}], {"ok": False})
    assert bool(deps.failed_edit_instruction) == stop


def test_timing_and_version_hints_match_the_requested_operation():
    from app.agents.ops.media_clip_plan import frame_position, trim_bounds

    for goal in ("只要草稿，不要播放文件", "先预览播放文件", "怎么导出成片？", "只讨论，不需要播放文件"):
        assert not instruction_scope(goal).playback_file
    for goal in ("把最后一帧精确取出来，别重生成。", "在这一版关门前取一帧做封面，不要重新生成。"):
        scope = instruction_scope(goal)
        assert scope.frame_only and scope.no_generation and 'which="before"' in scope.hint()
    assert frame_position({"which": "before", "timestamp_sec": 2}) == ("before", 2, True, False)
    with pytest.raises(ValueError):
        frame_position({"which": "before", "time_sec": 2})
    assert trim_bounds({"end_sec": 3.5}) == (0.0, 3.5)
    assert trim_bounds({"start_sec": 1}) == (1, None)
    for bad in (
        {},
        {"end": 3.5},
        {"start_sec": 1, "end": 2},
        {"start_sec": 1, "end_sec": 1},
        {"end_sec": True},
        {"end_sec": "nan"},
        {"start_sec": -1},
    ):
        with pytest.raises(ValueError):
            trim_bounds(bad)


def test_confirming_a_choice_is_read_only():
    scope = instruction_scope(
        "我选定方案 B [返航]，仅确认此版为后续参考。只回答已选方向，不要改动画布或启动生成，等待我的具体要求。"
    )
    assert scope.read_only
    assert scope.mutation_error([{"op": "create", "type": "video"}])


def test_usage_corrections_respect_quotes_and_media_only_costs():
    from app.orchestration.generation_outcomes import grounded_usage

    for claim in (
        "没有重新配音，费用 ¥0。",
        "全程花费 ¥0.00。",
        "- 本轮费用 ¥0.00。",
        "也没有产生费用。",
        "本轮没有调用任何模型，因此没有新增费用。",
        "未产生费用。",
        "本次没有产生任何费用。",
        "也没花钱。",
    ):
        assert "用量" in grounded_usage(claim)
        assert "没有调用任何模型" not in grounded_usage(claim)
    for line in (
        "本轮视频生成费用 ¥0.00。",
        "预算 ¥0",
        "费用 ¥0.002",
        "费用 ¥0.10",
        "费用 ¥0？",
        "也没有产生图片费用。",
        "台词「今晚，费用 ¥0。」",
        "「对白\n费用 ¥0。\n」",
        "~~~\n费用 ¥0。\n~~~",
        "> 费用 ¥0。",
        "|本轮费用 ¥0。|",
    ):
        assert grounded_usage(line) == line


def test_only_serve_complete_subtitle_exports_for_explicit_requests():
    from app.agents.ops.timeline_inspection import subtitle_delivery
    from app.services.timeline_spec import serialize_cues_to_srt

    scope = instruction_scope("把工程字幕以 SRT 文件单独给我")
    spec = project()
    assert not subtitle_delivery(instruction_scope("请分析时间轴"), spec)
    assert serialize_cues_to_srt(spec.subtitle.cues) in subtitle_delivery(scope, spec)
    spec.subtitle.cues[1].text = "\x60\x60\x60srt"
    assert "导出 SRT 字幕" in subtitle_delivery(scope, spec)
    spec.subtitle.cues *= 50
    assert "字幕结束" not in subtitle_delivery(scope, spec)


def test_unscored_visual_cut_survives_many_strong_audio_peaks():
    from app.agents.ops.timeline_inspection import format_timeline_anchors

    mapped = [dict(t=3, clip_id="v", kind="scene_cut", role="video", strength=None)]
    mapped.extend(dict(t=i / 10, clip_id="v", kind="onset", role="video", strength=1.0) for i in range(32))
    mapped.append(dict(t=2.1, clip_id="v", kind="motion", role="video", strength=0.1))
    text = format_timeline_anchors(project(), mapped, {}, max_chars=200)
    assert len(text) <= 200
    assert "画面切镜: 3.00s@v" in text and "画面动作峰: 2.10s@v" in text
    assert "重音" not in text.partition("原声锚点")[0] and "重音" in text


def test_guard_preserves_sentence_boundaries_and_allows_decimal_values():
    doc = SimpleNamespace(node_type="text", output={"text": "开场。灯亮。回家。"})
    with pytest.raises(ValueError):
        verify_text_edit(instruction_scope("仅修改第二句"), doc, {"text": "开场。风起回家。"})
    doc.output = {"text": "序言\n1.20 秒的停顿。\n2.50 秒的呼吸。"}
    verify_text_edit(instruction_scope("只改第二句"), doc, {"text": "序言\n换成慢呼吸。\n2.50 秒的呼吸。"})
    for goal in ("只抽最后一帧", "取第一帧，不要生成"):
        assert instruction_scope(goal).frame_only
    assert not instruction_scope("只讨论如何导出成片").playback_file
