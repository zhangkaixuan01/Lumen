"""Counterexamples from the local creation review. No remote calls."""

import pytest

from app.agents.media_selection import select_referenced_media_nodes
from app.models.canvas import CanvasNode


def media(nid, title, x=0):
    return CanvasNode(
        id=nid,
        canvas_id="c",
        node_type="image",
        title=title,
        position_x=x,
        status="done",
        output={"url": "same.png"},
        config={},
    )


@pytest.mark.parametrize("instruction", ["排除样本不要使用。", "请忽略[排除样本]。", "不要参考@排除样本。"])
def test_negative_mention_never_expands_selection(instruction):
    allowed = media("a", "新芽")
    blocked = media("b", "排除样本")
    nodes = select_referenced_media_nodes(
        all_nodes=[allowed, blocked], selected_node_ids=["a"], prompt_text=instruction
    )
    assert nodes == [allowed]
    assert select_referenced_media_nodes(
        all_nodes=[allowed, blocked], selected_node_ids=["a"], prompt_text="参考[排除样本]"
    ) == [allowed, blocked]


def test_exact_frame_requires_position_or_explicit_edge():
    from app.agents.ops.media_clip_plan import frame_position

    assert frame_position({"timestamp_sec": 1.5}) == ("timestamp", 1.5, True, False)
    assert frame_position({"which": "first"}) == ("first", None, False, True)
    assert frame_position({"which": "last", "exact": True}) == ("last", None, True, False)
    for op in (
        {"which": "timestamp"},
        {"which": "end"},
        {"which": "last", "timestamp_sec": 1.5},
        {"timestamp_sec": -1},
        {"timestamp_sec": None, "which": "timestamp"},
        {"timestamp_sec": "bad"},
        {"timestamp_sec": float("nan")},
        {"timestamp_sec": True},
        {"time_sec": 2},
    ):
        with pytest.raises(ValueError):
            frame_position(op)


def test_explicit_time_out_of_bounds_does_not_return_a_tail_frame(tmp_path, monkeypatch):
    from app.services import video_clip

    src = tmp_path / "source.mp4"
    src.touch()
    monkeypatch.setattr(video_clip, "probe_video_stream_sync", lambda *_: (None, 3.25))
    monkeypatch.setattr(video_clip, "run_ffmpeg_killable", lambda *a, **kw: pytest.fail("must reject before ffmpeg"))
    with pytest.raises(ValueError):
        video_clip.extract_video_frame_sync(src, which="timestamp", timestamp_sec=4, exact=True)


def test_scope_distinguishes_references_turns_and_ambiguity():
    from app.agents.execution_scope import bind_scope, instruction_scope
    from app.agents.model_hints import append_user_turn_text

    a, b = media("left", "新芽", 10), media("right", "新芽", 120)
    active = bind_scope("左边那张新芽只参考色彩，右边那张新芽才是要改的。", [b, a], ["right", "left"])
    assert active.references == {"left"} and not active.clarify
    assert bind_scope("只改右图", [b, a], ["right", "left"], [{"source_node_id": "left"}]).clarify
    assert bind_scope("把昨天那套「新芽」全部做出来", [a, b]).clarify
    assert not bind_scope("把昨天那套「新芽」全部做出来", [a, b], ["left"]).clarify
    assert not bind_scope("把昨天那套「新芽」全部做出来", [a]).clarify
    assert instruction_scope("先准备一张场景图，选好后再做成4秒视频").limits == {"image": 1}
    assert instruction_scope("用这两张图做一个约四秒的镜头").limits == {}
    assert instruction_scope("生成一张图，画面文字为“别改动画布”").read_only is False
    assert instruction_scope("仅讨论，不修改画布").read_only
    assert instruction_scope("不要生成视频，只做一张封面").forbidden == {"video"}
    assert instruction_scope(append_user_turn_text("先别生成", "再把颜色压暗些")).no_generation
    assert not instruction_scope(append_user_turn_text("先别生成", "现在生成")).no_generation
    assert instruction_scope(append_user_turn_text("生成两张图", "停，不做视频")).read_only


