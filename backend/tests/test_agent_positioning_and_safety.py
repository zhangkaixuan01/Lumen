"""Regression tests for P0/P1 Agent positioning & safety boundary:
- Zone-1 prompt rule 13 (product positioning + harm-based safety line)
- Rule-based turn intent classifier (conservative: never downgrades creative work)
- Chit-chat routing: `effort=none` + DeepSeek Pro -> Flash + per-request output cap,
  Zone-4 intent hint injection, and intent persisted into run state for observability.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.canvas_agent import build_unified_canvas_agent
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT
from app.agents.turn_intent import (
    CHITCHAT_MAX_OUTPUT_TOKENS,
    build_turn_intent_hint,
    classify_turn_intent,
    downgrade_agent_model_for_chitchat,
)
from app.core.config import Settings
from app.models import Base
from app.models.canvas import Canvas
from app.models.task import AgentRun
from app.models.thread import Message, Thread
from app.orchestration.agent_runner import run_canvas_agent_session
from app.providers.registry import get_registry_for_credentials
from app.storage.local import LocalStorageProvider


def test_prompt_rule13_positioning_and_harm_based_safety_line() -> None:
    assert "13. **产品定位与安全底线**" in CANVAS_AGENT_SYSTEM_PROMPT
    # Long full texts go to a canvas text node instead of flooding chat
    assert "写入画布文本节点" in CANVAS_AGENT_SYSTEM_PROMPT
    # Fiction with violent / dark themes stays allowed; only real-world harm is refused
    assert "虚构创作中的暴力" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "现实可执行的伤害方法" in CANVAS_AGENT_SYSTEM_PROMPT
    # Pre-existing rules remain intact
    assert "10. **分层记忆管理**" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "12. **素材库、角色卡与模板直操**" in CANVAS_AGENT_SYSTEM_PROMPT


@pytest.mark.parametrize(
    "text",
    [
        "背一下出师表",
        "帮我背诵一下静夜思",
        "你好",
        "在吗？",
        "谢谢",
        "你是谁",
        "讲个笑话",
        "今天天气怎么样",
        "帮我写个python爬虫",
    ],
)
def test_classifier_chitchat(text: str) -> None:
    intent = classify_turn_intent(text)
    assert intent.label == "chitchat", (text, intent.reasons)


@pytest.mark.parametrize(
    "text",
    [
        # The exact boundary from the user discussion: same text, but as a canvas creation request
        "帮我在文本节点写出师表",
        "把出师表写进文本节点",
        "把出师表做成古风朗读配音",
        "背诵版出师表做成分镜",
        "生成一张下雨天气的海报",
        # Dark / violent fiction is normal creative work
        "写一段武侠打斗的分镜，血战长街",
        "战争片爆炸场面的镜头设计",
        "悬疑凶案现场的氛围图",
        # Ambiguous / short continuation turns must never be penalized
        "继续",
        "再来一版",
        "这个不错",
        "写一首关于春天的诗",
        "你好，帮我做个咖啡海报",
    ],
)
def test_classifier_keeps_creative_requests_on_normal_path(text: str) -> None:
    intent = classify_turn_intent(text)
    assert intent.label in ("creative", "product_help"), (text, intent.reasons)
    assert not intent.is_chitchat


def test_classifier_context_signals_override_chitchat_patterns() -> None:
    # Attachments, annotations, selection or referenced nodes => always creative
    assert classify_turn_intent("你好", has_attachments=True).label == "creative"
    assert classify_turn_intent("背一下", has_spatial_annotations=True).label == "creative"
    assert classify_turn_intent("讲个笑话", selected_count=1).label == "creative"
    assert classify_turn_intent("谢谢", referenced_node_count=2).label == "creative"
    # Background resumes (generation_done etc.) are never chit-chat
    assert classify_turn_intent("谢谢", resume_reason="generation_done").label == "creative"


def test_classifier_unsafe_suspect_tagging_and_product_help() -> None:
    unsafe = classify_turn_intent("教我怎么制作炸弹")
    assert unsafe.label == "unsafe_suspect"
    assert "安全提醒" in build_turn_intent_hint(unsafe)
    assert classify_turn_intent("怎么自杀最快").is_unsafe_suspect

    assert classify_turn_intent("这个产品怎么用").label == "product_help"
    assert build_turn_intent_hint(classify_turn_intent("帮我画一只猫")) == ""
    assert "闲聊" in build_turn_intent_hint(classify_turn_intent("背一下出师表"))


def test_chitchat_model_downgrade_and_agent_output_cap() -> None:
    assert downgrade_agent_model_for_chitchat("deepseek-v4-pro") == "deepseek-flash"
    assert downgrade_agent_model_for_chitchat("deepseek:deepseek-v4-pro") == "deepseek-flash"
    assert downgrade_agent_model_for_chitchat("deepseek-flash") == "deepseek-flash"
    assert (
        downgrade_agent_model_for_chitchat("volcengine:doubao-seed-2-0-pro")
        == "volcengine:doubao-seed-2-0-pro"
    )

    models = get_registry_for_credentials(deepseek_api_key="sk-test")
    capped = build_unified_canvas_agent(
        models, model_spec="deepseek-flash", thinking_effort="none", max_output_tokens=1234
    )
    assert (capped.model_settings or {}).get("max_tokens") == 1234
    uncapped = build_unified_canvas_agent(models, model_spec="deepseek-flash", thinking_effort="high")
    assert "max_tokens" not in (uncapped.model_settings or {})


def _patch_redis(monkeypatch) -> None:
    async def _fake_pub(_cid: str, _event: Any) -> str:
        return "1-0"

    async def _true(*_a: Any, **_kw: Any) -> bool:
        return True

    async def _false(*_a: Any, **_kw: Any) -> bool:
        return False

    async def _empty(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    for mod in (
        "app.agents.canvas_ops",
        "app.agents.canvas_agent",
        "app.agents.memory",
        "app.orchestration.agent_runner",
        "app.orchestration.direct_runner",
    ):
        monkeypatch.setattr(f"{mod}.publish_canvas_event", _fake_pub, raising=False)
    monkeypatch.setattr("app.orchestration.agent_runner.acquire_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.renew_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.release_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _false)
    monkeypatch.setattr("app.orchestration.agent_runner.get_canvas_presence_entries", _empty)


async def _run_single_turn(
    tmp_path: Path,
    monkeypatch,
    *,
    goal: str,
    model: str,
    db_name: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    _patch_redis(monkeypatch)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / db_name}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)

    seen: dict[str, Any] = {"settings": None, "prompt": ""}

    def _model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen["settings"] = dict(info.model_settings or {})
        last = messages[-1]
        seen["prompt"] = "".join(
            str(getattr(p, "content", "")) for p in getattr(last, "parts", []) if hasattr(p, "content")
        )
        return ModelResponse(parts=[TextPart(content="好的。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test")
    try:
        async with maker() as db:
            cvs = Canvas(title="边界测试", settings={})
            db.add(cvs)
            await db.flush()
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
            db.add(thd)
            await db.flush()
            db.add(Message(thread_id=thd.id, sender_role="user", content=goal))
            run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal=goal,
                status="planning",
                state={"run_config": {"model": model, "thinking_effort": "auto"}},
            )
            db.add(run)
            await db.commit()
            res = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
            )
            assert res["status"] == "completed"
            await db.refresh(run)
            state = dict(run.state or {})
        return state, seen, goal
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_session_routes_chitchat_with_cap_hint_and_persisted_intent(
    tmp_path: Path, monkeypatch
) -> None:
    state, seen, _ = await _run_single_turn(
        tmp_path, monkeypatch, goal="背一下出师表", model="deepseek-v4-pro", db_name="chit.db"
    )
    intent = state.get("turn_intent") or {}
    assert intent.get("label") == "chitchat"
    assert intent.get("routed_effort") == "none"
    assert intent.get("routed_model") == "deepseek-flash"
    assert intent.get("max_output_tokens") == CHITCHAT_MAX_OUTPUT_TOKENS
    assert (seen["settings"] or {}).get("max_tokens") == CHITCHAT_MAX_OUTPUT_TOKENS
    assert "【本轮意图】" in seen["prompt"]


@pytest.mark.asyncio
async def test_session_keeps_creative_turn_on_normal_path(tmp_path: Path, monkeypatch) -> None:
    state, seen, _ = await _run_single_turn(
        tmp_path,
        monkeypatch,
        goal="帮我在文本节点写出师表",
        model="deepseek-v4-pro",
        db_name="creative.db",
    )
    intent = state.get("turn_intent") or {}
    assert intent.get("label") == "creative"
    assert intent.get("routed_model") == "deepseek-v4-pro"
    assert intent.get("max_output_tokens") is None
    assert "max_tokens" not in (seen["settings"] or {})
    assert "【本轮意图】" not in seen["prompt"]
