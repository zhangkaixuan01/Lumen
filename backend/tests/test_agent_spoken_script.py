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