def test_frame_only_never_writes_mother_or_silently_substitutes():
    from app.agents.execution_scope import instruction_scope

    s = instruction_scope("在短版 v1，在 1.50 秒取一张门开着的封面，只要一张。不要改母本，不要删除任何东西。")
    frame = {"op": "extract_video_frame", "timestamp_sec": 1.50}
    assert not s.mutation_error([frame])
    assert s.mutation_error([frame, frame])
    for op in ("video_clip", "set_active_version", "delete_nodes", "update_node"):
        assert s.mutation_error([{"op": op}])
    assert not instruction_scope("裁掉尾部半秒，另存并导出").mutation_error([{"op": "video_clip"}])


def test_specific_timeline_edit_is_checked_on_resolved_spec():
    from app.agents.execution_scope import instruction_scope
    from app.agents.ops.timeline_scope import verify_timeline_scope
    from app.services.timeline_spec import TimelineSpec

    base = TimelineSpec(
        video_clips=[dict(clip_id="c", node_id="n", out_sec=6)],
        subtitle=dict(
            cues=[
                dict(id="s1", text="末班车", start_sec=0.4, end_sec=1.7),
                dict(id="s2", text="请上车", start_sec=2.5, end_sec=4.5),
            ]
        ),
        sfx_clips=[dict(clip_id="fx", sfx_id="sfx://whoosh_fast_01", title="脚步声", start_sec=2.86, out_sec=0.2)],
    )
    changed = base.model_copy(deep=True)
    changed.subtitle.cues[1].start_sec = 2.2
    changed.subtitle.cues[1].end_sec = 4.2
    changed.sfx_clips[0].start_sec = 3
    scope = instruction_scope("只改选中的工程，把第二句字幕提前 0.3 秒，脚步声对齐关门动作。先留草稿，别导出。")
    scope.focused = {"b"}
    verify_timeline_scope(scope, "b", base, changed)
    with pytest.raises(ValueError, match="工程"):
        verify_timeline_scope(scope, "a", base, changed)
    assert scope.mutation_error([{"op": "edit_timeline", "render": True}])
    changed.subtitle.cues[1].end_sec = 5
    with pytest.raises(ValueError, match="整体移动"):
        verify_timeline_scope(scope, "b", base, changed)
    changed.subtitle.cues[0].end_sec = 2.2
    with pytest.raises(ValueError, match="范围"):
        verify_timeline_scope(scope, "b", base, changed)
    verify_timeline_scope(instruction_scope("重排所有字幕"), "b", base, changed)

    scope = instruction_scope("只改第二句字幕起点，提前0.3秒，保持时长，旁白不动。")
    precise = base.model_copy(deep=True)
    precise.subtitle.cues[1].start_sec = 2.2
    precise.subtitle.cues[1].end_sec = 4.2
    verify_timeline_scope(scope, "b", base, precise)
    precise.fps = 30
    with pytest.raises(ValueError, match="其他轨道"):
        verify_timeline_scope(scope, "b", base, precise)
    precise.fps = base.fps
    precise.subtitle.cues[1].end_sec = 4.5
    with pytest.raises(ValueError, match="保持时长"):
        verify_timeline_scope(scope, "b", base, precise)
    precise.subtitle.cues[1].start_sec = 2.4
    precise.subtitle.cues[1].end_sec = 4.4
    with pytest.raises(ValueError, match="起点移动量"):
        verify_timeline_scope(scope, "b", base, precise)
    only_text = instruction_scope("只改第二句字幕的文字，其他不变。")
    with pytest.raises(ValueError, match="时间"):
        verify_timeline_scope(only_text, "b", base, precise)
    text_edit = base.model_copy(deep=True)
    text_edit.subtitle.cues[1].text = "上车吧"
    verify_timeline_scope(only_text, "b", base, text_edit)


