"""Offline replay of the voice-approval failures in the canvas field test."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.audio_guardrails import (
    check_spoken_script_length,
    drop_stale_voice_bindings,
    extract_spoken_script_for_target,
    is_spoken_request,
    reconcile_voice_params,
    validate_spoken_script,
)
from app.agents.deps import AgentDeps
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.tools.generation_tools import _compute_effective_prompt_for_node, generate
from app.core.config import Settings
from app.models import Base
from app.models.canvas import Canvas, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.user import User
from app.orchestration.approvals import approve_run_pending_generations
from app.providers.registry import ModelRegistry
from app.storage.local import LocalStorageProvider

SEED10 = "volcengine:seed-audio-1.0"
SEED15 = "volcengine:doubao-seed-audio-1-5-261128"
MINIMAX = "minimax:speech-2.8-turbo"
OLD = "zh_female_vv_moon_bigtts"
VOICE = "Chinese (Mandarin)_Warm_Bestie"
TITLE = "潮汐·来信"
SCRIPT = "寄给明天：愿你醒来，还听得见海。"
REQUEST = f"配一条普通话旁白，节点叫「{TITLE}」。只朗读镜头卡旁白原句“{SCRIPT}”，不要读标题。"


@pytest.fixture
async def speech_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.agents.canvas_agent.publish_canvas_event", AsyncMock())
    monkeypatch.setattr("app.agents.canvas_agent._emit_step", AsyncMock(return_value=1))
    monkeypatch.setattr("app.orchestration.approvals._safe_publish", AsyncMock())
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", AsyncMock())
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    try:
        async with maker() as db:
            db.add(
                User(id="user", username="voice_test", nickname="测试", email="voice@example.org", password_hash="x")
            )
            await db.flush()
            canvas = Canvas(id="canvas", user_id="user", title="潮汐邮局")
            run = AgentRun(id="run", canvas_id=canvas.id, status="running", goal=REQUEST, state={})
            audio = CanvasNode(
                id="node",
                canvas_id=canvas.id,
                node_type="audio",
                status="idle",
                title=TITLE,
                config={"model": SEED10, "model_source": "agent", "params": {"purpose": "voice", "voice_id": OLD}},
            )
            db.add(canvas)
            await db.flush()
            db.add_all([run, audio])
            await db.commit()
            settings = Settings(storage_local_root=str(tmp_path / "storage"))
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(settings),
                storage=LocalStorageProvider(settings),
                run_id=run.id,
                requester_user_id=canvas.user_id,
                generation_mode="smart",
                allow_sandbox=True,
                latest_user_text=REQUEST,
            )
            deps.aliases.register_node(audio)
            yield deps, run, audio, deps.aliases.alias_of(audio.id)
    finally:
        await engine.dispose()


async def test_no_spoken_title_fallback_or_wrong_approval_and_exact_retry(speech_case):
    deps, run, node, target = speech_case
    assert _compute_effective_prompt_for_node({}, node) == ""
    for i, prompt in enumerate(("", TITLE, SCRIPT[:-1], SCRIPT + "多念一句")):
        msg = await generate(
            SimpleNamespace(deps=deps, tool_call_id=f"bad{i}"), [{"target": target, "prompt": prompt, "model": SEED10}]
        )
        assert "无法派发" in msg and "原文" in msg
        assert not (await deps.db.scalars(select(TaskItem))).all()
        assert not deps.waiting_approval_task_ids
        assert deps.turn_audio_voice_dispatches == 0
    success = await generate(
        SimpleNamespace(deps=deps, tool_call_id="fixed"), [{"target": target, "prompt": SCRIPT, "model": SEED10}]
    )
    assert "等待用户审批" in success
    task = (await deps.db.scalars(select(TaskItem))).one()
    assert node.config["prompt"] == task.instruction == SCRIPT
    assert task.result_payload["params"]["voice_id"] == OLD
    await deps.db.refresh(run)
    run.status = "waiting_approval"
    await deps.db.commit()
    assert await approve_run_pending_generations(db=deps.db, run=run, task_models={task.id: SEED15}) == [task.id]
    await deps.db.refresh(task)
    await deps.db.refresh(node)
    assert task.instruction == node.config["prompt"] == SCRIPT
    assert task.result_payload["model_spec"] == node.config["model"] == SEED15
    for params in (node.config["params"], task.result_payload["params"]):
        assert "voice_id" not in params
        assert params["purpose"] == "voice"


@pytest.mark.parametrize("voice", [{"speaker": "zh_female_warm"}, {"voice_type": "auto"}, {}])
async def test_approval_honors_voice_replacement_or_clear_on_same_model(speech_case, voice):
    deps, run, node, target = speech_case
    await generate(
        SimpleNamespace(deps=deps, tool_call_id="draft"), [{"target": target, "prompt": SCRIPT, "model": SEED10}]
    )
    task = (await deps.db.scalars(select(TaskItem))).one()
    assert task.result_payload["params"]["voice_id"] == OLD
    await deps.db.refresh(run)
    run.status = "waiting_approval"
    node.config = {**node.config, "params": {"purpose": "voice", **voice}}
    await deps.db.commit()
    assert await approve_run_pending_generations(db=deps.db, run=run) == [task.id]
    await deps.db.refresh(task)
    params = task.result_payload["params"]
    assert "voice_id" not in params
    assert voice.items() <= params.items()


def test_queued_audio_keeps_only_live_bindings_and_preserves_legacy_fallback():
    params = {"voice_id": OLD, "voice_clone_id": "prior", "speaker_id": "old-slot", "speed": 1.1}
    drop_stale_voice_bindings(params, None)
    assert params["voice_id"] == OLD
    live = {"voice_type": "auto"}
    params.update(live)
    drop_stale_voice_bindings(params, live)
    assert params == {"voice_type": "auto", "speed": 1.1}


def test_minimax_speech_limit_only_counts_spoken_copy():
    script = "甲" * 10_000
    assert is_spoken_request(MINIMAX, {"purpose": "music"})
    check_spoken_script_length(script, MINIMAX)
    check_spoken_script_length(f"参考 @音频1 的音色，以自然温和的语气说：{script}", MINIMAX)
    with pytest.raises(ValueError, match="10000"):
        check_spoken_script_length(script + "。", "speech-2.8-hd")
    for model in ("minimax:music-3.0", "music-3"):
        check_spoken_script_length(script + "。", model)
        check_spoken_script_length("", model)


@pytest.mark.parametrize(("model", "limit"), [(MINIMAX, 10000), (SEED10, 3000), (SEED15, 10000)])
async def test_speech_overflow_rejected_at_draft_and_approval(speech_case, model, limit):
    deps, run, node, target = speech_case
    too_long = "甲" * (limit + 1)
    error = await generate(
        SimpleNamespace(deps=deps, tool_call_id="long"), [{"target": target, "prompt": too_long, "model": model}]
    )
    assert str(limit) in error
    assert not (await deps.db.scalars(select(TaskItem))).all()
    await generate(
        SimpleNamespace(deps=deps, tool_call_id="short"), [{"target": target, "prompt": SCRIPT, "model": model}]
    )
    await deps.db.refresh(run)
    run.status = "waiting_approval"
    node.config = {**node.config, "prompt": too_long}
    await deps.db.commit()
    with pytest.raises(ValueError, match=str(limit)):
        await approve_run_pending_generations(db=deps.db, run=run)


async def test_agent_model_edit_and_replacement_keep_one_script(speech_case):
    deps, run, node, target = speech_case
    response = await execute_canvas_ops_batch(
        deps=deps,
        ops=[
            {"op": "update_node", "target": target, "model": SEED15, "prompt": SCRIPT, "params": {"speed_ratio": 0.95}},
        ],
    )
    assert "已清除旧模型音色" in response["results_text"]
    await deps.db.refresh(node)
    assert "voice_id" not in node.config["params"]
    response = await generate(
        SimpleNamespace(deps=deps, tool_call_id="replace"),
        [
            {
                "target": target,
                "model": MINIMAX,
                "params": {"voice_id": VOICE},
                "prompt": f"参考 @音频1 的音色，以自然温和的语气说：“{SCRIPT}”",
            }
        ],
    )
    assert "等待用户审批" in response
    task = (await deps.db.scalars(select(TaskItem))).one()
    assert node.config["prompt"] == task.instruction == SCRIPT
    assert task.result_payload["params"]["voice_id"] == VOICE
    assert task.result_payload["params"]["speed_ratio"] == 0.95


@pytest.mark.parametrize("mode", ["manual", "auto", "smart"])
async def test_generate_without_separate_edit_reconciles_models(mode, speech_case):
    deps, run, node, target = speech_case
    deps.generation_mode = mode
    response = await generate(
        SimpleNamespace(deps=deps, tool_call_id="switch"), [{"target": target, "model": SEED15, "prompt": SCRIPT}]
    )
    await deps.db.refresh(node)
    assert "voice_id" not in node.config["params"]
    assert node.config["prompt"] == SCRIPT
    if mode == "manual":
        assert not (await deps.db.scalars(select(TaskItem))).all()
    else:
        assert "核对或重选音色" in response
        task = (await deps.db.scalars(select(TaskItem))).one()
        assert "voice_id" not in task.result_payload["params"]
        assert task.result_payload["awaiting_approval"]


def test_precise_quotes_and_explicit_title_without_title_guessing():
    def issue(prompt, request, single=True, verbatim=True):
        return validate_spoken_script(prompt, TITLE, request, single_voice=single, verbatim=verbatim)

    assert issue(TITLE, "不要朗读标题。")
    assert issue(TITLE, "请朗读节点标题。") is None
    assert issue(TITLE, f"只朗读「{TITLE}」") is None
    assert issue(SCRIPT, REQUEST) is None
    assert issue(f"成年女声说“{SCRIPT}”", REQUEST, verbatim=False) is None
    assert issue("短句", REQUEST, single=False) is None
    assert issue("第二段", "甲只读“第一段”，乙只读“第二段”。") is None
    assert issue("广播", "不要只读“标题”。") is None
    assert issue("一段\n二段。", "逐字朗读：“一段\n二段。”") is None
    assert issue("一段二段。", "逐字朗读：“一段\n二段。”")
    assert extract_spoken_script_for_target("一段\n二段。", SEED10)[0] == "一段\n二段。"
    for purpose in ("music", "sfx", "dubbing", "separate"):
        assert not is_spoken_request(SEED15, {"purpose": purpose})
    assert not is_spoken_request("minimax:music-3.0", {})


def test_raw_identifier_reuse_and_alias_precedence():
    for key in ("voice_id", "voice_type", "speaker", "voice"):
        original = {key: OLD, "speed_ratio": 0.95}
        params = dict(original)
        assert reconcile_voice_params(params, SEED10, SEED15, original)
        assert params == {"speed_ratio": 0.95}
    for preset in ("auto", "zh_female_warm", "zh_female_vv_uranus_bigtts"):
        params = {"voice_id": preset}
        assert not reconcile_voice_params(params, SEED10, SEED15, dict(params))
        assert params["voice_id"] == preset
    params = {"voice_id": OLD}
    assert not reconcile_voice_params(params, SEED10, SEED10, dict(params))
    assert params["voice_id"] == OLD
    params = {"voice_id": OLD, "speaker": "custom"}
    reconcile_voice_params(params, SEED10, SEED10, {"voice_id": OLD}, {"speaker": "custom"})
    assert params == {"speaker": "custom"}
    reconcile_voice_params(params, SEED10, SEED15, {"speaker": OLD}, {"speaker": "custom"})
    assert params == {"speaker": "custom"}
    params = {"voice_id": VOICE}
    assert not reconcile_voice_params(params, MINIMAX, "minimax:speech-2.8-hd", dict(params))
    assert params["voice_id"] == VOICE


@pytest.mark.parametrize("joiner", ["和", "、", "\n", "；以及", " and "])
def test_multiple_quotes_do_not_force_only_the_first_line(joiner):
    request = f"只读“早安”{joiner}“晚安”"
    assert validate_spoken_script("早安\n晚安", TITLE, request, single_voice=True, verbatim=True) is None


@pytest.mark.parametrize("alias", ["music-3.0", "music-3", "minimax-music", "music3.0"])
def test_music_aliases_keep_silent_or_lyrics_only_prompt(alias):
    from app.orchestration.approvals import allows_empty_generation_prompt

    for params in ({"is_instrumental": True}, {"lyrics": "原创测试文字"}):
        node = CanvasNode(node_type="audio", title=TITLE, config={"model": alias, "params": params})
        assert not is_spoken_request(alias, params)
        assert allows_empty_generation_prompt("audio", alias, params)
        assert _compute_effective_prompt_for_node({}, node) == ""


async def test_allow_instrumental_approval_with_empty_prompt_and_short_model_name(speech_case):
    deps, run, node, target = speech_case
    node.config = {"model": "minimax:music-3.0", "params": {"is_instrumental": True}, "prompt": ""}
    await deps.db.commit()
    result = await generate(
        SimpleNamespace(deps=deps, tool_call_id="music"), [{"target": target, "model": "minimax:music-3.0"}]
    )
    assert "等待用户审批" in result
    task = (await deps.db.scalars(select(TaskItem))).one()
    await deps.db.refresh(run)
    run.status = "waiting_approval"
    await deps.db.commit()
    assert await approve_run_pending_generations(db=deps.db, run=run, task_models={task.id: "music-3"}) == [task.id]
    await deps.db.refresh(task)
    assert task.instruction == ""
    assert task.result_payload["model_spec"] == "minimax:music-3.0"


@pytest.mark.parametrize("mode", ["manual", "smart", "auto"])
async def test_background_music_does_not_disable_exact_script_check(speech_case, mode):
    deps, _, node, target = speech_case
    deps.generation_mode = mode
    music = CanvasNode(
        id="music",
        canvas_id=node.canvas_id,
        node_type="audio",
        status="idle",
        title="镜头配乐",
        config={"model": "minimax:music-3.0", "params": {"is_instrumental": True}},
    )
    deps.db.add(music)
    await deps.db.commit()
    deps.aliases.register_node(music)
    result = await generate(
        SimpleNamespace(deps=deps, tool_call_id="mixed"),
        [
            {"target": deps.aliases.alias_of(music.id), "model": "minimax:music-3.0", "prompt": "轻柔纯音乐"},
            {"target": target, "model": SEED10, "prompt": SCRIPT[:-2]},
        ],
    )
    assert "逐字原文不一致" in result
    assert not (await deps.db.scalars(select(TaskItem))).all()
    await deps.db.refresh(node)
    await deps.db.refresh(music)
    assert "prompt" not in node.config and "prompt" not in music.config


@pytest.mark.parametrize(
    "bad",
    [
        "底噪：以轻雨声作为全程环境底声。人声说“晚上好。末班车已到站。”",
        "成年女声说“末班车已到站。”，背景音：混入轻雨声。",
        "女声先说“早上好”，再说“末班车已到站。”",
    ],
)
async def test_separate_track_rejects_outdated_single_line_before_approval(speech_case, bad):
    deps, _, node, target = speech_case
    deps.latest_user_text = "只做封面和一句“末班车已到站。”雨声另放一轨，已有可用就复用。"
    msg = await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": bad, "model": SEED15}])
    assert "无法派发" in msg
    assert not (await deps.db.scalars(select(TaskItem))).all()
    assert node.status == "idle"
    good = "成年女声，干声，无背景音，不混入雨声。只说“末班车已到站。”"
    msg = await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": good, "model": SEED15}])
    assert "等待用户审批" in msg


async def test_chat_only_refuses_both_mutation_and_media_task(speech_case):
    deps, _, node, target = speech_case
    deps.latest_user_text = "只在聊天里给两种方案，不要改动画布，也别生成。"
    result = await execute_canvas_ops_batch(deps=deps, ops=[{"op": "update_node", "target": target, "title": "误写"}])
    assert not result["ok"] and node.title == TITLE
    await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    assert not (await deps.db.scalars(select(TaskItem))).all()


async def test_approval_rechecks_only_selected_sources_and_tracks_final_prompt(speech_case):
    from fastapi import HTTPException

    from app.models.canvas import CanvasEdge
    from app.orchestration.generation_contract import dispatch_key, verify_generation_inputs

    deps, run, node, target = speech_case
    source = CanvasNode(
        id="src",
        canvas_id="canvas",
        node_type="text",
        status="done",
        output={"active_version": 1, "text": "旧台词"},
        title="文案",
    )
    deps.db.add(source)
    await deps.db.flush()
    edge = CanvasEdge(id="edge", canvas_id="canvas", source_node_id="src", target_node_id=node.id)
    deps.db.add(edge)
    await deps.db.commit()
    msg = await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    assert "等待用户审批" in msg
    task = (await deps.db.scalars(select(TaskItem))).one()
    run.status = "waiting_approval"
    source.output = {"active_version": 2, "text": "替换台词"}
    await deps.db.commit()
    with pytest.raises(HTTPException) as error:
        await approve_run_pending_generations(db=deps.db, run=run)
    assert error.value.status_code == 409 and task.status == "pending"
    source.output = {"active_version": 1, "text": "旧台词"}
    source.position_x = 100
    await deps.db.commit()
    assert await approve_run_pending_generations(db=deps.db, run=run) == [task.id]
    assert task.result_payload["dispatch_key"] == dispatch_key(task, node)
    node.config = {**node.config, "prompt": "批准后变更"}
    assert dispatch_key(task, node) != task.result_payload["dispatch_key"]
    await deps.db.delete(edge)
    await deps.db.commit()
    with pytest.raises(ValueError, match="引用版本"):
        await verify_generation_inputs(deps.db, "canvas", [task])


async def test_generation_unit_limit_covers_batches_and_multiple_images(speech_case):
    from app.agents.execution_scope import instruction_scope
    from app.agents.generation_targets import check_requested_outputs

    deps, run, _, _ = speech_case
    s = instruction_scope("做一张封面")
    a, b = [CanvasNode(id=t, canvas_id="canvas", node_type="image", title=t, config={}) for t in ("a", "b")]
    assert not await check_requested_outputs(deps, s, [({}, a)], {}, {})
    assert await check_requested_outputs(deps, s, [({}, a), ({}, b)], {}, {})
    assert await check_requested_outputs(
        deps, s, [({"params": {"sequential_image_generation_options": {"max_images": 2}}}, a)], {}, {}
    )
    assert await check_requested_outputs(deps, instruction_scope("只把背包改绿"), [({}, a)], {}, {})
    assert await check_requested_outputs(deps, instruction_scope("只把背包改绿"), [({}, a)], {"a": {"b"}}, {"b": b})
    b.output = {"url": "b.png"}
    assert not await check_requested_outputs(deps, instruction_scope("只把背包改绿"), [({}, a)], {"a": {"b"}}, {"b": b})
    deps.db.add(a)
    await deps.db.flush()
    task = TaskItem(
        id="a1",
        run_id=run.id,
        canvas_id="canvas",
        status="completed",
        target_node_id="a",
        assigned_agent="image_agent",
        title="A",
        instruction="out",
        result_payload={"modality": "image"},
    )
    deps.db.add(task)
    await deps.db.commit()
    assert await check_requested_outputs(deps, s, [({}, b)], {}, {})
    task.status = "cancelled"
    await deps.db.commit()
    assert not await check_requested_outputs(deps, s, [({}, b)], {}, {})


def _stereo_wav(width=2, *, signal=False):
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(width)
        wav.setframerate(16000)
        zero = b"\x80" if width == 1 else b"\0" * width
        wav.writeframes(zero * 31999 + (b"\1" + zero[1:] if signal else zero))
    return buf.getvalue()


@pytest.mark.parametrize("width", [1, 2, 3, 4])
def test_silence_requires_complete_pcm_and_every_sample(width):
    from app.agents.audio_evidence import is_digital_silence

    data = _stereo_wav(width)
    assert is_digital_silence(None, data)
    assert not is_digital_silence(None, _stereo_wav(width, signal=True))
    assert not is_digital_silence(None, data[:-1])
    assert not is_digital_silence(None, b"invalid")


async def test_zero_audio_rejects_stale_transcript_and_skips_asr(speech_case, monkeypatch):
    from app.agents.perception import _perceive_single_node
    from app.agents.tools import canvas_tools

    deps, _, audio, target = speech_case
    stored = await deps.storage.put_bytes(
        _stereo_wav(), object_key="canvas/canvas/recording.wav", content_type="audio/wav"
    )
    audio.output = {
        "url": stored.public_url,
        "object_key": stored.object_key,
        "mime_type": "audio/wav",
        "duration": 1,
        "transcript": "虚构台词",
        "media_caption_url": stored.public_url,
        "media_caption": "人群在说话",
    }
    await deps.db.commit()
    spy = AsyncMock(return_value="虚构台词")
    monkeypatch.setattr(canvas_tools, "_run_video_audio_asr_extract", spy)
    for question in ("有没有声音？", None):
        cap, _, persist, _ = await _perceive_single_node(
            audio,
            models=deps.models,
            storage=deps.storage,
            agent_supports_vision=False,
            db=deps.db,
            requester_user_id="user",
            question=question,
        )
        assert "数字静音" in cap and "虚构" not in cap and "人群" not in cap
        assert persist is (not question)
    result = await canvas_tools.inspect(
        SimpleNamespace(deps=deps, tool_call_id="aud"), targets=[target], detail="video_audio"
    )
    assert "数字静音" in str(result)
    spy.assert_not_awaited()


async def test_rough_cut_draft_never_produces_a_render_job(speech_case):
    from app.models.canvas import CanvasEdge

    deps, _, _, _ = speech_case
    deps.latest_user_text = "用现成材料做一个小样，先留一个能编辑的草稿。"
    st = await deps.storage.put_bytes(
        b"not a rendered movie", object_key="canvas/canvas/movie.mp4", content_type="video/mp4"
    )
    video = CanvasNode(
        id="src",
        canvas_id="canvas",
        node_type="video",
        status="done",
        title="原片",
        config={},
        output={"url": st.public_url, "object_key": st.object_key, "duration": 5, "ratio": "16:9"},
    )
    deps.db.add(video)
    await deps.db.commit()
    al = deps.aliases.register_node(video)
    reply = await execute_canvas_ops_batch(
        deps=deps, ops=[{"op": "export_rough_cut", "video_targets": [al], "ref": "cut"}]
    )
    assert reply["ok"] and "未渲染" in str(reply), reply
    draft = await deps.db.get(CanvasNode, deps.aliases.resolve("cut"))
    assert draft and draft.status == "idle" and not draft.output
    spec = draft.config["timeline_spec"]
    assert spec["revision"] == 1 and spec["video_clips"][0]["node_id"] == "src"
    assert await deps.db.scalar(
        select(CanvasEdge.id).where(CanvasEdge.target_node_id == draft.id, CanvasEdge.source_node_id == "src")
    )
    assert not await deps.db.scalar(select(TaskItem.id))


async def test_request_for_approval_overrides_auto_and_a_followup_respects_manual(speech_case):
    deps, _, _, target = speech_case
    deps.generation_mode = "auto"
    deps.latest_user_text = "只准备参数，先别生成。"
    await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    assert not await deps.db.scalar(select(TaskItem.id))
    deps.latest_user_text = "准备这一条配音，先等我批准。"
    await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    item = (await deps.db.scalars(select(TaskItem))).one()
    assert item.result_payload["awaiting_approval"] and item.status == "pending"


def test_real_pause_comparison_measures_delta_only_for_two_single_gaps():
    import io
    import wave

    from app.agents.audio_evidence import describe_pauses, internal_pauses

    def voice(gap: int):
        f = io.BytesIO()
        with wave.open(f, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            tone = b"\x00\x60" * 8000
            wav.writeframes(tone + b"\0\0" * gap + tone)
        return internal_pauses(f.getvalue(), None)

    a = voice(18240)
    assert len(a) == 1
    assert "增量" in describe_pauses([("v1", a)])
    assert "+0.000s" in describe_pauses([("v1", a), ("v2", voice(18240))])
    assert "+0.300s" in describe_pauses([("v1", a), ("v2", voice(23040))])
    assert "时长差" not in describe_pauses([("v1", a), ("v2", [])])


def test_compressed_silence_is_distinct_from_decode_failure(tmp_path: Path):
    import imageio_ffmpeg

    from app.agents.audio_evidence import is_digital_silence
    from app.services.image_studio import run_ffmpeg_killable

    src = tmp_path / "source.wav"
    src.write_bytes(_stereo_wav())
    out = tmp_path / "audio.flac"
    res = run_ffmpeg_killable([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(src), str(out)])
    assert res.returncode == 0
    assert is_digital_silence(out, None)
    assert not is_digital_silence(None, b"this is not audio at all")


@pytest.mark.parametrize("change", ["none", "disabled", "permission", "switch", "params", "locked", "stopped"])
async def test_post_preflight_guard_uses_current_access_and_inputs(speech_case, change):
    from app.orchestration.direct_dispatch import ExecutionCancelledError
    from app.orchestration.generation_contract import verify_agent_submission
    from app.services.direct_jobs import config_key

    deps, run, node, target = speech_case
    msg = await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    assert "等待用户审批" in msg
    task = (await deps.db.scalars(select(TaskItem))).one()
    run.status = "waiting_approval"
    await deps.db.commit()
    assert await approve_run_pending_generations(db=deps.db, run=run) == [task.id]
    task.status = "running"
    before = config_key(node.config)
    if change == "disabled":
        (await deps.db.get(User, "user")).is_active = False
    elif change == "permission":
        deps.db.add(
            User(id="someone-else", username="other", nickname="owner", email="other@example.org", password_hash="x")
        )
        await deps.db.flush()
        (await deps.db.get(Canvas, run.canvas_id)).user_id = "someone-else"
    elif change == "switch":
        node.output = {"active_version": 2}
    elif change == "params":
        node.config = {**node.config, "prompt": "偷偷换了台词"}
    elif change == "locked":
        node.config = {**node.config, "locked": True}
    elif change == "stopped":
        run.state = {**run.state, "in_flight_steers": [{"content": "先别生成。"}]}
    await deps.db.commit()
    if change == "none":
        await verify_agent_submission(deps.db, task.id, node.id, run.canvas_id, before)
    else:
        with pytest.raises((ExecutionCancelledError, ValueError)):
            await verify_agent_submission(deps.db, task.id, node.id, run.canvas_id, before)


async def test_text_only_and_exclusions_apply_to_parameter_references(speech_case):
    from app.agents.execution_scope import bind_scope
    from app.agents.generation_targets import generation_graph

    deps, _, _, _ = speech_case
    src = CanvasNode(
        id="old", title="样片", canvas_id="canvas", node_type="image", status="done", output={"url": "old.png"}
    )
    dst = CanvasNode(
        id="new",
        title="封面",
        canvas_id="canvas",
        node_type="image",
        config={"params": {"reference_images": ["old.png"]}},
    )
    deps.db.add_all([src, dst])
    await deps.db.commit()
    for request in ("这次只参考文字", "不再参考样片"):
        scope = bind_scope(request, [src, dst])
        with pytest.raises(ValueError, match="参考|排除"):
            await generation_graph(deps, scope, [({}, dst)], {dst.id: dst})
        await generation_graph(deps, scope, [({"params": {"reference_images": []}}, dst)], {dst.id: dst})
    await generation_graph(deps, bind_scope("参考样片", [src, dst]), [({}, dst)], {dst.id: dst})


async def test_reviewed_task_can_still_finish_through_local_runner(speech_case, monkeypatch):
    from dataclasses import replace

    from app.orchestration import direct_runner

    deps, run, node, target = speech_case
    original_resolver = direct_runner.resolve_direct_model
    monkeypatch.setattr(
        direct_runner,
        "resolve_direct_model",
        lambda **kwargs: replace(original_resolver(**kwargs), sandbox=True, configured=False),
    )
    monkeypatch.setattr(direct_runner, "_safe_publish", AsyncMock())
    monkeypatch.setattr(direct_runner, "acquire_node_lock", AsyncMock(return_value="local"))
    monkeypatch.setattr(direct_runner, "release_node_lock", AsyncMock())
    monkeypatch.setattr("app.core.redis.is_run_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr("app.core.redis.is_task_cancelled", AsyncMock(return_value=False))
    msg = await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    assert "等待用户审批" in msg
    task = (await deps.db.scalars(select(TaskItem))).one()
    run.status = "waiting_approval"
    await deps.db.commit()
    assert await approve_run_pending_generations(db=deps.db, run=run) == [task.id]
    task.status = "running"
    await deps.db.commit()
    await direct_runner.execute_node_directly(
        db=deps.db,
        node=node,
        prompt=SCRIPT,
        params=node.config["params"],
        model_spec=SEED10,
        allow_sandbox=True,
        models=deps.models,
        storage=deps.storage,
        requester_user_id="user",
        task_id=task.id,
        run_id=run.id,
        execution_mode="agent",
    )
    await deps.db.refresh(node)
    assert node.status == "done"
    assert node.output["url"] and node.output["versions"]


async def test_verified_compressed_silence_never_replays_stale_transcript(speech_case, tmp_path):
    import imageio_ffmpeg

    from app.agents.perception import _perceive_single_node
    from app.services.image_studio import run_ffmpeg_killable

    deps, _, audio, _ = speech_case
    wav = tmp_path / "zero.wav"
    wav.write_bytes(_stereo_wav())
    flac = tmp_path / "upload.flac"
    assert run_ffmpeg_killable([imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(wav), str(flac)]).returncode == 0
    stored = await deps.storage.put_bytes(
        flac.read_bytes(), object_key="canvas/canvas/upload.flac", content_type="audio/flac"
    )
    audio.output = {
        "url": stored.public_url,
        "object_key": stored.object_key,
        "mime_type": "audio/flac",
        "source": "upload",
        "duration": 1,
        "transcript": "错误台词",
        "media_caption": "错误解析",
        "media_caption_url": stored.public_url,
    }
    await deps.db.commit()
    for _ in range(2):
        cap, *_ = await _perceive_single_node(
            audio,
            models=deps.models,
            storage=deps.storage,
            agent_supports_vision=False,
            db=deps.db,
            requester_user_id="user",
        )
        assert "数字静音" in cap and "错误" not in cap


async def test_disconnect_by_id_cannot_mutate_reference_inputs(speech_case):
    from app.agents.execution_scope import bind_scope
    from app.models.canvas import CanvasEdge

    deps, _, node, _ = speech_case
    src = CanvasNode(id="copy", canvas_id="canvas", node_type="text", title="文案")
    deps.db.add(src)
    await deps.db.flush()
    deps.db.add(CanvasEdge(id="link", canvas_id="canvas", source_node_id=src.id, target_node_id=node.id))
    await deps.db.commit()
    deps.latest_user_text = f"「{TITLE}」只作参考，不改它"
    deps.execution_scope = (deps.latest_user_text, bind_scope(deps.latest_user_text, [src, node]))
    op = {"op": "disconnect", "edge_id": "link"}
    result = await execute_canvas_ops_batch(deps=deps, ops=[op])
    assert not result["ok"]
    assert await deps.db.get(CanvasEdge, "link") is not None
    deps.latest_user_text = "请断开这条连线"
    assert (await execute_canvas_ops_batch(deps=deps, ops=[op]))["ok"]
    assert await deps.db.get(CanvasEdge, "link") is None


def _with_pauses(n=1):
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((2, 2, 16000, 0, "NONE", ""))
        phrase = b"\xff\x30\x00\x90" * 5600
        w.writeframes(phrase + (b"\0" * 4 * 6400 + phrase) * n)
    return buf.getvalue()


async def test_extend_pause_saves_new_version_and_shifts_cues(speech_case):
    import io
    import wave

    deps, _, node, target = speech_case
    source = _with_pauses()
    stored = await deps.storage.put_bytes(source, object_key="canvas/canvas/source.wav", content_type="audio/wav")
    node.status = "done"
    node.output = {
        "url": stored.public_url,
        "object_key": stored.object_key,
        "duration": 1.1,
        "mime_type": "audio/wav",
        "subtitle_srt": "1\n00:00:00,000 --> 00:00:00,350\n甲\n\n2\n00:00:00,750 --> 00:00:01,100\n乙\n",
    }
    await deps.db.commit()
    deps.latest_user_text = "原声不动，只把旁白逗号处多停0.3秒，不要变速"
    op = {"op": "audio_clip", "mode": "extend_pause", "target": target, "delta_sec": 0.3}
    scaled = await execute_canvas_ops_batch(deps=deps, ops=[{"op": "audio_clip", "target": target, "speed": 0.9}])
    assert not scaled["ok"] and "extend_pause" in str(scaled)
    wrong = await execute_canvas_ops_batch(deps=deps, ops=[dict(op, delta_sec=0.7)])
    assert "增量" in str(wrong)
    deps.latest_user_text = "只把 0.55 秒附近的停顿延长 0.3 秒，保留原声。"
    wrong_at = await execute_canvas_ops_batch(deps=deps, ops=[dict(op, at_sec=0.51)])
    assert not wrong_at["ok"] and "at_sec" in str(wrong_at)
    result = await execute_canvas_ops_batch(deps=deps, ops=[op])
    assert result["ok"] and "0.400s → 0.700s" in str(result), result
    new = (await deps.db.scalars(select(CanvasNode).where(CanvasNode.id != node.id))).one()
    assert new.output["pause_edit"]["added_frames"] == 4800
    assert new.output["duration"] == 1.4 and new.output["origin_node_id"] == node.id
    assert "00:00:01,050 --> 00:00:01,400" in new.output["subtitle_srt"]
    assert node.output["url"] == stored.public_url and "00:00:00,750" in node.output["subtitle_srt"]
    with wave.open(io.BytesIO(await deps.storage.get_bytes(new.output["object_key"])), "rb") as w:
        assert w.getnframes() == 22400
        expected = source[44:]
        assert w.readframes(22400) == expected[:35200] + b"\x00" * 19200 + expected[35200:]


def test_pause_requires_unique_gap_and_positive_delta(tmp_path):
    from app.services.pause_edit import extend_pause_sync, pause_parameters

    for invalid in (-1, 0, True, float("nan"), "0.3", None, 11):
        with pytest.raises(ValueError):
            pause_parameters({"delta_sec": invalid})
    source = tmp_path / "input.wav"
    source.write_bytes(_with_pauses(2))
    for at in (None, 0.1, 100):
        with pytest.raises(ValueError, match="at_sec"):
            extend_pause_sync(source, tmp_path, 0.3, at, {})
    _, duration, fields = extend_pause_sync(source, tmp_path, 0.3, 1.3, {"transcript": "甲乙丙"})
    assert fields["transcript"] == "甲乙丙" and duration == 2.15
    assert fields["pause_edit"]["at_sec"] == 1.3


def test_audio_signal_weak_not_silence_and_parallel_conflict():
    from app.agents.audio_evidence import probe_audio_signal, transcript_caution

    assert probe_audio_signal(None, None).state == "missing"
    assert probe_audio_signal(None, b"not really a recorded file").state == "decode_failed"
    assert probe_audio_signal(None, _stereo_wav()).state == "silent"
    assert probe_audio_signal(None, _stereo_wav(signal=True)).state == "near_silent"
    assert probe_audio_signal(None, _stereo_wav(1)[:-1] + b"\x81").state == "low"
    assert probe_audio_signal(None, _with_pauses()).state == "signal"
    speech = "【备用听写】\n[0s–1s] 欢迎回家"
    assert "冲突" in transcript_caution("无对白", speech)
    assert "冲突" in transcript_caution("未发现明显的人声", speech)
    assert probe_audio_signal(None, _stereo_wav()[:-8]).state == "decode_failed"
    assert "冲突" in transcript_caution("听到“回家吧”", speech)
    assert not transcript_caution("听到“欢迎回家”", speech)
    assert not transcript_caution("无对白", "【SAUC 403】")


async def test_permission_backoff_only_for_same_sauc_configuration(monkeypatch):
    from app.providers.volcengine import audio

    monkeypatch.setattr(audio, "_ASR_RETRY_AT", {})
    now = 200.0
    monkeypatch.setattr(audio, "time", SimpleNamespace(monotonic=lambda: now))
    provider = audio.VolcengineAudioProvider(Settings(volcengine_speech_api_key="test_one"))
    attempts = []

    async def fake(*_):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("HTTP 403")
        if len(attempts) == 2:
            raise TimeoutError()
        yield "ok"

    monkeypatch.setattr(provider, "_sauc_stream", fake)

    async def run():
        return [r async for r in provider.stream_transcribe(None)]

    with pytest.raises(RuntimeError, match="403"):
        await run()
    with pytest.raises(PermissionError):
        await run()
    assert len(attempts) == 1
    provider.settings.volcengine_speech_api_key = "test_two"
    with pytest.raises(TimeoutError):
        await run()
    assert await run() == ["ok"]
    provider.settings.volcengine_speech_api_key = "test_one"
    provider.settings.volcengine_asr_resource_id = "other"
    assert await run() == ["ok"]
    provider.settings.volcengine_asr_resource_id = "volc.seedasr.sauc.duration"
    with pytest.raises(PermissionError):
        await run()
    now += 61
    assert await run() == ["ok"] and len(attempts) == 5


def test_existing_recording_timing_not_resynthesized():
    from app.agents.audio_guardrails import validate_audio_batch, voice_continuity_notice

    items = [(SimpleNamespace(node_type="audio", title="录音"), SEED10, {"purpose": "voice"}, SCRIPT)]
    for request in ["原声只延长停顿，别重配", "把这条旁白在句中多停 300 毫秒"]:
        with pytest.raises(ValueError, match="extend_pause"):
            validate_audio_batch(items, request)
    for request in ["重配原声，句中多停半秒", "给我新录一版，逗号后多停半秒"]:
        assert validate_audio_batch(items, request) == [0]
    assert voice_continuity_notice("保持原音色", [{"voice_id": "auto"}])
    assert not voice_continuity_notice("保持原音色", [{"voice_id": OLD}])


async def test_auto_voice_unbound_needs_approval_instead_of_implying_continuity(speech_case):
    deps, _, node, target = speech_case
    deps.generation_mode = "auto"
    deps.latest_user_text = "用同一个音色重配一版，朗读原句“" + SCRIPT + "”"
    node.config = {"model": SEED10, "params": {"purpose": "voice", "voice_id": "auto"}}
    await deps.db.commit()
    msg = await generate(SimpleNamespace(deps=deps), [{"target": target, "prompt": SCRIPT, "model": SEED10}])
    item = (await deps.db.scalars(select(TaskItem))).one()
    assert item.result_payload["awaiting_approval"] and "无法确认沿用原音色" in msg
    assert "音色" in deps.approval_plan_note


@pytest.mark.parametrize("with_point", [True, False])
async def test_approximate_edits_require_approval_and_the_same_selection(speech_case, with_point):
    from fastapi import HTTPException

    from app.agents.execution_scope import bind_scope
    from app.models.canvas import CanvasEdge

    deps, run, _, _ = speech_case
    source = CanvasNode(
        id="blue",
        canvas_id="canvas",
        node_type="image",
        status="done",
        title="雾蓝版本",
        output={"active_version": 2, "url": "https://example.com/blue.png", "ratio": "16:9"},
    )
    dest = CanvasNode(id="revision", canvas_id="canvas", node_type="image", title="新稿", status="idle")
    deps.db.add_all([source, dest])
    await deps.db.flush()
    deps.db.add(CanvasEdge(canvas_id="canvas", source_node_id=source.id, target_node_id=dest.id))
    await deps.db.commit()
    deps.generation_mode = "auto"
    deps.latest_user_text = "只把花盆再调浅一点"
    deps.selected_node_ids = [source.id]
    deps.aliases.register_node(source)
    alias = deps.aliases.register_node(dest)
    if with_point:
        deps.spatial_annotations = [{"kind": "point", "node_id": source.id, "point_norm": {"x": 0.2, "y": 0.5}}]
    deps.execution_scope = (deps.latest_user_text, bind_scope(deps.latest_user_text, [source, dest], [source.id]))
    msg = await generate(SimpleNamespace(deps=deps), [{"target": alias, "prompt": "把蓝色花盆调浅，保持原构图"}])
    assert "等待用户审批" in msg and "雾蓝版本" in msg and "近似" in msg
    task = (await deps.db.scalars(select(TaskItem))).one()
    payload = task.result_payload
    ep = payload["ephemeral_inpaint"]
    assert ep["edit_source"]["mode"] == ("point" if with_point else "reference")
    assert ep["edit_source"]["version"] == 2 and ep["source_image_url"] == source.output["url"]
    assert payload["awaiting_approval"] and "近似" in deps.approval_plan_note
    run.status = "waiting_approval"
    task.result_payload = {**payload, "ephemeral_inpaint": {**ep, "point_tags": ["<point>100 900</point>"]}}
    await deps.db.commit()
    with pytest.raises(HTTPException) as error:
        await approve_run_pending_generations(db=deps.db, run=run)
    assert error.value.status_code == 409 and task.status == "pending"
