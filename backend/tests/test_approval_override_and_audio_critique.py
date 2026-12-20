"""Unit & integration tests for Track 3 orchestration upgrades:
1. Modality-aware critique prompt (`_build_generation_critique_question`) — pure audio vs visual/mixed.
2. Approval Card model override tracking, `approval_user_locked_models` persistence, `model_source="user"`,
   and automatic Seed Audio 1.5 director-prompt sanitization when switching to verbatim TTS / voice-clone models.
3. Blackboard `已配置媒体引擎` full Bailian/Volcengine voice-clone visibility.
4. `generation_done` wake notice for user-overridden models (completed & failed) plus `AgentDeps` / `run.state`
   hydration, persistence, and new-user-instruction resets (`turn_audio_voice_dispatches` &
   `approval_user_locked_models`).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.core.config import Settings
from app.core.events import CanvasEvent
from app.models import Base
from app.models.canvas import Canvas, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.orchestration.approvals import approve_run_pending_generations
from app.orchestration.session_runner import (
    _build_configured_media_engines_line,
    _build_generation_critique_question,
    run_canvas_agent_session,
)
from app.providers.registry import get_registry_for_credentials
from app.services.usage_audit import set_audit_session_factory
from app.storage.local import LocalStorageProvider


def _patch_orchestration_runtime(
    monkeypatch: pytest.MonkeyPatch,
    maker: async_sessionmaker[Any],
    published_events: list[CanvasEvent] | None = None,
) -> None:
    async def _fake_pub(_cid: str, ev: CanvasEvent) -> str:
        if published_events is not None:
            published_events.append(ev)
        return "1-0"

    async def _true(*_a: Any, **_kw: Any) -> bool:
        return True

    async def _false(*_a: Any, **_kw: Any) -> bool:
        return False

    async def _empty(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def _fake_load_cp(*_a: Any, **_kw: Any) -> None:
        return None

    async def _fake_save_cp(*_a: Any, **_kw: Any) -> bool:
        return False

    async def _fake_del_cp(*_a: Any, **_kw: Any) -> None:
        return None

    class _FakeArq:
        async def enqueue_job(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(job_id="job-test")

    async def _fake_arq_pool() -> _FakeArq:
        return _FakeArq()

    set_audit_session_factory(maker)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker, raising=False)
    monkeypatch.setattr("app.orchestration.agent_runner.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _fake_pub)
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _fake_arq_pool)
    monkeypatch.setattr("app.orchestration.agent_runner.acquire_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.renew_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.release_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _false)
    monkeypatch.setattr("app.orchestration.agent_runner.get_canvas_presence_entries", _empty)
    monkeypatch.setattr("app.orchestration.session_runner.load_run_messages_checkpoint", _fake_load_cp)
    monkeypatch.setattr("app.orchestration.lease.save_run_messages_checkpoint", _fake_save_cp)
    monkeypatch.setattr("app.orchestration.lease.delete_run_messages_checkpoint", _fake_del_cp)


def test_critique_question_pure_audio_excludes_visual_words_and_checks_prompt_leakage() -> None:
    aliases = AliasRegistry()
    audio_node = CanvasNode(
        id="nod_aud_1",
        canvas_id="cvs_1",
        node_type="audio",
        title="宝宝奶凶台词翻配",
        config={"prompt": "可恶，明天又要上班！"},
    )
    aliases.register_node(audio_node)

    critique = _build_generation_critique_question(
        goal="用参考音频里的宝宝声音配音：可恶，明天又要上班！",
        done_nodes=[audio_node],
        aliases=aliases,
        character_cards=[{"id": "char_1", "name": "萌宝"}],
        explicit_character_ids=["char_1"],
    )

    for forbidden_visual_word in (
        "多指",
        "人脸崩坏",
        "构图",
        "五官",
        "发型",
        "服饰",
        "畸形肢体",
        "景别",
        "画风",
        "水印",
        "穿帮",
    ):
        assert forbidden_visual_word not in critique

    assert "提示词指令" in critique
    assert "参考音频/语气要求/重音落在/无配乐" in critique
    assert "音色、情绪与语速节奏" in critique
    assert "物理声学与首尾静音核查" in critique


def test_critique_question_visual_and_mixed_modalities_preserve_visual_clauses() -> None:
    aliases = AliasRegistry()
    img_node = CanvasNode(
        id="nod_img_1",
        canvas_id="cvs_1",
        node_type="image",
        title="主角定妆照",
        config={"prompt": "@阿狸 站在霓虹街头"},
    )
    vid_node = CanvasNode(
        id="nod_vid_1",
        canvas_id="cvs_1",
        node_type="video",
        title="街头转身镜头",
        config={"prompt": "@阿狸 缓慢转身微笑"},
    )
    aud_node = CanvasNode(
        id="nod_aud_2",
        canvas_id="cvs_1",
        node_type="audio",
        title="角色旁白",
        config={"prompt": "终于等到这一刻了。"},
    )
    aliases.register_node(img_node)
    aliases.register_node(vid_node)
    aliases.register_node(aud_node)

    visual_critique = _build_generation_critique_question(
        goal="生成阿狸街头定妆与动态镜头",
        done_nodes=[img_node, vid_node],
        aliases=aliases,
        character_cards=[{"id": "char_ali", "name": "阿狸"}],
        explicit_character_ids=["char_ali"],
    )
    assert "主体、构图、景别、动作与画风" in visual_critique
    assert "@阿狸" in visual_critique
    assert "五官、发型、服饰" in visual_critique
    assert "畸形肢体、多指、人脸崩坏、乱码/错别字、水印或穿帮" in visual_critique
    assert "4. 视频时间线与音画核查" in visual_critique

    mixed_critique = _build_generation_critique_question(
        goal="生成定妆与配音",
        done_nodes=[img_node, aud_node],
        aliases=aliases,
        character_cards=[],
        explicit_character_ids=[],
    )
    assert "主体、构图、景别、动作与画风" in mixed_critique
    assert "畸形肢体、多指、人脸崩坏" in mixed_critique
    assert "4. 音频节点专项核查" in mixed_critique
    assert "提示词指令" in mixed_critique


def test_blackboard_configured_media_engines_voice_clone_visibility() -> None:
    # 1) Ark + Bailian API key ONLY (no workspace video base_url) + Volcengine Speech with ICL S_ slot
    line_ds_audio_only = _build_configured_media_engines_line(
        Settings(
            volcengine_ark_api_key="ark-k",
            dashscope_api_key="ds-k",
            dashscope_base_url="",
            volcengine_speech_api_key="sp-k",
            volcengine_icl_speaker_id="S_123456",
        )
    )
    assert "火山方舟(Seedream生图/Seedance视频/Seed Audio 1.5配乐音效与分轨翻配)" in line_ds_audio_only
    assert (
        "阿里云百炼语音(高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
        in line_ds_audio_only
    )
    assert "火山语音(ICL 2.0声音复刻已配 S_ 槽位 / Seed Audio 1.0)" in line_ds_audio_only
    assert (
        "阿里云百炼视频(仅 dashscope:happywan / happywan-prime 需配业务空间域名；"
        "Wan 3.0 / Wan 2.2 S2V / 生图 / CosyVoice v3 仅凭百炼 Key 可直接执行)"
        in line_ds_audio_only
    )

    # 2) Full Bailian (API key + workspace base_url) + Volcengine Speech without ICL S_ slot
    line_full_ds = _build_configured_media_engines_line(
        Settings(
            volcengine_ark_api_key="ark-k",
            dashscope_api_key="ds-k",
            dashscope_base_url="https://ws-abc.cn-beijing.maas.aliyuncs.com",
            volcengine_speech_api_key="sp-k",
            volcengine_icl_speaker_id="",
        )
    )
    assert (
        "阿里云百炼(HappyWan/HappyWan Prime 2~45s视频；"
        "高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
        in line_full_ds
    )
    assert "火山语音(Seed Audio 1.0；ICL 2.0复刻需配 S_ 槽位)" in line_full_ds
    assert "未配置不可直接执行" not in line_full_ds


@pytest.mark.asyncio
async def test_approve_model_override_locks_model_and_sanitizes_seed_audio_director_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approve_ov.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    events: list[CanvasEvent] = []
    _patch_orchestration_runtime(monkeypatch, maker, events)

    director_prompt = (
        "参考 @音频1 中宝宝原本的童声音色，以奶凶的语气说：“可恶，明天又要上班！” "
        "重音落在“可恶”；无配乐"
    )
    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_ap", title="审批切换音色测试", settings={})
            aud_node = CanvasNode(
                id="nod_aud_ov",
                canvas_id=cvs.id,
                node_type="audio",
                title="宝宝台词配音",
                status="needs_review",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "model_source": "auto",
                    "prompt": director_prompt,
                    "params": {"purpose": "voice"},
                },
            )
            run = AgentRun(
                id="run_ap_ov",
                canvas_id=cvs.id,
                goal="复刻宝宝声音配音",
                status="waiting_approval",
                state={"waiting_approval_task_ids": ["tsk_aud_ov"]},
            )
            task = TaskItem(
                id="tsk_aud_ov",
                canvas_id=cvs.id,
                run_id=run.id,
                title="宝宝台词配音",
                instruction=director_prompt,
                assigned_agent="audio_agent",
                target_node_id=aud_node.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": director_prompt,
                    "estimated_cny": 0.05,
                },
            )
            db.add_all([cvs, aud_node, run, task])
            await db.commit()

            approved_ids = await approve_run_pending_generations(
                db=db,
                run=run,
                task_models={task.id: "dashscope:cosyvoice-v3-flash"},
            )
            assert approved_ids == [task.id]

            await db.refresh(task)
            await db.refresh(aud_node)
            await db.refresh(run)

            pl = dict(task.result_payload or {})
            assert pl["model_spec"] == "dashscope:cosyvoice-v3-flash"
            assert pl["user_overrode_model"] == "dashscope:cosyvoice-v3-flash"
            assert pl["previous_model_spec"] == "volcengine:doubao-seed-audio-1-5-261128"
            assert pl["prompt"] == "可恶，明天又要上班！"
            assert task.instruction == "可恶，明天又要上班！"

            ncfg = dict(aud_node.config or {})
            assert ncfg["model"] == "dashscope:cosyvoice-v3-flash"
            assert ncfg["model_source"] == "user"
            assert ncfg["prompt"] == "可恶，明天又要上班！"

            locked_map = (run.state or {}).get("approval_user_locked_models") or {}
            assert locked_map == {aud_node.id: "dashscope:cosyvoice-v3-flash"}

            patch_events = [e for e in events if e.type == "canvas.patch"]
            assert len(patch_events) == 1
            patched_nodes = patch_events[0].data["nodes"]
            assert len(patched_nodes) == 1
            assert patched_nodes[0]["id"] == aud_node.id
            assert patched_nodes[0]["config"]["prompt"] == "可恶，明天又要上班！"
            assert patched_nodes[0]["config"]["model"] == "dashscope:cosyvoice-v3-flash"
            assert patched_nodes[0]["config"]["model_source"] == "user"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_approve_same_model_is_noop_for_override_and_preserves_normal_quoted_speech(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approve_same.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    _patch_orchestration_runtime(monkeypatch, maker)

    normal_quoted_script = "大家今天别再叫我“咕咕嘎嘎”了！"
    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_ap2", title="同模型与普通引号台词测试", settings={})
            nd_same = CanvasNode(
                id="nod_aud_same",
                canvas_id=cvs.id,
                node_type="audio",
                title="原模型不变",
                status="needs_review",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "model_source": "auto",
                    "prompt": "清脆门铃叮咚音效",
                },
            )
            nd_normal_quotes = CanvasNode(
                id="nod_aud_quote",
                canvas_id=cvs.id,
                node_type="audio",
                title="普通带引号台词",
                status="needs_review",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "model_source": "agent",
                    "prompt": normal_quoted_script,
                },
            )
            run = AgentRun(
                id="run_ap_same",
                canvas_id=cvs.id,
                goal="测试同模型与普通引号",
                status="waiting_approval",
                state={"waiting_approval_task_ids": ["tsk_same", "tsk_quote"]},
            )
            t_same = TaskItem(
                id="tsk_same",
                canvas_id=cvs.id,
                run_id=run.id,
                title="原模型不变",
                instruction="清脆门铃叮咚音效",
                assigned_agent="audio_agent",
                target_node_id=nd_same.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "estimated_cny": 0.02,
                },
            )
            t_quote = TaskItem(
                id="tsk_quote",
                canvas_id=cvs.id,
                run_id=run.id,
                title="普通带引号台词",
                instruction=normal_quoted_script,
                assigned_agent="audio_agent",
                target_node_id=nd_normal_quotes.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": normal_quoted_script,
                    "estimated_cny": 0.02,
                },
            )
            db.add_all([cvs, nd_same, nd_normal_quotes, run, t_same, t_quote])
            await db.commit()

            approved = await approve_run_pending_generations(
                db=db,
                run=run,
                task_models={
                    t_same.id: "doubao-seed-audio-1-5-261128",  # shorthand of same model
                    t_quote.id: "volcengine:seed-audio-1.0",  # switched to verbatim TTS 1.0
                },
            )
            assert approved == [t_same.id, t_quote.id]
            await db.refresh(t_same)
            await db.refresh(t_quote)
            await db.refresh(nd_same)
            await db.refresh(nd_normal_quotes)
            await db.refresh(run)

            # Unchanged model must NOT be flagged as user override or locked
            assert "user_overrode_model" not in (t_same.result_payload or {})
            assert (nd_same.config or {}).get("model_source") == "auto"

            # Switched model is locked, while normal quoted speech is preserved verbatim
            assert (t_quote.result_payload or {}).get("user_overrode_model") == (
                "volcengine:seed-audio-1.0"
            )
            assert (nd_normal_quotes.config or {}).get("model_source") == "user"
            assert (nd_normal_quotes.config or {}).get("prompt") == normal_quoted_script
            assert (t_quote.result_payload or {}).get("prompt") == normal_quoted_script
            assert (run.state or {}).get("approval_user_locked_models") == {
                nd_normal_quotes.id: "volcengine:seed-audio-1.0"
            }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_generation_done_wake_notice_state_persistence_and_new_turn_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wake_ov.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    _patch_orchestration_runtime(monkeypatch, maker)

    captured_critique: list[str] = []

    async def _fake_perceive(**kwargs: Any) -> Any:
        q = str(kwargs.get("question") or "")
        if q:
            captured_critique.append(q)
        return SimpleNamespace(context_block="[模拟音频审听：台词清晰准确]", binary_images=[])

    monkeypatch.setattr(
        "app.orchestration.session_runner._call_perceive_media_nodes", _fake_perceive
    )

    seen_prompts: list[str] = []
    seen_deps_snapshots: list[dict[str, Any]] = []

    def _model_fn(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        last = messages[-1]
        joined = "\n".join(
            str(getattr(p, "content", ""))
            for p in getattr(last, "parts", [])
            if hasattr(p, "content")
        )
        seen_prompts.append(joined)
        return ModelResponse(parts=[TextPart(content="已完成配音质检，遵循您选择的百炼复刻模型。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(
        deepseek_api_key="sk-test",
        ark_api_key="ark-test",
        dashscope_api_key="ds-audio-only-key",
    )

    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_wk", title="唤醒通知测试", settings={})
            thd = Thread(id="thd_wk", canvas_id=cvs.id, role="reception_desk", title="总台")
            db.add_all([cvs, thd])
            await db.flush()
            db.add(Message(thread_id=thd.id, sender_role="user", content="给宝宝配音"))

            aud_done = CanvasNode(
                id="nod_aud_done",
                canvas_id=cvs.id,
                node_type="audio",
                title="宝宝配音A",
                status="done",
                version=2,
                config={
                    "model": "dashscope:cosyvoice-v3-flash",
                    "model_source": "user",
                    "prompt": "可恶，明天又要上班！",
                },
                output={
                    "url": "http://testserver/static/a.mp3",
                    "duration": 2.45,
                    "model_id": "dashscope:cosyvoice-v3-flash",
                },
            )
            aud_fail = CanvasNode(
                id="nod_aud_fail",
                canvas_id=cvs.id,
                node_type="audio",
                title="宝宝配音B",
                status="error",
                version=1,
                config={
                    "model": "volcengine:seed-icl-2.0",
                    "model_source": "user",
                    "prompt": "今天不想起床！",
                },
            )
            t_done = TaskItem(
                id="tsk_done_ov",
                canvas_id=cvs.id,
                run_id="run_wk_1",
                title="宝宝配音A",
                instruction="可恶，明天又要上班！",
                assigned_agent="audio_agent",
                target_node_id=aud_done.id,
                status="completed",
                result_payload={
                    "model_spec": "dashscope:cosyvoice-v3-flash",
                    "user_overrode_model": "dashscope:cosyvoice-v3-flash",
                    "previous_model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                },
            )
            t_fail = TaskItem(
                id="tsk_fail_ov",
                canvas_id=cvs.id,
                run_id="run_wk_1",
                title="宝宝配音B",
                instruction="今天不想起床！",
                assigned_agent="audio_agent",
                target_node_id=aud_fail.id,
                status="failed",
                error_message="未配置 S_ 复刻音色槽位",
                result_payload={
                    "model_spec": "volcengine:seed-icl-2.0",
                    "user_overrode_model": "volcengine:seed-icl-2.0",
                    "previous_model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                },
            )
            prior_messages_json = ModelMessagesTypeAdapter.dump_json(
                [
                    ModelRequest(parts=[UserPromptPart(content="给宝宝配音")]),
                    ModelResponse(parts=[TextPart(content="正在准备宝宝配音任务。")]),
                ]
            ).decode("utf-8")
            run = AgentRun(
                id="run_wk_1",
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="给宝宝配音",
                status="running",
                state={
                    "run_config": {"model": "deepseek-flash", "thinking_effort": "none"},
                    "messages_json": prior_messages_json,
                    "active_generation_task_ids": [t_done.id, t_fail.id],
                    "turn_audio_voice_dispatches": 1,
                    "approval_user_locked_models": {
                        aud_done.id: "dashscope:cosyvoice-v3-flash",
                        aud_fail.id: "volcengine:seed-icl-2.0",
                    },
                },
            )
            db.add_all([aud_done, aud_fail, run, t_done, t_fail])
            await db.commit()

            # 1) `generation_done` WITHOUT user steer preserves locked models & audio dispatch count,
            #    emits model-override wake notice on both completed & failed items, and uses pure-audio critique.
            res_gd = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="generation_done",
            )
            assert res_gd["status"] == "completed"
            await db.refresh(run)
            st_after_gd = dict(run.state or {})
            seen_deps_snapshots.append(st_after_gd)

            assert st_after_gd.get("turn_audio_voice_dispatches") == 1
            assert st_after_gd.get("approval_user_locked_models") == {
                aud_done.id: "dashscope:cosyvoice-v3-flash",
                aud_fail.id: "volcengine:seed-icl-2.0",
            }

            gd_prompt = seen_prompts[-1]
            assert "模型 dashscope:cosyvoice-v3-flash" in gd_prompt
            assert (
                "【⚠️ 用户在审批卡手动将模型由 volcengine:doubao-seed-audio-1-5-261128 "
                "切换为 dashscope:cosyvoice-v3-flash，请严格尊重用户选择，本轮严禁擅自改回原模型】"
                in gd_prompt
            )
            assert (
                "未配置 S_ 复刻音色槽位 【⚠️ 用户在审批卡手动将模型由 "
                "volcengine:doubao-seed-audio-1-5-261128 切换为 volcengine:seed-icl-2.0，"
                "请严格尊重用户选择，本轮严禁擅自改回原模型】"
                in gd_prompt
            )
            assert len(captured_critique) == 1
            assert "提示词指令" in captured_critique[0]
            assert "多指" not in captured_critique[0]

            # 2) `user_steer` (new user instruction) resets both `approval_user_locked_models`
            #    and `turn_audio_voice_dispatches`!
            run.status = "running"
            st_for_steer = dict(run.state or {})
            st_for_steer["messages_json"] = prior_messages_json
            st_for_steer["queued_steers"] = [{"content": "现在换回 Seed Audio 1.5 加一点背景音乐"}]
            run.state = st_for_steer
            await db.commit()

            res_steer = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="user_steer",
            )
            assert res_steer["status"] == "completed"
            await db.refresh(run)
            st_after_steer = dict(run.state or {})
            assert st_after_steer.get("approval_user_locked_models") == {}
            assert st_after_steer.get("turn_audio_voice_dispatches") == 0

            # 3) `generation_done` WITH queued `steer_txts` also resets locks & dispatch counter!
            run.status = "running"
            run.state = {
                **dict(run.state or {}),
                "messages_json": prior_messages_json,
                "active_generation_task_ids": [t_done.id],
                "turn_audio_voice_dispatches": 1,
                "approval_user_locked_models": {aud_done.id: "dashscope:cosyvoice-v3-flash"},
                "queued_steers": [{"content": "顺便再加一段欢快BGM"}],
            }
            await db.commit()

            res_gd_steer = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="generation_done",
            )
            assert res_gd_steer["status"] == "completed"
            await db.refresh(run)
            st_after_gd_steer = dict(run.state or {})
            assert st_after_gd_steer.get("approval_user_locked_models") == {}
            assert st_after_gd_steer.get("turn_audio_voice_dispatches") == 0

            # 4) Initial turn (`resume_reason=None`) renders Blackboard Bailian voice-clone engine line
            #    and clears any pre-populated lock/dispatch state.
            run_init = AgentRun(
                id="run_wk_init",
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="测试初始轮黑板媒体引擎展示",
                status="planning",
                state={
                    "run_config": {"model": "deepseek-flash", "thinking_effort": "none"},
                    "turn_audio_voice_dispatches": 2,
                    "approval_user_locked_models": {aud_done.id: "dashscope:cosyvoice-v3-flash"},
                },
            )
            db.add(run_init)
            await db.commit()

            res_init = await run_canvas_agent_session(
                db=db,
                run=run_init,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason=None,
            )
            assert res_init["status"] == "completed"
            await db.refresh(run_init)
            st_after_init = dict(run_init.state or {})
            assert st_after_init.get("approval_user_locked_models") == {}
            assert st_after_init.get("turn_audio_voice_dispatches") == 0
            init_prompt = seen_prompts[-1]
            assert (
                "阿里云百炼语音(高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
                in init_prompt
            )
            assert "Wan 3.0 / Wan 2.2 S2V / 生图 / CosyVoice v3 仅凭百炼 Key 可直接执行" in init_prompt
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_browser_pre_mutated_node_and_task_models_none_override_lock_pricing_and_wake_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify browser PUT /nodes/{id} pre-mutation before POST /approve AND task_models=None node-card edits."""
    from app.agents.deps import AgentDeps
    from app.core.pricing import estimate_generation_cost_cny
    from app.orchestration.lease import _persist_run_state

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'browser_pre_mut.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    events: list[CanvasEvent] = []
    _patch_orchestration_runtime(monkeypatch, maker, events)

    async def _fake_perceive(**_kwargs: Any) -> Any:
        return SimpleNamespace(context_block="[模拟音频审听通过]", binary_images=[])

    monkeypatch.setattr(
        "app.orchestration.session_runner._call_perceive_media_nodes", _fake_perceive
    )

    seen_prompts: list[str] = []

    def _model_fn(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        last = messages[-1]
        joined = "\n".join(
            str(getattr(p, "content", ""))
            for p in getattr(last, "parts", [])
            if hasattr(p, "content")
        )
        seen_prompts.append(joined)
        return ModelResponse(parts=[TextPart(content="已确认您切换的音色复刻引擎。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(
        deepseek_api_key="sk-test",
        ark_api_key="ark-test",
        dashscope_api_key="ds-test",
    )

    long_spoken_line = "明天早上九点所有人取消打卡上班，睡到自然醒再来公司领下午茶！" * 16
    director_prompt_1 = (
        f"参考 @音频1 中宝宝原本的童声音色，以欢呼雀跃的语气说：“{long_spoken_line}” "
        "重音落在“取消打卡”；无配乐"
    )
    director_prompt_2 = (
        "参考 @音频1 中主持人的沉稳音色，以新闻播报语气说：“欢迎收看今晚的特别节目！” 无配乐"
    )

    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_b_pre", title="浏览器先PUT节点再POST审批", settings={})
            thd = Thread(id="thd_b_pre", canvas_id=cvs.id, role="reception_desk", title="总台")
            db.add_all([cvs, thd])
            await db.flush()
            db.add(Message(thread_id=thd.id, sender_role="user", content="生成两段配音"))

            # Node 1 simulates `ApprovalCards.tsx` having ALREADY executed `PUT /nodes/{id}`
            # (mutating `config.model` to `dashscope:cosyvoice-v3-flash` while `model_source` was `"auto"`),
            # whereas `TaskItem.result_payload["model_spec"]` still holds Agent's scheduled Seed Audio 1.5!
            nd_browser = CanvasNode(
                id="nod_browser_ov",
                canvas_id=cvs.id,
                node_type="audio",
                title="浏览器下拉改模配音",
                status="needs_review",
                config={
                    "model": "dashscope:cosyvoice-v3-flash",
                    "model_source": "auto",
                    "prompt": long_spoken_line,
                    "params": {"purpose": "voice"},
                },
            )
            # Node 2 simulates user editing `nd.config["model"]` directly on the Node Card
            # and clicking Approve with `task_models` NOT containing `tsk_card_edit` (`task_models=None` fallback)
            nd_card_edit = CanvasNode(
                id="nod_card_ov",
                canvas_id=cvs.id,
                node_type="audio",
                title="节点卡直改模型配音",
                status="needs_review",
                config={
                    "model": "deepseek-tts",
                    "model_source": "auto",
                    "prompt": director_prompt_2,
                    "params": {"purpose": "voice"},
                },
            )
            prior_messages_json = ModelMessagesTypeAdapter.dump_json(
                [
                    ModelRequest(parts=[UserPromptPart(content="生成两段配音")]),
                    ModelResponse(parts=[TextPart(content="已备好两段配音任务。")]),
                ]
            ).decode("utf-8")
            run = AgentRun(
                id="run_b_pre",
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="生成两段配音",
                status="waiting_approval",
                state={
                    "run_config": {"model": "deepseek-flash", "thinking_effort": "none"},
                    "messages_json": prior_messages_json,
                    "waiting_approval_task_ids": ["tsk_browser_ov", "tsk_card_ov"],
                },
            )
            t_browser = TaskItem(
                id="tsk_browser_ov",
                canvas_id=cvs.id,
                run_id=run.id,
                title="浏览器下拉改模配音",
                instruction=director_prompt_1,
                assigned_agent="audio_agent",
                target_node_id=nd_browser.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": director_prompt_1,
                    "params": {"purpose": "voice"},
                    "estimated_cny": 0.50,
                },
            )
            t_card = TaskItem(
                id="tsk_card_ov",
                canvas_id=cvs.id,
                run_id=run.id,
                title="节点卡直改模型配音",
                instruction=director_prompt_2,
                assigned_agent="audio_agent",
                target_node_id=nd_card_edit.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": director_prompt_2,
                    "params": {"purpose": "voice"},
                    "estimated_cny": 0.50,
                },
            )
            db.add_all([nd_browser, nd_card_edit, run, t_browser, t_card])
            await db.commit()

            # Native `lease._persist_run_state` persists both `turn_audio_voice_dispatches` & `approval_user_locked_models`
            deps_cp = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=models,
                storage=storage,
                run_id=run.id,
                turn_audio_voice_dispatches=1,
                approval_user_locked_models={"nod_existing_lock": "volcengine:seed-icl-2.0"},
            )
            ok_cp, persisted_st = await _persist_run_state(
                run.id,
                deps_cp,
                new_status="waiting_approval",
                extra_state={"messages_json": prior_messages_json},
            )
            assert ok_cp is True
            assert persisted_st["turn_audio_voice_dispatches"] == 1
            assert persisted_st["approval_user_locked_models"] == {
                "nod_existing_lock": "volcengine:seed-icl-2.0"
            }

            await db.refresh(run)
            approved = await approve_run_pending_generations(
                db=db,
                run=run,
                task_models={t_browser.id: "dashscope:cosyvoice-v3-flash"},
            )
            assert approved == [t_browser.id, t_card.id]

            await db.refresh(t_browser)
            await db.refresh(t_card)
            await db.refresh(nd_browser)
            await db.refresh(nd_card_edit)
            await db.refresh(run)

            # 1) Browser pre-mutated node STILL records override against TaskItem baseline `model_spec`!
            pl_b = dict(t_browser.result_payload or {})
            assert pl_b["model_spec"] == "dashscope:cosyvoice-v3-flash"
            assert pl_b["user_overrode_model"] == "dashscope:cosyvoice-v3-flash"
            assert pl_b["previous_model_spec"] == "volcengine:doubao-seed-audio-1-5-261128"
            assert pl_b["prompt"] == long_spoken_line
            assert t_browser.instruction == long_spoken_line
            assert (nd_browser.config or {}).get("model_source") == "user"
            expected_vc_est, _ = estimate_generation_cost_cny(
                "audio",
                "dashscope:cosyvoice-v3-flash",
                {"purpose": "voice", "prompt": long_spoken_line},
            )
            default_150_est, _ = estimate_generation_cost_cny(
                "audio",
                "dashscope:cosyvoice-v3-flash",
                {"purpose": "voice"},
            )
            assert expected_vc_est > default_150_est
            assert pl_b["estimated_cny"] == expected_vc_est
            assert "prompt" not in (pl_b.get("params") or {})

            # 2) Node-card direct edit (not in `task_models`) ALSO records override, lock, `model_source="user"`,
            #    and sanitizes verbatim TTS prompt for `deepseek:deepseek-tts`!
            pl_c = dict(t_card.result_payload or {})
            assert pl_c["model_spec"] == "deepseek:deepseek-tts"
            assert pl_c["user_overrode_model"] == "deepseek:deepseek-tts"
            assert pl_c["previous_model_spec"] == "volcengine:doubao-seed-audio-1-5-261128"
            assert pl_c["prompt"] == "欢迎收看今晚的特别节目！"
            assert t_card.instruction == "欢迎收看今晚的特别节目！"
            assert (nd_card_edit.config or {}).get("model") == "deepseek:deepseek-tts"
            assert (nd_card_edit.config or {}).get("model_source") == "user"
            assert (nd_card_edit.config or {}).get("prompt") == "欢迎收看今晚的特别节目！"

            locked_map = (run.state or {}).get("approval_user_locked_models") or {}
            assert locked_map[nd_browser.id] == "dashscope:cosyvoice-v3-flash"
            assert locked_map[nd_card_edit.id] == "deepseek:deepseek-tts"

            # 3) Simulate generation completion -> verify wake notice appears in `generation_done` prompt!
            nd_browser.status = "done"
            nd_browser.output = {
                "url": "http://testserver/static/b1.mp3",
                "duration": 18.0,
                "model_id": "dashscope:cosyvoice-v3-flash",
            }
            t_browser.status = "completed"
            nd_card_edit.status = "done"
            nd_card_edit.output = {
                "url": "http://testserver/static/b2.mp3",
                "duration": 3.5,
                "model_id": "deepseek:deepseek-tts",
            }
            t_card.status = "completed"
            run.status = "running"
            await db.commit()

            res_wake = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="generation_done",
            )
            assert res_wake["status"] == "completed"
            wake_prompt = seen_prompts[-1]
            assert (
                "【⚠️ 用户在审批卡手动将模型由 volcengine:doubao-seed-audio-1-5-261128 "
                "切换为 dashscope:cosyvoice-v3-flash，请严格尊重用户选择，本轮严禁擅自改回原模型】"
                in wake_prompt
            )
            assert (
                "【⚠️ 用户在审批卡手动将模型由 volcengine:doubao-seed-audio-1-5-261128 "
                "切换为 deepseek:deepseek-tts，请严格尊重用户选择，本轮严禁擅自改回原模型】"
                in wake_prompt
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_approve_seed_audio_1_0_music_and_sfx_preserves_prompt_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approving `volcengine:seed-audio-1.0` with `purpose='music'` or `'sfx'` must NEVER strip prompts."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approve_music_10.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    _patch_orchestration_runtime(monkeypatch, maker)

    epic_music_prompt = "参考原片氛围与节奏，演绎“破晓出征”史诗管弦乐"
    director_framed_music_prompt = (
        "参考 @音频1 原片音色与鼓点，以激昂恢弘的情绪说：“破晓出征”史诗管弦乐交响；无配乐"
    )
    sfx_prompt = "参考 @视频1 动作节奏，生成“利剑出鞘”金属破空音效"

    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_m10", title="Seed Audio 1.0 配乐提示词保护测试", settings={})
            nd_music_1 = CanvasNode(
                id="nod_m10_1",
                canvas_id=cvs.id,
                node_type="audio",
                title="史诗配乐1",
                status="needs_review",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "model_source": "auto",
                    "prompt": epic_music_prompt,
                    "params": {"purpose": "music", "audio_task_type": "generate"},
                },
            )
            nd_music_2 = CanvasNode(
                id="nod_m10_2",
                canvas_id=cvs.id,
                node_type="audio",
                title="史诗配乐2",
                status="needs_review",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "model_source": "auto",
                    "prompt": director_framed_music_prompt,
                    "params": {"purpose": "music", "audio_task_type": "generate"},
                },
            )
            nd_sfx = CanvasNode(
                id="nod_sfx10",
                canvas_id=cvs.id,
                node_type="audio",
                title="金属音效",
                status="needs_review",
                config={
                    "model": "volcengine:seed-audio-1.0",
                    "model_source": "user",
                    "prompt": sfx_prompt,
                    "params": {"purpose": "sfx"},
                },
            )
            run = AgentRun(
                id="run_m10",
                canvas_id=cvs.id,
                goal="生成史诗管弦乐与音效",
                status="waiting_approval",
                state={"waiting_approval_task_ids": ["tsk_m10_1", "tsk_m10_2", "tsk_sfx10"]},
            )
            t1 = TaskItem(
                id="tsk_m10_1",
                canvas_id=cvs.id,
                run_id=run.id,
                title="史诗配乐1",
                instruction=epic_music_prompt,
                assigned_agent="audio_agent",
                target_node_id=nd_music_1.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": epic_music_prompt,
                    "params": {"purpose": "music", "audio_task_type": "generate"},
                    "estimated_cny": 0.50,
                },
            )
            t2 = TaskItem(
                id="tsk_m10_2",
                canvas_id=cvs.id,
                run_id=run.id,
                title="史诗配乐2",
                instruction=director_framed_music_prompt,
                assigned_agent="audio_agent",
                target_node_id=nd_music_2.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": director_framed_music_prompt,
                    "params": {"purpose": "music", "audio_task_type": "generate"},
                    "estimated_cny": 0.50,
                },
            )
            t3 = TaskItem(
                id="tsk_sfx10",
                canvas_id=cvs.id,
                run_id=run.id,
                title="金属音效",
                instruction=sfx_prompt,
                assigned_agent="audio_agent",
                target_node_id=nd_sfx.id,
                status="pending",
                result_payload={
                    "awaiting_approval": True,
                    "modality": "audio",
                    "model_spec": "volcengine:doubao-seed-audio-1-5-261128",
                    "prompt": sfx_prompt,
                    "params": {"purpose": "sfx"},
                    "estimated_cny": 0.50,
                },
            )
            db.add_all([cvs, nd_music_1, nd_music_2, nd_sfx, run, t1, t2, t3])
            await db.commit()

            approved = await approve_run_pending_generations(
                db=db,
                run=run,
                task_models={
                    t1.id: "volcengine:seed-audio-1.0",
                    t2.id: "volcengine:seed-audio-1.0",
                    # t3 omitted from task_models to also test task_models=None fallback on purpose="sfx"!
                },
            )
            assert approved == [t1.id, t2.id, t3.id]

            for task_obj, nd_obj, orig_p in (
                (t1, nd_music_1, epic_music_prompt),
                (t2, nd_music_2, director_framed_music_prompt),
                (t3, nd_sfx, sfx_prompt),
            ):
                await db.refresh(task_obj)
                await db.refresh(nd_obj)
                assert (nd_obj.config or {}).get("prompt") == orig_p
                assert task_obj.instruction == orig_p
                assert (task_obj.result_payload or {}).get("prompt") == orig_p
                assert (task_obj.result_payload or {}).get("user_overrode_model") == (
                    "volcengine:seed-audio-1.0"
                )
    finally:
        await engine.dispose()