def test_multi_turn_constraints_and_corrections():
    from app.agents.execution_scope import bind_scope, instruction_scope
    from app.agents.model_hints import append_user_turn_text

    scope = instruction_scope("先准备一张场景图，等我选好再用它做短片。")
    assert scope.limits == {"image": 1} and "video" in scope.forbidden
    scope = instruction_scope("只准备生成一条用场景 A 做首帧的 4 秒视频，先等我批准。")
    assert scope.limits == {"video": 1} and scope.approval_required
    assert not instruction_scope("只说“不要修改画布”").read_only
    assert instruction_scope("只读检查两张卡，不要修改。").read_only
    assert instruction_scope("现在只核对原片，不要取帧或改动。").read_only
    assert instruction_scope("先只写参数").no_generation
    assert instruction_scope("只有这张改成竖幅，准备好参数就停").temporary
    assert instruction_scope("同一角色画两张，第一张在旧书店").limits == {"image": 2}
    assert not instruction_scope("只改提示词").local_edit
    assert not instruction_scope("画面里写“不要删掉”，用这两张图做一个4秒镜头").no_delete
    raw = append_user_turn_text("排除样本不要使用。暂时别生成。", "再亮一点", "把光调柔")
    assert bind_scope(raw, [media("b", "排除样本")]).excluded == {"b"}
    assert instruction_scope(raw).no_generation
    assert not bind_scope(append_user_turn_text(raw, "恢复使用排除样本"), [media("b", "排除样本")]).excluded


def test_version_conflict_and_preserve_other_lines():
    from app.agents.execution_scope import bind_scope, verify_text_edit
    from app.core.media_versions import effective_version

    doc = media("n", "三句")
    doc.node_type = "text"
    doc.version = 9
    doc.output = {
        "versions": [{"version": 1, "id": "first"}, {"version": 2, "id": "second"}],
        "active_version_id": "first",
        "text": "起\n承\n合",
    }
    assert effective_version(doc.output, 9) == 1
    scope = bind_scope("只改第二句，其他保持原样", [doc], ["n"])
    verify_text_edit(scope, doc, {"text": "起\n接\n合"})
    with pytest.raises(ValueError):
        verify_text_edit(scope, doc, {"text": "改了\n接\n合"})
    doc.output = {**doc.output, "active_version": 2}
    with pytest.raises(ValueError, match="冲突"):
        scope.verify_current(doc)
    doc.output = {**doc.output, "active_version_id": "second"}
    with pytest.raises(ValueError, match="v1.*v2"):
        scope.verify_current(doc)


def test_one_off_palette_maintains_local_details_and_unrelated_negative_constraints():
    from app.agents.visual_overrides import reconcile_palette_defaults, resolve_visual_overrides

    patch = {"text": "方案二\nprompt: 旧蓝灰雨衣。蓝灰调，低饱和，冷色背景。"}
    updated = resolve_visual_overrides("第二张例外，用暖色，其他仍旧。", patch, visual=False)
    assert updated["text"] == "方案二\nprompt: 旧蓝灰雨衣。暖色，低饱和，冷色背景。"
    assert "蓝灰调" in patch["text"]
    assert resolve_visual_overrides("仅这一次，暖光，仍用冷色背景。", patch, visual=False) == patch
    assert reconcile_palette_defaults("暖调，蓝灰雨衣", "蓝灰调，纸雕", "暖色，文字") == ("纸雕", "文字")
    assert reconcile_palette_defaults("暖光照亮冷色背景", "蓝灰调", "无文字") == ("蓝灰调", "无文字")


def test_price_detail_is_not_rounded_to_zero():
    from app.agents.deps import RunCostTracker

    assert RunCostTracker(llm_cny=0.003054).displayed_spend == "0.003054"
    assert RunCostTracker(generation_cny=5).displayed_spend == "5.00"


def test_numbered_siblings_are_read_only_without_guessing_by_layout():
    from app.agents.execution_scope import bind_scope

    one = media("one", "画面方案 一 · 擦灯芯", 100)
    two = media("two", "画面方案 二 · 雾中听笛", 0)
    raw = "第二张例外，用暖色，其他仍旧。只更新参数。"
    scope = bind_scope(raw, [two, one])
    assert scope.references == {"one"} and scope.edit_base == "two"
    assert bind_scope(raw, [two, one], ["one"]).clarify
    assert not bind_scope("两张都改暖色", [two, one]).references
    assert not bind_scope(raw, [media("a", "植物"), media("b", "车站")]).references
    assert not bind_scope(raw, [one, two, media("dup", two.title)]).edit_base


def test_text_only_does_not_expand_into_recent_uploads():
    from app.agents.execution_scope import instruction_scope

    raw = "这次去掉左图引用，只参考刚写的文字方向，再更新右图参数。不要使用其他图，也不要生成。"
    source = media("a", "右图")
    assert instruction_scope(raw).text_references_only
    assert not select_referenced_media_nodes(all_nodes=[source], selected_node_ids=["a"], prompt_text=raw)
    assert not instruction_scope("只参考文字和图像").text_references_only


def test_additive_steers_keep_limits_exclusions_and_temporary_instructions():
    from app.agents.execution_scope import bind_scope, instruction_scope
    from app.agents.model_hints import append_user_turn_text

    one, two = media("a", "样片"), media("b", "对照图")
    scope = bind_scope("只改右图，排除[样片]。", [one, two])
    assert scope.excluded == {"a"}
    raw = append_user_turn_text("别看样片", "恢复使用样片", "颜色调柔和一点")
    assert not bind_scope(raw, [one, two]).excluded
    scope = instruction_scope(append_user_turn_text("仅这次只参考文字，生成一条 4 秒视频，先等我审批。", "现在生成"))
    assert scope.text_references_only and scope.temporary
    assert scope.limits == {"video": 1} and scope.approval_required
    assert not instruction_scope(append_user_turn_text("只参考文字", "改为参考选中的图片")).text_references_only
    assert instruction_scope(append_user_turn_text("只写参数，不要生成", "只要颜色更亮，不要直接生成")).no_generation
    assert instruction_scope("先给两个创意，暂时不要生成任何媒体").no_generation
    assert not instruction_scope("不要只讨论，直接生成一张图").read_only
    assert not instruction_scope("不要只写参数，直接生成").no_generation
    assert instruction_scope("只用这两张图，帮我生成一条 4 秒视频").limits == {"video": 1}


def test_positional_request_protects_the_other_image_and_resolves_only_with_evidence():
    from app.agents.execution_scope import bind_scope

    left, right = media("a", "样片", 10), media("b", "对照图", 20)
    assert bind_scope("只改右图", [left, right], ["a", "b"]).references == {"a"}
    left.position_x = 20
    assert bind_scope("只改右图", [left, right], ["a", "b"]).clarify
    assert not bind_scope("这两张都改", [left, right], ["a", "b"]).clarify
    named = [media("1", "方案一"), media("2", "方案二"), media("3", "方案二")]
    assert bind_scope("第二张例外，用暖色，其他仍旧。", named).clarify


def test_directed_frame_edges_and_additive_steers_keep_source_read_only():
    from app.agents.execution_scope import instruction_scope
    from app.agents.model_hints import append_user_turn_text

    scope = instruction_scope(append_user_turn_text("只取一帧，不要改母本", "在1.50秒"))
    assert scope.mutation_error([{"op": "video_clip"}])
    assert scope.limits.get("frame") == 1
    assert not instruction_scope("先取一帧再生成一条视频").frame_only
    assert not instruction_scope("不要取帧，直接剪辑").frame_only
    assert not instruction_scope("用这张图做首帧，生成视频").frame_only
    assert instruction_scope("只取首帧").mutation_error([{"op": "extract_video_frame", "which": "last"}])
    assert not instruction_scope("只取首帧").mutation_error([{"op": "extract_video_frame", "which": "first"}])


def test_narrow_copy_edit_preserves_other_sentences_even_without_line_breaks():
    from app.agents.execution_scope import instruction_scope, verify_text_edit

    doc = media("n", "三句")
    doc.node_type = "text"
    doc.output = {"text": "起。承！合。"}
    scope = instruction_scope("只改第二句，其他不动")
    verify_text_edit(scope, doc, {"text": "起。接！合。"})
    with pytest.raises(ValueError, match="其余"):
        verify_text_edit(scope, doc, {"text": "开。接！合。"})


def test_draft_render_values_use_the_same_coercion_as_the_timeline():
    from app.agents.execution_scope import instruction_scope

    scope = instruction_scope("只留草稿，不要渲染")
    for value in (True, 1.0, " YES ", "on", 2):
        assert scope.mutation_error([{"op": "edit_timeline", "render": value}])
    for value in (False, "false", None, 0):
        assert not scope.mutation_error([{"op": "edit_timeline", "render": value}])
    assert instruction_scope("不取首帧，请剪掉最后一秒").no_frame
    assert not instruction_scope("不取首帧，请剪掉最后一秒").frame_only