def _make_test_sine_wav(duration_sec: float = 4.0, sample_rate: int = 24000) -> bytes:
    import io
    import math
    import struct
    import wave

    nframes = int(round(duration_sec * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(nframes):
            val = int(12000 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate)))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_direct_runner_cosyvoice_auto_backfills_character_card_voice_clone_and_sse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Track B3 (2): Voice-clone synthesis auto-backfills `voice_clone_id`, `voice_model_spec`,
    and `voice_reference_audio_url` onto `@咕咕嘎嘎宝宝` in `canvas.settings["character_cards"]`
    (and only backfills when unambiguous).
    """
    from app.agents.character_cards import sanitize_character_cards
    from app.models.canvas import CanvasEdge
    from app.models.user import User
    from app.orchestration.direct_runner import execute_node_directly
    from app.providers.base import AudioGenerationRequest, MediaGenerationResult
    from app.providers.dashscope.audio import COSYVOICE_V3_FLASH_MODEL_ID, DashScopeAudioProvider
    from app.providers.registry import ModelRegistry

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vc_backfill.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(maker)

    published_events: list[CanvasEvent] = []

    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "lock-tok"

    async def _fake_unlock(*_a: Any, **_kw: Any) -> bool:
        return True

    async def _fake_pub(_cid: str, ev: CanvasEvent) -> str:
        published_events.append(ev)
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    sample_wav = _make_test_sine_wav(4.0)
    synth_wav = _make_test_sine_wav(1.6)

    async def _fake_enroll_cosyvoice(
        self: DashScopeAudioProvider,
        wav_bytes: bytes,
        prefix: str,
        *,
        target_model: str = COSYVOICE_V3_FLASH_MODEL_ID,
        audio_url: str | None = None,
    ) -> dict[str, Any]:
        return {
            "voice_id": "cosyvoice-v3-flash-baby-001",
            "request_id": "req_cv_enroll_1",
            "target_model": target_model,
        }

    async def _fake_ds_generate(
        self: DashScopeAudioProvider,
        req: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        return MediaGenerationResult(
            provider="dashscope",
            model_id=req.model_id,
            media_bytes=synth_wav,
            mime_type="audio/wav",
            metadata={"duration": 1.6, "usage": {"characters": len(req.text)}},
        )

    monkeypatch.setattr(DashScopeAudioProvider, "enroll_cosyvoice", _fake_enroll_cosyvoice)
    monkeypatch.setattr(DashScopeAudioProvider, "generate_audio", _fake_ds_generate)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    reg = ModelRegistry(Settings(dashscope_api_key="sk-ds-baby"))

    try:
        async with maker() as db:
            user = User(id="usr_b3_vc", username="b3vc", nickname="B3", password_hash="x")
            db.add(user)
            await db.flush()

            ref_key = storage.build_object_key(
                category="canvas/cvs_b3_baby",
                filename="baby_ref.wav",
                content_type="audio/wav",
            )
            stored_ref = await storage.put_bytes(
                sample_wav, object_key=ref_key, content_type="audio/wav"
            )

            cvs = Canvas(
                id="cvs_b3_baby",
                user_id=user.id,
                title="咕咕嘎嘎宝宝配音画布",
                settings={
                    "character_cards": sanitize_character_cards(
                        [
                            {
                                "id": "chr_gugubaby",
                                "name": "咕咕嘎嘎宝宝",
                                "description": "圆脸大眼萌宝",
                                "voice_clone_id": None,
                            }
                        ]
                    )
                },
            )
            ref_node = CanvasNode(
                id="nod_baby_ref",
                canvas_id=cvs.id,
                node_type="audio",
                title="宝宝原声采样",
                status="done",
                config={},
                output={"url": stored_ref.public_url, "object_key": stored_ref.object_key},
            )
            aud_node = CanvasNode(
                id="nod_baby_tts",
                canvas_id=cvs.id,
                node_type="audio",
                title="宝宝新台词配音",
                status="idle",
                config={"model": "dashscope:cosyvoice-v3-flash", "params": {}},
                output={},
            )
            edge = CanvasEdge(
                id="edg_baby_ref_tts",
                canvas_id=cvs.id,
                source_node_id=ref_node.id,
                target_node_id=aud_node.id,
            )
            db.add_all([cvs, ref_node, aud_node, edge])
            await db.commit()

            # Verbatim TTS prompt does not even need `@咕咕嘎嘎宝宝` when sole character card has voice_clone_id=None!
            out = await execute_node_directly(
                db=db,
                node=aud_node,
                prompt="可恶，明天又要上班！",
                models=reg,
                storage=storage,
                model_spec="dashscope:cosyvoice-v3-flash",
                params={},
                requester_user_id=user.id,
            )
            vcl_id = str(out.get("voice_clone_id") or "")
            assert vcl_id.startswith("vcl_")

            await db.refresh(cvs)
            cards_after = list((cvs.settings or {}).get("character_cards") or [])
            assert len(cards_after) == 1
            baby_card = cards_after[0]
            assert baby_card["name"] == "咕咕嘎嘎宝宝"
            assert baby_card["voice_clone_id"] == vcl_id
            assert baby_card["voice_model_spec"] == "dashscope:cosyvoice-v3-flash"
            assert baby_card["voice_reference_audio_url"] == stored_ref.public_url

            card_sse_events = [
                e for e in published_events if e.type == "canvas.character_cards.updated"
            ]
            assert len(card_sse_events) == 1
            assert card_sse_events[0].data["scope"] == "canvas"
            assert card_sse_events[0].data["items"][0]["voice_clone_id"] == vcl_id
            assert (
                card_sse_events[0].data["items"][0]["voice_model_spec"]
                == "dashscope:cosyvoice-v3-flash"
            )
            assert (
                card_sse_events[0].data["items"][0]["voice_reference_audio_url"]
                == stored_ref.public_url
            )

            # Ambiguity check: 2 cards without `voice_clone_id` on a canvas -> unattributed synthesis skips backfill,
            # while explicit `@角色乙` mention backfills ONLY `@角色乙`.
            published_events.clear()
            cvs_multi = Canvas(
                id="cvs_b3_multi",
                user_id=user.id,
                title="双角色歧义防护画布",
                settings={
                    "character_cards": sanitize_character_cards(
                        [
                            {"id": "chr_a", "name": "角色甲", "voice_clone_id": None},
                            {"id": "chr_b", "name": "角色乙", "voice_clone_id": None},
                        ]
                    )
                },
            )
            ref_key_2 = storage.build_object_key(
                category="canvas/cvs_b3_multi",
                filename="multi_ref.wav",
                content_type="audio/wav",
            )
            stored_ref_2 = await storage.put_bytes(
                _make_test_sine_wav(4.5), object_key=ref_key_2, content_type="audio/wav"
            )
            nd_multi = CanvasNode(
                id="nod_multi_tts",
                canvas_id=cvs_multi.id,
                node_type="audio",
                title="未指定角色配音",
                status="idle",
                config={"model": "dashscope:cosyvoice-v3-flash", "params": {}},
                output={},
            )
            db.add_all([cvs_multi, nd_multi])
            await db.commit()

            out_multi_1 = await execute_node_directly(
                db=db,
                node=nd_multi,
                prompt="大家好呀！",
                models=reg,
                storage=storage,
                model_spec="dashscope:cosyvoice-v3-flash",
                params={"reference_audios": [stored_ref_2.public_url]},
                requester_user_id=user.id,
            )
            vcl_id_2 = str(out_multi_1.get("voice_clone_id") or "")
            assert vcl_id_2.startswith("vcl_") and vcl_id_2 != vcl_id
            await db.refresh(cvs_multi)
            multi_cards_1 = list((cvs_multi.settings or {}).get("character_cards") or [])
            assert multi_cards_1[0]["voice_clone_id"] is None
            assert multi_cards_1[1]["voice_clone_id"] is None
            assert not [
                e for e in published_events if e.type == "canvas.character_cards.updated"
            ]

            await execute_node_directly(
                db=db,
                node=nd_multi,
                prompt="@角色乙 大家好呀！",
                models=reg,
                storage=storage,
                model_spec="dashscope:cosyvoice-v3-flash",
                params={"reference_audios": [stored_ref_2.public_url]},
                requester_user_id=user.id,
            )
            await db.refresh(cvs_multi)
            multi_cards_2 = list((cvs_multi.settings or {}).get("character_cards") or [])
            assert multi_cards_2[0]["voice_clone_id"] is None
            assert multi_cards_2[1]["voice_clone_id"] == vcl_id_2
            assert multi_cards_2[1]["voice_model_spec"] == "dashscope:cosyvoice-v3-flash"
            assert multi_cards_2[1]["voice_reference_audio_url"] == stored_ref_2.public_url
    finally:
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_focused_node_ids_plumbing_separate_from_selected_node_ids_and_hydrated_on_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Track B3 (1): `TriggerRunRequest` accepts `focused_node_ids` separately from `selected_node_ids`
    without polluting `Message` explicit `selected_node_ids`, and `session_runner` hydrates
    `deps.focused_node_ids` (and `err_deps.focused_node_ids`).
    """
    import app.orchestration.lease as lease_mod
    from app.agents.deps import AgentDeps
    from app.api.v1.runs import TriggerRunRequest, start_reception_run
    from app.core.user_credentials import apply_user_credentials_patch
    from app.models.user import User

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'focused_ids.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    _patch_orchestration_runtime(monkeypatch, maker)

    class _FakeArqRuns:
        async def enqueue_job(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(job_id="job-runs")

    async def _fake_arq_runs() -> _FakeArqRuns:
        return _FakeArqRuns()

    async def _noop_clear_cancel(_rid: str) -> None:
        return None

    async def _noop_pub_runs(*_a: Any, **_k: Any) -> str:
        return "1-0"

    async def _false_lease(*_a: Any, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr("app.api.v1.runs.get_arq_pool", _fake_arq_runs)
    monkeypatch.setattr("app.api.v1.runs.clear_run_cancelled", _noop_clear_cancel)
    monkeypatch.setattr("app.api.v1.runs.publish_canvas_event", _noop_pub_runs)
    monkeypatch.setattr("app.api.v1.runs.is_run_lease_held", _false_lease)
    monkeypatch.setattr("app.api.v1.runs.schedule_auto_title_generation", lambda **_k: None)

    captured_deps_snapshots: list[tuple[list[str], list[str]]] = []
    orig_persist = lease_mod._persist_run_state

    async def _spy_persist(run_id: str, deps: AgentDeps, **kwargs: Any) -> tuple[bool, dict[str, Any]]:
        captured_deps_snapshots.append(
            (list(deps.selected_node_ids), list(deps.focused_node_ids))
        )
        return await orig_persist(run_id, deps, **kwargs)

    monkeypatch.setattr(lease_mod, "_persist_run_state", _spy_persist)

    def _model_fn(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="已读取焦点与显式附件上下文。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="ark-test")

    try:
        # Schema sanitization check (trim, drop empty, cap 64 chars, dedup)
        long_id = "nod_" + ("x" * 80)
        req_parsed = TriggerRunRequest(
            message="测试焦点入参",
            selected_node_ids=["nod_explicit_chip"],
            focused_node_ids=["  nod_focus_1  ", "", "   ", "nod_focus_2", "nod_focus_1", long_id],
        )
        assert req_parsed.selected_node_ids == ["nod_explicit_chip"]
        assert req_parsed.focused_node_ids == ["nod_focus_1", "nod_focus_2", long_id[:64]]

        async with maker() as db:
            user = User(
                id="usr_focus",
                username="focus01",
                nickname="Focus",
                password_hash="x",
            )
            apply_user_credentials_patch(user, {"deepseek_api_key": "sk-user-ds"})
            cvs = Canvas(id="cvs_focus", user_id=user.id, title="焦点隔离测试画布", settings={})
            n_exp = CanvasNode(
                id="nod_explicit_chip",
                canvas_id=cvs.id,
                node_type="text",
                title="显式引用文本",
                status="done",
                output={"text": "显式内容"},
            )
            n_foc1 = CanvasNode(
                id="nod_focus_1",
                canvas_id=cvs.id,
                node_type="image",
                title="画布焦点图1",
                status="done",
            )
            n_foc2 = CanvasNode(
                id="nod_focus_2",
                canvas_id=cvs.id,
                node_type="video",
                title="画布焦点视频2",
                status="done",
            )
            db.add_all([user, cvs, n_exp, n_foc1, n_foc2])
            await db.commit()

            # 1) Trigger initial run via `start_reception_run`
            run_resp = await start_reception_run(
                canvas_id=cvs.id,
                payload=req_parsed,
                current_user=user,
                db=db,
            )
            assert run_resp.message_id is not None
            msg_row = await db.get(Message, run_resp.message_id)
            assert msg_row is not None
            # Message explicit attachment chips MUST NOT contain `focused_node_ids`!
            assert (msg_row.metadata_json or {}).get("selected_node_ids") == ["nod_explicit_chip"]
            assert "focused_node_ids" not in (msg_row.metadata_json or {})

            run_row = await db.get(AgentRun, run_resp.run_id)
            assert run_row is not None
            rcfg = ((run_row.state or {}).get("run_config") or {})
            assert rcfg["selected_node_ids"] == ["nod_explicit_chip"]
            assert rcfg["focused_node_ids"] == ["nod_focus_1", "nod_focus_2", long_id[:64]]

            # Hydrate `deps.focused_node_ids` in `run_canvas_agent_session`
            captured_deps_snapshots.clear()
            res1 = await run_canvas_agent_session(
                db=db,
                run=run_row,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason=None,
            )
            assert res1["status"] == "completed"
            assert captured_deps_snapshots
            sel_snap, foc_snap = captured_deps_snapshots[-1]
            assert sel_snap == ["nod_explicit_chip"]
            assert foc_snap == ["nod_focus_1", "nod_focus_2", long_id[:64]]

            # 2) Steer while `waiting_generation`: updates `deps.focused_node_ids` from latest steer
            #    metadata WITHOUT polluting steer `Message.metadata_json["selected_node_ids"]`!
            await db.refresh(run_row)
            prior_msgs_json = ModelMessagesTypeAdapter.dump_json(
                [
                    ModelRequest(parts=[UserPromptPart(content="测试焦点入参")]),
                    ModelResponse(parts=[TextPart(content="生成中")]),
                ]
            ).decode("utf-8")
            run_row.status = "waiting_generation"
            run_row.state = {
                **dict(run_row.state or {}),
                "messages_json": prior_msgs_json,
            }
            await db.commit()

            steer_resp = await start_reception_run(
                canvas_id=cvs.id,
                payload=TriggerRunRequest(
                    message="看看我现在点选的新节点",
                    thread_id=run_resp.thread_id,
                    selected_node_ids=[],
                    focused_node_ids=["nod_focus_2"],
                ),
                current_user=user,
                db=db,
            )
            assert steer_resp.run_id == run_row.id
            steer_msg = await db.get(Message, steer_resp.message_id)
            assert steer_msg is not None
            assert (steer_msg.metadata_json or {}).get("selected_node_ids") == []

            await db.refresh(run_row)
            queued = list((run_row.state or {}).get("queued_steers") or [])
            assert len(queued) == 1
            assert queued[0]["selected_node_ids"] == []
            assert queued[0]["focused_node_ids"] == ["nod_focus_2"]

            captured_deps_snapshots.clear()
            res_steer = await run_canvas_agent_session(
                db=db,
                run=run_row,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="user_steer",
            )
            assert res_steer["status"] == "completed"
            assert captured_deps_snapshots
            sel_steer, foc_steer = captured_deps_snapshots[-1]
            assert "nod_focus_2" not in sel_steer
            assert foc_steer == ["nod_focus_2"]

            # 3) Missing-credentials preflight error path ALSO hydrates `err_deps.focused_node_ids`
            empty_models = get_registry_for_credentials()
            err_run = AgentRun(
                id="run_err_focus",
                canvas_id=cvs.id,
                thread_id=run_resp.thread_id,
                goal="无密钥预检焦点透传",
                status="planning",
                state={
                    "run_config": {
                        "requester_user_id": user.id,
                        "model": "deepseek-flash",
                        "focused_node_ids": ["nod_focus_1"],
                    },
                    "queued_steers": [{"content": "追问", "focused_node_ids": ["nod_focus_2"]}],
                },
            )
            db.add(err_run)
            await db.commit()

            captured_deps_snapshots.clear()
            res_err = await run_canvas_agent_session(
                db=db,
                run=err_run,
                models=empty_models,
                storage=storage,
                override_model=None,
                allow_sandbox=False,
                resume_reason=None,
            )
            assert res_err["status"] == "failed"
            assert captured_deps_snapshots
            _, err_foc = captured_deps_snapshots[-1]
            assert err_foc == ["nod_focus_2"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_generation_done_wake_message_anti_redundant_inspect_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Track B3 (3): `generation_done` wake message includes anti-redundant-`inspect` guidance
    when multimodal perception results are attached, and omits it when no perception results exist.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wake_dedup.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    _patch_orchestration_runtime(monkeypatch, maker)

    attach_perception = True

    async def _fake_perceive(**_kwargs: Any) -> Any:
        if attach_perception:
            return SimpleNamespace(
                context_block="[多模态审片报告：画面关键帧清晰、原生音画同步、台词逐句匹配]",
                binary_images=[],
            )
        return SimpleNamespace(context_block="", binary_images=[])

    monkeypatch.setattr(
        "app.orchestration.session_runner._call_perceive_media_nodes", _fake_perceive
    )

    seen_wake_prompts: list[str] = []

    def _model_fn(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        last = messages[-1]
        joined = "\n".join(
            str(getattr(p, "content", ""))
            for p in getattr(last, "parts", [])
            if hasattr(p, "content")
        )
        seen_wake_prompts.append(joined)
        return ModelResponse(parts=[TextPart(content="审片无异常，直接交付成片。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="ark-test")

    expected_anti_inspect_notice = (
        "【本轮生成任务已完成，下方已自动附上生成结果的多模态审片报告（含画面关键帧/原生音画审听/逐句台词时间戳）；"
        "若报告显示质量与台词无异常，请直接推进下一步（如合成字幕或交付），"
        "严禁对同一节点重复调用 inspect(keyframes/video_audio) 浪费耗时】"
    )

    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_dedup", title="唤醒去重提示测试", settings={})
            thd = Thread(id="thd_dedup", canvas_id=cvs.id, role="reception_desk", title="主对话")
            vid_done = CanvasNode(
                id="nod_vid_dedup",
                canvas_id=cvs.id,
                node_type="video",
                title="萌宝说话镜头",
                status="done",
                version=1,
                config={"model": "volcengine:doubao-seedance-2-5-260128", "prompt": "萌宝说话"},
                output={"url": "http://testserver/static/v.mp4", "duration": 5.0},
            )
            t_vid = TaskItem(
                id="tsk_vid_dedup",
                canvas_id=cvs.id,
                run_id="run_dedup_1",
                title="萌宝说话镜头",
                instruction="萌宝说话",
                assigned_agent="video_agent",
                target_node_id=vid_done.id,
                status="completed",
                result_payload={"model_spec": "volcengine:doubao-seedance-2-5-260128"},
            )
            prior_msgs = ModelMessagesTypeAdapter.dump_json(
                [
                    ModelRequest(parts=[UserPromptPart(content="生成萌宝说话视频")]),
                    ModelResponse(parts=[TextPart(content="正在生成视频。")]),
                ]
            ).decode("utf-8")
            run = AgentRun(
                id="run_dedup_1",
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="生成萌宝说话视频",
                status="running",
                state={
                    "run_config": {"model": "deepseek-flash", "thinking_effort": "none"},
                    "messages_json": prior_msgs,
                    "active_generation_task_ids": [t_vid.id],
                },
            )
            db.add_all([cvs, thd, vid_done, t_vid, run])
            await db.commit()

            # 1) With perception report attached -> includes exact anti-redundant-inspect instruction!
            res1 = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="generation_done",
            )
            assert res1["status"] == "completed"
            assert expected_anti_inspect_notice in seen_wake_prompts[-1]

            # 2) Without perception report attached -> uses fallback header without false report claim
            attach_perception = False
            run.status = "running"
            run.state = {
                **dict(run.state or {}),
                "messages_json": prior_msgs,
                "active_generation_task_ids": [t_vid.id],
            }
            await db.commit()

            res2 = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
                resume_reason="generation_done",
            )
            assert res2["status"] == "completed"
            assert expected_anti_inspect_notice not in seen_wake_prompts[-1]
            assert "【本轮生成任务已完成（当前花费约" in seen_wake_prompts[-1]
    finally:
        await engine.dispose()