def test_exact_last_frame_reads_the_last_sample_even_when_it_lasts_40ms(tmp_path):
    import io
    import subprocess

    import imageio_ffmpeg
    from PIL import Image

    from app.services.video_clip import extract_video_frame_sync

    clip = tmp_path / "last.mp4"
    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:size=64x64:rate=25:d=1",
            "-vf",
            "drawbox=x=0:y=0:w=64:h=64:color=blue:t=fill:enable='eq(n,24)'",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        check=True,
        timeout=15,
    )
    png, _, _ = extract_video_frame_sync(clip, which="last", exact=True)
    with Image.open(io.BytesIO(png)) as image:
        red, _, blue = image.convert("RGB").getpixel((20, 20))
        assert blue > red + 120


def test_bound_pair_ignores_later_drag_and_protects_uncertain_exclusions():
    from app.agents.execution_scope import bind_scope

    a, b, c = media("a", "新芽", 900), media("b", "新芽", -20), media("c", "排除 · 旧稿", 3)
    a.output = {"url": "a.png", "active_version": 2}
    b.output = {"url": "b.png", "active_version_id": "b1"}
    binding = {"image_order": ["a", "b"], "image_versions": {"a": "2", "b": "b1"}}
    request = "左边只借色温，改右边背包为绿色。不要使用排除图，不要增加连线。先确认范围。"
    scope = bind_scope(request, [c, b, a], ["b", "a"], binding=binding)
    assert scope.clarify and scope.excluded == {"c"}
    assert scope.descriptive == scope.references == {"a"} and scope.edit_base == "b"
    assert c not in select_referenced_media_nodes(
        all_nodes=[a, b, c], selected_node_ids=["a", "b"], prompt_text=request
    )
    exact = bind_scope(request.replace("排除图", c.title), [b, a, c], binding=binding)
    assert not exact.clarify and exact.edit_base == "b" and exact.excluded == {"c"}
    assert bind_scope("只改右图", [a, b], ["a", "b"]).edit_base == "a"
    assert not bind_scope("不要修改右图", [a, b], binding=binding).edit_base
    assert bind_scope("只改右图", [a], binding=binding).clarify
    assert bind_scope("只改右图", [a, b], ["a", "b"], binding={"ambiguous_pair": True}).clarify
    b.output = {"url": "b.png", "active_version_id": "b2"}
    changed = bind_scope("只改右图", [a, b], binding=binding)
    assert "版本" in changed.clarify and "b" in changed.excluded


def test_literal_role_choice_is_scoped_to_instruction_and_replayed_after_claim():
    from types import SimpleNamespace

    from app.agents.execution_scope import filter_turn_cards
    from app.agents.steer_state import apply_steer_preferences, claim_steers

    cards = [{"id": "same", "name": "新芽"}, {"id": "independent", "name": "雨站"}]
    binding = {"literal_character_ids": ["same"]}
    state = {"queued_steers": [{"message_id": "u", "turn_binding": binding}]}
    deps = SimpleNamespace()
    apply_steer_preferences(deps, claim_steers(state, recover=False))
    assert state["run_config"]["turn_binding"] == binding
    assert filter_turn_cards(deps, cards) == [cards[1]]
    apply_steer_preferences(deps, [{"turn_binding": {}}])
    assert filter_turn_cards(deps, cards) == cards


async def test_replayed_live_step_cannot_reopen_completed_tool(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.agents import canvas_agent

    publish = AsyncMock()
    monkeypatch.setattr(canvas_agent, "_safe_publish", publish)
    deps = SimpleNamespace(
        steps=[],
        active_tool_step_ids={},
        completed_tool_step_ids={},
        run_id="r",
        canvas_id="c",
        thread_id="th",
        lease_epoch="4",
        step_counter=0,
    )
    for status in ["running", "done", "running"]:
        await canvas_agent._emit_step(deps, tool="read", summary="same", status=status, tool_call_id="tool")
    assert not deps.active_tool_step_ids
    assert deps.steps[0]["status"] == "done" and deps.steps[0]["attempt"] == 4
    assert publish.await_count == 2
    deps.lease_epoch = 5
    await canvas_agent._emit_step(deps, tool="read", summary="same", status="running", tool_call_id="tool")
    assert deps.steps[0]["attempt"] == 5 and publish.await_count == 3


def test_undo_preview_only_uses_versions_from_recorded_media_changes():
    from app.agents.ops.changeset import summarize_changeset

    summary = summarize_changeset(
        [
            {"kind": "create_node", "node_id": "empty", "after_version": 1},
            {"kind": "generate", "node_id": "pending", "after_version": 2},
            {"kind": "generate", "node_id": "image", "after_version": 3, "completed": True},
            {"kind": "set_version", "node_id": "audio", "after_version": 4},
            {"kind": "set_version", "node_id": "audio", "after_version": 1},
            {"kind": "update_node", "node_id": "text", "after_version": 2, "bumped_media_version": True},
            {"kind": "move_node", "node_id": "moved", "after_version": 1},
            {"kind": "set_version", "node_id": "gone", "after_version": 2},
            {"kind": "delete_node", "node_id": "gone"},
        ]
    )
    assert summary["changed_node_versions"] == {"image": 3, "audio": 1, "text": 2}
    assert "changed_node_versions" not in summarize_changeset([{"kind": "set_version", "node_id": "old"}])


def test_changeset_separates_actual_content_from_relayout():
    from app.agents.ops.changeset import summarize_changeset

    result = summarize_changeset(
        [
            {"kind": kind, "node_id": nid}
            for kind, nid in [
                ("create_node", "a"),
                ("move_node", "a"),
                ("move_node", "b"),
                ("move_node", "b"),
                ("update_node", "c"),
                ("update_node", "c"),
                ("create_edge", "d"),
            ]
        ]
    )
    assert result["total"] == 7
    assert result["created"] == result["moved"] == result["content"] == result["connected"] == 1
    assert result["updated"] == 2


async def test_literal_role_does_not_reappear_in_approval_or_generation_contract(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.models import Base, Canvas, TaskItem
    from app.orchestration.generation_contract import bind_generation_inputs, verify_generation_inputs

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'literal.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            card = {"id": "role", "name": "夜班 站长", "description": "初稿", "source_node_ids": ["c"]}
            canvas = Canvas(id="canvas", settings={"character_cards": [card]})
            db.add(canvas)
            await db.flush()
            target = media("b", "雨站")
            target.canvas_id = canvas.id
            target.config = {"prompt": "请照录 @夜班 站长。"}
            db.add(target)
            task = TaskItem(id="t", target_node_id="b", assigned_agent="image_agent", result_payload={})
            with pytest.raises(ValueError, match="角色卡含已排除"):
                await bind_generation_inputs(db, "canvas", [task], {"c"})
            task.result_payload = {"literal_character_ids": ["role"]}
            await bind_generation_inputs(db, "canvas", [task], {"c"})
            canvas.settings = {"character_cards": [{**card, "description": "新稿"}]}
            await db.flush()
            await verify_generation_inputs(db, "canvas", [task])
    finally:
        await engine.dispose()


@pytest.mark.parametrize("verb", ["不使用", "排除掉", "不要参考", "忽略"])
def test_negative_pair_binding_keeps_forbidden_source_out_of_selection(verb):
    from app.agents.execution_scope import bind_scope
    from app.agents.model_hints import append_user_turn_text

    a, b = media("a", "雨站", 500), media("b", "雨站", 10)
    text = f"{verb}左图，只改右图"
    order = {"image_order": ["a", "b"]}
    bound = bind_scope(text, [b, a], binding=order)
    assert bound.excluded == {"a"} and bound.edit_base == "b" and not bound.clarify
    assert select_referenced_media_nodes(all_nodes=[a, b], selected_node_ids=["a", "b"], prompt_text=text) == [a]
    named = bind_scope(append_user_turn_text("请核对画布", f"{verb}雨站"), [a, b])
    assert named.excluded == {"a", "b"}


def test_exclusion_accepts_case_insensitive_title_and_does_not_treat_a_substring_as_exact():
    from app.agents.execution_scope import bind_scope

    a, b = media("a", "Night图"), media("b", "Night · 新稿")
    scope = bind_scope("不使用night图，继续写作", [a, b])
    assert not scope.clarify and scope.excluded == {"a"}
    a.title = "Night"
    scope = bind_scope("不要使用Night图", [a, b])
    assert scope.clarify and scope.excluded == {"a", "b"}


def test_batch_checks_real_changes_to_protected_sources_and_their_inputs():
    from types import SimpleNamespace

    from app.agents.execution_scope import bind_scope
    from app.agents.ops.batch_context import BatchContext
    from app.models.canvas import Canvas, CanvasEdge

    a, b = media("a", "雨站"), media("b", "雨站", 500)
    source = CanvasEdge(id="s", source_node_id="a", target_node_id="b")
    inbound = CanvasEdge(id="t", source_node_id="b", target_node_id="a")
    batch = BatchContext(
        deps=SimpleNamespace(),
        canvas=Canvas(id="c"),
        all_nodes=[a, b],
        all_edges=[inbound],
        by_id={"a": a, "b": b},
        edge_by_id={"t": inbound},
        is_pg=False,
        stage_b_uploaded_keys=[],
        preflight_remote_urls={},
        staged_media={},
    )
    scope = bind_scope("左边只借色温，只改右边", [a, b], ["a", "b"])
    batch.upserted_nodes[b.id] = b
    batch.validate_scope(scope)
    batch.upserted_edges["s"] = source
    with pytest.raises(ValueError, match="仅借用描述"):
        batch.validate_scope(scope)
    ordinary = bind_scope("左边只参考，只改右边", [a, b], ["a", "b"])
    batch.validate_scope(ordinary)
    batch.removed_edge_ids.add("t")
    with pytest.raises(ValueError, match="输入连线"):
        batch.validate_scope(ordinary)
    batch.removed_edge_ids.clear()
    batch.removed_node_ids.add(a.id)
    with pytest.raises(ValueError, match="被排除"):
        batch.validate_scope(ordinary)


def test_vertical_pair_preserves_send_order_and_stops_on_conflicting_evidence():
    from app.agents.execution_scope import bind_scope

    a, b = media("a", "新芽", 420), media("b", "新芽", 10)
    a.position_y, b.position_y = 10, 300
    nodes = [b, a]
    selected = ["b", "a"]
    text = "上图只作参考，只改下图的背包。"
    first = bind_scope(text, nodes, selected)
    assert first.references == {"a"} and first.edit_base == "b" and not first.clarify
    a.position_y = 300
    tied = bind_scope(text, nodes, selected)
    assert tied.clarify and tied.excluded == {"a", "b"}
    a.position_y = 420
    assert bind_scope(text, nodes, selected).edit_base == "a"
    frozen = {"image_order": ["a", "b"]}
    assert bind_scope(text, nodes, selected, binding=frozen).edit_base == "b"
    assert bind_scope(text, nodes, selected, [{"node_id": "a"}], frozen).clarify
    assert bind_scope("上图只作参考，只改右图", nodes, selected).clarify
    assert bind_scope("只改左图上方的字", nodes, selected).edit_base == "b"
    assert not bind_scope("上传图片，加上图片标题，保留「只改下图」", nodes, selected).edit_base
    assert bind_scope("忽略下图", nodes, selected).excluded == {"a"}


def test_quoted_and_abbreviated_exclusions_without_incidental_actions():
    from app.agents.execution_scope import bind_scope
    from app.agents.model_hints import USER_TURN_DELIMITER

    nodes = [media("a", "新芽"), media("c", "排除 · 旧稿")]
    for part in ["排除「旧稿」", "忽略“旧稿”", "不要使用排除", "排除旧稿图", '不要参考 "旧稿图"']:
        scope = bind_scope(part + "，保留主体", nodes, ["a"])
        assert scope.excluded == {"c"} and scope.clarify, part
    for part in ["忽略光线", "忽略原来的标题", "排除掉背景杂音", "保留「排除旧稿图」"]:
        scope = bind_scope(part, nodes, ["a"])
        assert not scope.clarify and not scope.excluded
    for part in ["排除「排除 · 旧稿」", '忽略 "排除 · 旧稿"', "不要使用排除 · 旧稿"]:
        exact = bind_scope(part, nodes, ["a"])
        assert exact.excluded == {"c"} and not exact.clarify
    named = bind_scope("新芽只作参考", nodes, ["c", "a"])
    assert named.references == {"a"} and named.edit_base == "c"
    assert bind_scope("排除「旧稿」" + USER_TURN_DELIMITER + "继续", nodes).excluded == {"c"}
    assert not bind_scope("排除「旧稿」" + USER_TURN_DELIMITER + "恢复使用排除 · 旧稿", nodes).excluded
