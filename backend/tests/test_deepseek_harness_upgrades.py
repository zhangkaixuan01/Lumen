"""Comprehensive unit & integration tests for the 18-point DeepSeek Harness & Canvas Agent upgrade."""

from __future__ import annotations

import io
import json
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pydantic_ai import BinaryContent, ImageUrl, RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.context import (
    HARD_COMPACT_TOKENS,
    KEEP_RECENT_TOKENS,
    PRECOMPACT_TOKENS,
    build_thread_history_messages,
    compact_thread_history,
    project_thread_context_tokens,
    prune_large_run_observations,
    resolve_compact_spec,
)
from app.agents.deps import AgentDeps
from app.agents.perception import (
    MAX_FLASH_INLINE_IMAGES,
    _normalize_image_for_deepseek_vision,
    perceive_media_nodes_for_agent,
)
from app.agents.title_generator import (
    clean_generated_title,
    is_untitled_canvas_name,
    run_auto_title_task,
)
from app.agents.tools.canvas_tools import ui_action
from app.agents.tools.common import (
    _check_loop_breaker,
    _drain_steers_suffix,
    canonicalize_tool_args,
    reset_loop_breaker,
)
from app.agents.tools.search_tools import merge_search_results_round_robin, web_search_tool
from app.core.config import Settings
from app.core.database import get_db
from app.core.pricing import deepseek_image_tokens, deepseek_request_image_dimensions
from app.core.user_credentials import (
    assert_registry_can_generate,
    require_user_credentials_for_generation,
)
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration.session_runner import run_canvas_agent_session
from app.providers.base import (
    AudioGenerationRequest,
    LLMProvider,
    TextGenerationRequest,
    TextGenerationResult,
)
from app.providers.deepseek.audio import (
    DeepSeekAudioProvider,
    resolve_deepseek_voice_id,
    wrap_pcm16_as_wav,
)
from app.providers.deepseek.search import call_deepseek_fetch_api
from app.providers.registry import ModelRegistry, get_registry_for_credentials
from app.schemas.execution import ThreadCompactResponse
from app.services.runtime_snapshot import build_canvas_runtime_snapshot
from app.storage.local import LocalStorageProvider


async def _async_val(val: Any) -> Any:
    return val


def _dummy_run_ctx(deps: AgentDeps) -> RunContext[AgentDeps]:
    return RunContext(deps=deps, model=FunctionModel(lambda _m, _i: ModelResponse(parts=[])), usage=RunUsage())


# ---------------------------------------------------------------------------
# 1. Tier A Compaction Spec, Cache-Reusing Compaction, Meter & 2-Tier Pruning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier_a_compaction_spec_meter_cache_reuse_and_pruning(
    tmp_path: Path, monkeypatch
) -> None:
    assert PRECOMPACT_TOKENS == 120_000
    assert HARD_COMPACT_TOKENS == 160_000
    assert KEEP_RECENT_TOKENS == 32_000

    # 1a. Dynamic route spec: 1M DeepSeek vs 128K / 64K / 32K smaller-window models
    ds_flash = resolve_compact_spec("deepseek-flash")
    ds_pro = resolve_compact_spec("deepseek:deepseek-v4-pro")
    assert ds_flash["context_window"] == 1_048_576
    assert ds_flash["hard_tokens"] == 160_000
    assert ds_flash["precompact_tokens"] == 120_000
    assert ds_flash["keep_recent_tokens"] == 32_000
    assert ds_pro["hard_tokens"] == 160_000

    volc_128k = resolve_compact_spec("volcengine:doubao-seed-2-1-pro-260915")
    assert volc_128k["context_window"] == 131_072
    assert volc_128k["hard_tokens"] == 98_304
    assert volc_128k["precompact_tokens"] == int(98_304 * 0.75)
    assert volc_128k["keep_recent_tokens"] < 32_000

    oai_128k = resolve_compact_spec("openai:gpt-4o")
    assert oai_128k["context_window"] == 128_000
    assert oai_128k["hard_tokens"] == 95_616
    assert oai_128k["precompact_tokens"] == int(95_616 * 0.75)

    m_64k = resolve_compact_spec("openai:custom-64k")
    assert m_64k["context_window"] == 65_536
    assert m_64k["hard_tokens"] == 40_960
    assert m_64k["precompact_tokens"] == int(40_960 * 0.75)

    m_32k = resolve_compact_spec("volcengine:doubao-1-5-pro-32k")
    assert m_32k["context_window"] == 32_768
    assert m_32k["hard_tokens"] == 20_480

    # 1b. Cache-reusing compaction + timeline marker + provider-anchored meter
    events: list[tuple[str, dict[str, Any]]] = []

    async def _capture_ev(_cid: str, ev: Any) -> str:
        events.append((ev.type, dict(ev.data or {})))
        return "1-0"

    monkeypatch.setattr("app.agents.canvas_agent.publish_canvas_event", _capture_ev)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _c: _async_val("0-0"))

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tier_a.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    captured_compaction_info: dict[str, Any] = {}

    def _mock_compactor(msgs: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        captured_compaction_info["tool_count"] = len(info.function_tools)
        captured_compaction_info["msg_count"] = len(msgs)
        captured_compaction_info["last_prompt"] = str(msgs[-1].parts)
        return ModelResponse(
            parts=[
                TextPart(
                    content=(
                        "<compacted-summary>\n"
                        "## 核心创作目标与意图\n- 赛博朋克短片分镜设计\n"
                        "## 已确认风格与规格约束\n- 16:9 蓝紫霓虹胶片风\n"
                        "## 画布关键节点与资产进展\n- 已完成开场文案\n"
                        "## 已解决与避坑记录\n- 暂无\n"
                        "## 当前推进进度\n- 第 1 幕定稿\n"
                        "## 下一步待办\n- 推进第 2 幕生成\n"
                        "</compacted-summary>"
                    )
                )
            ],
            finish_reason="stop",
        )

    try:
        async with maker() as db:
            cvs = Canvas(
                title="Compaction Test",
                settings={
                    "thread_summaries": {
                        "thd_c1": {
                            "anchor_input_tokens": 162_000,
                            "anchor_zone23_tokens": 4_000,
                            "last_input_tokens": 162_000,
                        }
                    }
                },
            )
            db.add(cvs)
            await db.flush()
            thd = Thread(id="thd_c1", canvas_id=cvs.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()

            for idx in range(8):
                db.add(
                    Message(
                        thread_id=thd.id,
                        sender_role="user",
                        content=f"第 {idx} 轮需求细节：" + ("赛博雨夜镜头语言与构图规范 " * 35),
                    )
                )
                db.add(
                    Message(
                        thread_id=thd.id,
                        sender_role="assistant",
                        content=f"第 {idx} 轮确认：" + ("已记录分镜光影色调约束 " * 35),
                    )
                )
            await db.commit()

            # Provider-anchored projection reflects high real anchor before compaction
            proj_before, sys_tok, tool_tok = project_thread_context_tokens(
                4_500, cvs.settings["thread_summaries"]["thd_c1"], has_messages=True
            )
            assert proj_before >= 162_500
            assert sys_tok > 200
            assert tool_tok > 400

            comp_res = await compact_thread_history(
                db=db,
                canvas=cvs,
                thread_id=thd.id,
                models=get_registry_for_credentials(deepseek_api_key="sk-test"),
                keep_recent_tokens=800,
                force=True,
                override_model=FunctionModel(_mock_compactor),
            )
            validated = ThreadCompactResponse.model_validate(comp_res)
            assert validated.compacted is True
            assert validated.after_tokens < validated.before_tokens
            assert validated.after_tokens < 40_000  # Shadowed delta & spike dropped immediately!
            assert validated.context_window == 1_048_576
            assert validated.system_tokens == sys_tok
            assert validated.tools_tokens == tool_tok
            assert "赛博朋克短片分镜设计" in validated.summary_preview

            # Summarizer reused exact 12-tool Zone 1 schema + multi-turn history + final user instruction
            assert captured_compaction_info["tool_count"] == 12
            assert captured_compaction_info["msg_count"] >= 6
            assert "<compacted-summary>" in captured_compaction_info["last_prompt"]

            # Verify non-LLM `system_compacted` timeline marker & SSE `thread.compacted`
            markers = list(
                (
                    await db.scalars(
                        select(Message).where(
                            Message.thread_id == thd.id,
                            Message.sender_role == "system_compacted",
                        )
                    )
                ).all()
            )
            assert len(markers) == 1
            assert "已自动归档早期对话" in markers[0].content
            assert any(et == "thread.compacted" for et, _ in events)

            snap = await build_canvas_runtime_snapshot(db, cvs)
            t_usage = snap["thread_context_usage"][thd.id]
            assert t_usage["limit_tokens"] == 160_000
            assert t_usage["precompact_tokens"] == 120_000
            assert t_usage["context_window"] == 1_048_576
            assert t_usage["compacted_count"] == 1
            assert "赛博朋克短片分镜设计" in t_usage["summary_preview"]

            # Fail-closed when model hits `finish_reason == "length"`
            def _truncated_compactor(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
                return ModelResponse(
                    parts=[TextPart(content="<compacted-summary>未闭合截断摘要")],
                    finish_reason="length",
                )

            hist_msgs, umeta = await build_thread_history_messages(
                db=db, canvas=cvs, thread_id=thd.id
            )
            assert umeta["compacted_count"] == 1
            assert len(hist_msgs) >= 2

            # Fallback deterministic compaction works cleanly on truncated LLM output
            db.add(Message(thread_id=thd.id, sender_role="user", content="补充新回合 " * 120))
            db.add(Message(thread_id=thd.id, sender_role="assistant", content="收到补充 " * 120))
            await db.commit()
            comp_res2 = await compact_thread_history(
                db=db,
                canvas=cvs,
                thread_id=thd.id,
                models=get_registry_for_credentials(deepseek_api_key="sk-test"),
                keep_recent_tokens=100,
                force=True,
                override_model=FunctionModel(_truncated_compactor),
            )
            assert comp_res2["compacted"] is True
            assert "未闭合截断摘要" not in comp_res2["summary_preview"]
    finally:
        await engine.dispose()

    # 1c. 2-Tier observation pruning (50/50 head+tail on giant return + head/tail on older + quantum 4 offload)
    giant_body = "HEAD_ANCHOR_n1a2 " + ("x" * 42_000) + " TAIL_ERROR_MARKER_99"
    old_body_1 = "CREATED_ALIAS_p1 " + ("y" * 12_000) + " END_STATUS_OK_1"
    old_body_2 = "CREATED_ALIAS_p2 " + ("z" * 12_000) + " END_STATUS_OK_2"
    img_part = BinaryContent(data=b"\xff\xd8\xff" + b"\x00" * 128, media_type="image/jpeg")

    run_msgs: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart(content=["看这 10 张图", *[img_part for _ in range(10)]])]),
        ModelResponse(parts=[ToolCallPart(tool_name="inspect", args={}, tool_call_id="tc1")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content=old_body_1, tool_call_id="tc1")]),
        ModelResponse(parts=[ToolCallPart(tool_name="inspect", args={}, tool_call_id="tc2")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content=old_body_2, tool_call_id="tc2")]),
        ModelResponse(parts=[ToolCallPart(tool_name="inspect", args={}, tool_call_id="tc3")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content="short", tool_call_id="tc3")]),
        ModelResponse(parts=[ToolCallPart(tool_name="inspect", args={}, tool_call_id="tc4")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content=giant_body, tool_call_id="tc4")]),
    ]
    pruned = prune_large_run_observations(run_msgs, max_obs_tokens=6_000)

    # Quantum offload: 10 images -> oldest 4 offloaded -> 6 BinaryContent remain!
    first_content = pruned[0].parts[0].content  # type: ignore[attr-defined]
    rem_bins = [x for x in first_content if isinstance(x, BinaryContent)]
    placeholders = [x for x in first_content if isinstance(x, str) and "归档省流" in x]
    assert len(rem_bins) == 6
    assert len(placeholders) == 4

    # Older observation preserves BOTH head alias and tail status
    pruned_old_1 = pruned[2].parts[0].content  # type: ignore[attr-defined]
    assert "CREATED_ALIAS_p1" in pruned_old_1
    assert "END_STATUS_OK_1" in pruned_old_1
    assert "tool result middle pruned" in pruned_old_1

    # Giant latest observation bounded via 50/50 head + tail (tail marker NOT chopped!)
    pruned_giant = pruned[8].parts[0].content  # type: ignore[attr-defined]
    assert len(pruned_giant) < len(giant_body)
    assert "HEAD_ANCHOR_n1a2" in pruned_giant
    assert "TAIL_ERROR_MARKER_99" in pruned_giant


# ---------------------------------------------------------------------------
# 2. DeepSeek V4.1 Official `1024-Token` Vision Grid & Pillow Normalization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deepseek_vision_grid_math_and_pillow_normalization(tmp_path: Path) -> None:
    assert MAX_FLASH_INLINE_IMAGES == 8

    # Exact grid geometry from `deepseek-harness` `image-tokens.ts`
    assert deepseek_request_image_dimensions(2048, 2048) == (1302, 1302)
    assert deepseek_image_tokens(1302, 1302) == 994
    assert deepseek_image_tokens(2048, 2048) <= 1024

    assert deepseek_request_image_dimensions(3840, 2160) == (1708, 961)
    assert deepseek_image_tokens(1708, 961) <= 1024

    # Small images are NEVER enlarged
    assert deepseek_request_image_dimensions(320, 240) == (320, 240)
    assert deepseek_image_tokens(320, 240) <= 1024

    # Extreme aspect ratio still respects 4096 max edge and <= 1024 token cap
    ew, eh = deepseek_request_image_dimensions(8000, 120)
    assert ew <= 4096 and eh >= 1
    assert deepseek_image_tokens(ew, eh) <= 1024

    # Opaque 2400x2400 PNG -> resized to 1302x1302 JPEG <= 2 MiB
    opaque_buf = io.BytesIO()
    Image.new("RGB", (2400, 2400), color=(40, 90, 180)).save(opaque_buf, format="PNG")
    norm_jpg, mime_jpg, tw, th = _normalize_image_for_deepseek_vision(
        opaque_buf.getvalue(), "image/png"
    )
    assert (tw, th) == (1302, 1302)
    assert mime_jpg == "image/jpeg"
    assert len(norm_jpg) <= 2 * 1024 * 1024

    # Transparent 2400x2400 RGBA PNG -> resized to 1302x1302 WEBP preserving alpha
    alpha_buf = io.BytesIO()
    Image.new("RGBA", (2400, 2400), color=(255, 80, 80, 120)).save(alpha_buf, format="PNG")
    norm_webp, mime_webp, tw_a, th_a = _normalize_image_for_deepseek_vision(
        alpha_buf.getvalue(), "image/png"
    )
    assert (tw_a, th_a) == (1302, 1302)
    assert mime_webp == "image/webp"

    # Fail-open on undecodable synthetic header bytes
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    raw_out, raw_mime, fw, fh = _normalize_image_for_deepseek_vision(fake_png, "image/png")
    assert raw_out == fake_png
    assert raw_mime == "image/png"
    assert (fw, fh) == (0, 0)

    # Verify perception context descriptor includes `(1302x1302, ~994 vision tokens)`
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vis.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(
        storage_local_root=str(tmp_path / "store"),
        storage_public_base_url="http://localhost:8000/static/storage",
        deepseek_api_key="sk-test",
    )
    storage = LocalStorageProvider(settings)
    try:
        async with maker() as db:
            cvs = Canvas(title="Vision Grid")
            db.add(cvs)
            await db.flush()
            stored = await storage.put_bytes(
                opaque_buf.getvalue(),
                object_key=f"canvas/{cvs.id}/big.png",
                content_type="image/png",
            )
            nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="高清大图",
                output={"url": stored.public_url, "mime_type": "image/png"},
            )
            db.add(nd)
            await db.commit()

            bundle = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[nd],
                models=ModelRegistry(settings),
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
                aliases=AliasRegistry([nd]),
            )
            assert len(bundle.binary_images) == 1
            assert bundle.binary_images[0].media_type == "image/jpeg"
            assert "1302x1302" in bundle.context_block
            assert "vision tokens" in bundle.context_block
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. `[3, 5, 8]` Escalating Repeat-Tool Reminder & Transparency / Steer Reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_escalating_repeat_tool_guard_3_5_8(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.agents.canvas_agent.publish_canvas_event", lambda *_a, **_k: _async_val("1-0")
    )
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'loop.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    # Recursive JSON canonicalization sorts nested dict keys identically
    c1 = canonicalize_tool_args({"b": 1, "a": [{"z": 9, "y": 8}]})
    c2 = canonicalize_tool_args({"a": [{"y": 8, "z": 9}], "b": 1})
    assert c1 == c2

    try:
        async with maker() as db:
            cvs = Canvas(title="Loop Guard")
            db.add(cvs)
            await db.flush()
            run = AgentRun(canvas_id=cvs.id, goal="test", status="running", state={})
            db.add(run)
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=get_registry_for_credentials(deepseek_api_key="sk-test"),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "s"))),
                run_id=run.id,
            )

            # Calls 1 & 2 -> None, interleaved `ui_action` & `save_memory` are completely transparent!
            assert _check_loop_breaker(deps, "inspect", {"b": 1, "a": 2}, is_mutating=False) is None
            assert _check_loop_breaker(deps, "ui_action", {"kind": "suggest_replies"}) is None
            assert _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False) is None
            assert _check_loop_breaker(deps, "save_memory", {"text": "偏好暖光"}) is None
            assert deps.repeat_tool_count == 2

            # Call 3 -> gentle reminder, `loop_breaker_triggered` MUST stay False!
            r3 = _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False)
            assert r3 is not None and "连续 3 次" in r3
            assert deps.loop_breaker_triggered is False

            # Call 4 (read-only) -> None; Call 5 -> detailed reminder quoting tool & count, still False!
            assert _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False) is None
            r5 = _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False)
            assert r5 is not None
            assert "- tool: inspect" in r5
            assert "- consecutive_calls: 5" in r5
            assert deps.loop_breaker_triggered is False

            # Calls 6 & 7 -> False; Call 8 -> triggers `loop_breaker_triggered = True`!
            _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False)
            _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False)
            assert deps.loop_breaker_triggered is False
            r8 = _check_loop_breaker(deps, "inspect", {"a": 2, "b": 1}, is_mutating=False)
            assert r8 is not None
            assert deps.loop_breaker_triggered is True

            # Live user steer drain resets the repeat chain back to 0!
            deps.loop_breaker_triggered = False
            run.state = {"queued_steers": [{"message_id": "m1", "content": "换个方向试试"}]}
            await db.commit()
            drained = await _drain_steers_suffix(deps)
            assert "换个方向试试" in drained
            assert deps.repeat_tool_count == 0
            assert deps.repeat_tool_key == ""

            reset_loop_breaker(deps)
            assert deps.repeat_tool_count == 0
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 4. `DeepSeekAudioProvider` WAV Header Framing & `/v1/tools/tts` + `/v1/tools/asr` Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deepseek_audio_provider_wav_framing_and_fallback(monkeypatch) -> None:
    # Voice mapping: never misclassify `female` as `male`!
    assert resolve_deepseek_voice_id(None) == "stella"
    assert resolve_deepseek_voice_id("zh_female_cancan_mars_bigtts") == "stella"
    assert resolve_deepseek_voice_id("zh_male_chunhou_mars_bigtts") == "tide"
    assert resolve_deepseek_voice_id("tide") == "tide"

    # WAV framing: 44-byte canonical RIFF WAVE header
    raw_pcm = b"\x01\x02" * 2400  # 0.1s at 24kHz mono 16-bit
    wav = wrap_pcm16_as_wav(raw_pcm, sample_rate=24000)
    assert len(wav) == 44 + len(raw_pcm)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    sr_unpacked = struct.unpack_from("<I", wav, 24)[0]
    assert sr_unpacked == 24000

    # Registry fallback when ONLY `deepseek_api_key` is configured
    ds_only_reg = get_registry_for_credentials(
        deepseek_api_key="sk-ds-only", ark_api_key="", speech_api_key=""
    )
    aud_prov, aud_model = ds_only_reg.resolve_audio()
    assert isinstance(aud_prov, DeepSeekAudioProvider)
    assert aud_model == "deepseek-tts"

    aud_prov2, aud_model2 = ds_only_reg.resolve_audio("volcengine:seed-audio-1.0")
    assert isinstance(aud_prov2, DeepSeekAudioProvider)
    assert aud_model2 == "deepseek-tts"

    # When `volcengine_speech_api_key` IS configured, default resolves to Volcengine, explicit `deepseek:` to DeepSeek
    both_reg = get_registry_for_credentials(
        deepseek_api_key="sk-ds", ark_api_key="", speech_api_key="volc-sp"
    )
    v_prov, v_model = both_reg.resolve_audio()
    assert v_prov.provider_name == "volcengine"
    assert v_model == "seed-audio-1.0"
    explicit_ds, _ = both_reg.resolve_audio("deepseek:deepseek-tts")
    assert explicit_ds.provider_name == "deepseek"

    # Credentials guard allows audio when ONLY `deepseek_api_key` is set
    assert_registry_can_generate(ds_only_reg, modality="audio")
    ds_user = User(username="dsu", nickname="DS", password_hash="x")
    from app.core.user_credentials import apply_user_credentials_patch

    apply_user_credentials_patch(ds_user, {"deepseek_api_key": "sk-ds-only"})
    require_user_credentials_for_generation(ds_user, modality="audio")

    # Mock HTTP transport for `/v1/tools/tts` (including JSON-on-200 error guard) and `/v1/tools/asr`
    tts_json_err_mode = {"active": False}
    captured_asr: dict[str, Any] = {}

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/tools/tts":
            body = json.loads(request.content.decode("utf-8"))
            assert body["format"] == "pcm"
            assert body["filter_markdown"] is True
            if tts_json_err_mode["active"]:
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"error": {"message": "text rejected"}},
                )
            return httpx.Response(
                200,
                headers={"content-type": "audio/pcm"},
                content=b"\x10\x00" * 4800,
            )
        if request.url.path == "/v1/tools/asr":
            ctype = request.headers.get("content-type", "")
            captured_asr["content_type"] = ctype
            captured_asr["body"] = request.content
            return httpx.Response(
                200,
                json={"text": "帮我生成一张赛博雨夜海报", "duration_ms": 1200},
            )
        return httpx.Response(404)

    mock_transport = httpx.MockTransport(_mock_handler)
    orig_async_client = httpx.AsyncClient

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return orig_async_client(*args, transport=mock_transport, **kwargs)

    monkeypatch.setattr("app.providers.deepseek.audio.httpx.AsyncClient", _patched_client)

    provider = DeepSeekAudioProvider(
        Settings(deepseek_api_key="sk-ds-only", deepseek_base_url="https://api.deepseek.com")
    )
    tts_res = await provider.generate_audio(
        AudioGenerationRequest(
            model_id="deepseek-tts",
            text="深夜电台男声旁白",
            voice_id="zh_male_chunhou",
        )
    )
    assert tts_res.provider == "deepseek"
    assert tts_res.mime_type == "audio/wav"
    assert tts_res.metadata["voice_id"] == "tide"
    assert tts_res.media_bytes is not None and tts_res.media_bytes[:4] == b"RIFF"

    # HTTP 200 with `application/json` body MUST raise RuntimeError instead of saving JSON as WAV!
    tts_json_err_mode["active"] = True
    with pytest.raises(RuntimeError, match="text rejected"):
        await provider.generate_audio(
            AudioGenerationRequest(model_id="deepseek-tts", text="bad")
        )

    # `/v1/tools/asr` wraps PCM16 stream into RIFF WAVE multipart upload and yields final transcript
    async def _pcm_stream() -> AsyncIterator[bytes]:
        yield b"\x00\x01" * 1600
        yield b"\x02\x03" * 1600

    chunks = [
        ch
        async for ch in provider.stream_transcribe(
            _pcm_stream(), audio_format="pcm", sample_rate=16000
        )
    ]
    assert len(chunks) == 1
    assert chunks[0].is_final is True
    assert chunks[0].text == "帮我生成一张赛博雨夜海报"
    assert captured_asr["content_type"].startswith("multipart/form-data; boundary=dsh-speech-")
    assert b'filename="recording.wav"' in captured_asr["body"]
    assert b"RIFF" in captured_asr["body"]


# ---------------------------------------------------------------------------
# 5. Rich `ui_action`, Multi-Query Search, Live Steer Wakeup/Recall & Auto-Title
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rich_ui_action_multi_query_search_steer_wakeup_and_recall(
    tmp_path: Path, monkeypatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def _pub(_cid: str, ev: Any) -> str:
        events.append((ev.type, dict(ev.data or {})))
        return "1-0"

    monkeypatch.setattr("app.agents.canvas_agent.publish_canvas_event", _pub)
    monkeypatch.setattr("app.agents.canvas_agent.is_node_locked", lambda *_a, **_k: _async_val(False))
    monkeypatch.setattr("app.orchestration.agent_runner.publish_canvas_event", _pub)
    monkeypatch.setattr("app.api.v1.runs.publish_canvas_event", _pub)
    monkeypatch.setattr(
        "app.orchestration.agent_runner.acquire_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.renew_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.release_run_lease", lambda *_a, **_k: _async_val(None)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.is_run_cancelled", lambda _r: _async_val(False)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.get_canvas_presence_entries", lambda _c: _async_val([])
    )
    monkeypatch.setattr("app.api.v1.runs.is_run_lease_held", lambda *_a, **_k: _async_val(False))

    # 5a. Multi-query Rank Round-Robin merge & graceful HTTP 500 fetch
    merged = merge_search_results_round_robin(
        [
            [
                {"url": "https://a.com/1", "title": "A1"},
                {"url": "https://shared.com/x", "title": "Shared"},
            ],
            [
                {"url": "https://b.com/1", "title": "B1"},
                {"url": "https://shared.com/x", "title": "SharedDup"},
                {"url": "https://b.com/2", "title": "B2"},
            ],
        ]
    )
    assert [m["url"] for m in merged] == [
        "https://a.com/1",
        "https://b.com/1",
        "https://shared.com/x",
        "https://b.com/2",
    ]

    orig_client = httpx.AsyncClient

    def _fetch_500_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return orig_client(
            *args,
            transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="upstream error")),
            **kwargs,
        )

    monkeypatch.setattr("app.providers.deepseek.search.httpx.AsyncClient", _fetch_500_client)
    empty_page, fetch_cost = await call_deepseek_fetch_api(
        api_key="sk-test", url="https://unreachable.example.com/article"
    )
    assert empty_page["content"] == "" and fetch_cost == 0.0
    monkeypatch.setattr(httpx, "AsyncClient", orig_client)

    # 5b. Rich `ui_action("ask_specs")` & `ui_action("present_deliverables")` + multi-query `web_search_tool`
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rich.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.api.v1.runs.get_session_factory", lambda: maker)

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "store")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test")

    async def _fake_search_api(**kwargs: Any) -> tuple[list[dict[str, Any]], float]:
        q = kwargs["query"]
        return (
            [
                {
                    "title": f"Hit-{q}",
                    "url": f"https://example.com/{q}",
                    "site": "example.com",
                    "date": "2026-12-01",
                    "score": 0.95,
                    "snippet": f"snip-{q}",
                    "summary": f"sum-{q}",
                }
            ],
            0.005,
        )

    monkeypatch.setattr(
        "app.agents.tools.search_tools.call_deepseek_search_api", _fake_search_api
    )

    try:
        async with maker() as db:
            cvs = Canvas(title="未命名画布")
            db.add(cvs)
            await db.flush()
            hero1 = CanvasNode(canvas_id=cvs.id, node_type="image", title="主视觉海报", status="done")
            hero2 = CanvasNode(canvas_id=cvs.id, node_type="video", title="成片预告", status="done")
            db.add_all([hero1, hero2])
            await db.commit()

            aliases = AliasRegistry([hero1, hero2])
            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=models,
                storage=storage,
                run_id="run_ui_1",
                web_search_enabled=True,
                goal="赛博短片制作",
                aliases=aliases,
            )
            ctx = _dummy_run_ctx(deps)

            ws_out = await web_search_tool(ctx, queries=["赛博朋克配色", "雨夜霓虹运镜"], count=3)
            assert "https://example.com/赛博朋克配色" in ws_out
            assert "https://example.com/雨夜霓虹运镜" in ws_out
            assert deps.cost.tools_cny == 0.01

            spec_out = await ui_action(
                ctx,
                kind="ask_specs",
                questions=[
                    {
                        "id": "ratio",
                        "header": "画幅比例",
                        "question": "请选择成片画幅比例",
                        "multi_select": False,
                        "options": [
                            {"label": "16:9 横屏 (推荐)", "description": "适合桌面与影院宽屏"},
                            {"label": "9:16 竖屏", "description": "适合短视频平台"},
                        ],
                    }
                ],
            )
            assert "规格确认卡片" in spec_out
            assert any(
                a["action"] == "ask_specs" and a["questions"][0]["id"] == "ratio"
                for a in deps.client_actions
            )

            deliv_out = await ui_action(
                ctx,
                kind="present_deliverables",
                targets=[aliases.alias_of(hero1.id), aliases.alias_of(hero2.id)],
            )
            assert "最终成片交付卡片" in deliv_out
            assert any(
                a["action"] == "present_deliverables" and a["node_ids"] == [hero1.id, hero2.id]
                for a in deps.client_actions
            )

            # 5c. Auto 10-char CJK Canvas & Thread naming
            assert clean_generated_title('"**雨夜霓虹赛博短片**"') == "雨夜霓虹赛博短片"

            class _TitleLLM(LLMProvider):
                provider_name = "deepseek"

                def build_pydantic_ai_model(self, model_id: str) -> Any:
                    return model_id

                async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
                    assert req.params.get("reasoning_effort") == "none"
                    return TextGenerationResult(
                        provider="deepseek",
                        model_id=req.model_id,
                        text="**雨夜霓虹分镜策划**",
                    )

            title_reg = ModelRegistry(Settings(deepseek_api_key="sk-title"))
            title_reg.register_llm("deepseek", _TitleLLM())
            thd_gen = Thread(canvas_id=cvs.id, role="general", title="新对话")
            db.add(thd_gen)
            await db.commit()

            await run_auto_title_task(
                session_factory=maker,
                canvas_id=cvs.id,
                thread_id=thd_gen.id,
                first_message="帮我策划一套赛博雨夜霓虹广告分镜脚本",
                models=title_reg,
                update_canvas=True,
                update_thread=True,
            )
            await db.refresh(cvs)
            await db.refresh(thd_gen)
            assert cvs.title == "雨夜霓虹分镜策划"
            assert thd_gen.title == "雨夜霓虹分镜策划"
            assert any(et == "canvas.renamed" for et, _ in events)

            # 5d. `waiting_generation` live steer wakeup + interim reply + re-park + wrap-up effort downgrade
            gen_node = CanvasNode(canvas_id=cvs.id, node_type="video", title="渲染中镜头", status="queued")
            db.add(gen_node)
            await db.flush()
            wg_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd_gen.id,
                goal="生成全套宣传片",
                status="waiting_generation",
                state={
                    "messages_json": ModelMessagesTypeAdapter.dump_json(
                        [
                            ModelRequest(parts=[UserPromptPart(content="生成全套宣传片")]),
                            ModelResponse(
                                parts=[
                                    ToolCallPart(
                                        tool_name="await_generations",
                                        args={},
                                        tool_call_id="tc_aw_1",
                                    )
                                ]
                            ),
                        ]
                    ).decode("utf-8"),
                    "queued_steers": [{"message_id": "m_st_1", "content": "顺便问下大概还要多久？"}],
                    "pending_wake_reason": "user_steer",
                },
            )
            db.add(wg_run)
            await db.flush()
            live_task = TaskItem(
                run_id=wg_run.id,
                canvas_id=cvs.id,
                target_node_id=gen_node.id,
                title="渲染中镜头",
                instruction="rain",
                assigned_agent="video_agent",
                status="running",
                result_payload={"estimated_cny": 2.5},
            )
            db.add(live_task)
            await db.flush()
            wg_run.state = {**dict(wg_run.state), "active_generation_task_ids": [live_task.id]}
            await db.commit()

            seen_steer_prompt: list[str] = []

            def _steer_reply_model(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                seen_steer_prompt.append(str(msgs[-1].parts))
                return ModelResponse(
                    parts=[TextPart(content="视频仍在后台生成中，预计还需约 1 分钟，完成后我会自动审片！")]
                )

            steer_res = await run_canvas_agent_session(
                db=db,
                run=wg_run,
                models=models,
                storage=storage,
                allow_sandbox=True,
                override_model=FunctionModel(_steer_reply_model),
            )
            # Automatically emits interim assistant message AND re-parks in `waiting_generation`!
            assert steer_res["status"] == "waiting_generation"
            assert any("用户在后台生成等待期间发来新指令" in p for p in seen_steer_prompt)
            interim_msgs = list(
                (
                    await db.scalars(
                        select(Message).where(
                            Message.thread_id == thd_gen.id, Message.sender_role == "assistant"
                        )
                    )
                ).all()
            )
            assert len(interim_msgs) == 1
            assert "视频仍在后台生成中" in interim_msgs[0].content

            # Wrap-up effort downgrade check (`thinking_effort="auto"` -> step 2 uses `"low"`)
            idle_img = CanvasNode(canvas_id=cvs.id, node_type="image", title="单步海报", status="idle")
            db.add(idle_img)
            await db.flush()
            wrap_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd_gen.id,
                goal="策划全套三幕故事短片方案并先生成一张概念海报",
                status="planning",
                state={"run_config": {"thinking_effort": "auto", "generation_mode": "auto"}},
            )
            db.add(wrap_run)
            await db.commit()

            efforts_by_step: list[Any] = []
            idle_alias = AliasRegistry([hero1, hero2, gen_node, idle_img]).alias_of(idle_img.id)

            def _wrapup_model(_msgs: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                efforts_by_step.append((info.model_settings or {}).get("openai_reasoning_effort"))
                if len(efforts_by_step) == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="generate",
                                args={"items": [{"target": idle_alias, "prompt": "概念图"}]},
                                tool_call_id="tc_wrap_g1",
                            )
                        ]
                    )
                return ModelResponse(parts=[TextPart(content="概念海报已提交后台生成！")])

            wrap_res = await run_canvas_agent_session(
                db=db,
                run=wrap_run,
                models=models,
                storage=storage,
                allow_sandbox=True,
                override_model=FunctionModel(_wrapup_model),
            )
            assert wrap_res["status"] == "completed"
            assert efforts_by_step[-1] == "low"

        # 5e. HTTP Endpoint: Live `waiting_generation` wakeup & `DELETE .../steers/{message_id}` recall
        enqueued_jobs: list[tuple[Any, ...]] = []

        class _FakePool:
            async def enqueue_job(self, *args: Any, **_kwargs: Any) -> None:
                enqueued_jobs.append(args)

        monkeypatch.setattr("app.api.v1.runs.get_arq_pool", lambda: _async_val(_FakePool()))

        async def _override_db() -> AsyncIterator[Any]:
            async with maker() as s:
                yield s

        app.dependency_overrides[get_db] = _override_db
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            reg_r = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "SteerUser", "username": "steeru01", "password": "password123"},
            )
            assert reg_r.status_code == 201
            token = reg_r.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            await client.put(
                "/api/v1/settings/providers",
                headers=headers,
                json={"deepseek_api_key": "sk-steer-user"},
            )
            c_res = await client.post(
                "/api/v1/canvases",
                headers=headers,
                json={"title": "Steer Canvas", "seed_starter_node": False},
            )
            cid = c_res.json()["id"]

            # Start initial run (stays in `planning` since fake pool doesn't execute worker)
            r_start = await client.post(
                f"/api/v1/canvases/{cid}/runs",
                headers=headers,
                json={"message": "第一条任务指令"},
            )
            assert r_start.status_code == 202
            rid = r_start.json()["run_id"]

            # Queue a steer while `planning` -> status=="queued"
            r_steer = await client.post(
                f"/api/v1/canvases/{cid}/runs",
                headers=headers,
                json={"message": "我要撤回的插话内容"},
            )
            assert r_steer.status_code == 202
            assert r_steer.json()["status"] == "queued"
            steer_ev = next(d for t, d in reversed(events) if t == "run.steer.queued")
            steer_mid = steer_ev["message_id"]

            # Recall/delete the queued steer -> 200 + `run.steer.removed` + Message deleted!
            del_res = await client.delete(
                f"/api/v1/canvases/{cid}/runs/{rid}/steers/{steer_mid}",
                headers=headers,
            )
            assert del_res.status_code == 200
            assert del_res.json()["ok"] is True
            assert del_res.json()["content"] == "我要撤回的插话内容"
            assert any(t == "run.steer.removed" and d["message_id"] == steer_mid for t, d in events)

            # Deleting a second time (already removed/drained) -> 409 Conflict!
            del_again = await client.delete(
                f"/api/v1/canvases/{cid}/runs/{rid}/steers/{steer_mid}",
                headers=headers,
            )
            assert del_again.status_code == 409

            # Transition run to `waiting_generation` (unleased) -> new steer wakes it to `running`!
            async with maker() as sdb:
                ar_obj = await sdb.get(AgentRun, rid)
                assert ar_obj is not None
                ar_obj.status = "waiting_generation"
                await sdb.commit()

            enqueued_jobs.clear()
            wake_res = await client.post(
                f"/api/v1/canvases/{cid}/runs",
                headers=headers,
                json={"message": "等待生成期间唤醒我"},
            )
            assert wake_res.status_code == 202
            assert wake_res.json()["status"] == "running"
            assert any(j[0] == "job_run_reception" and j[3] == "user_steer" for j in enqueued_jobs)
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_crash_recovery_idempotency_and_context_overflow_retry(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.agents.canvas_agent.publish_canvas_event", lambda *_a, **_k: _async_val("1-0")
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.publish_canvas_event", lambda *_a, **_k: _async_val("1-0")
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.acquire_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.renew_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.release_run_lease", lambda *_a, **_k: _async_val(None)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.is_run_cancelled", lambda _r: _async_val(False)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.get_canvas_presence_entries", lambda _c: _async_val([])
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'crash_ovf.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "store")))
    models = get_registry_for_credentials(deepseek_api_key="")

    try:
        async with maker() as db:
            cvs = Canvas(title="Crash & Overflow")
            db.add(cvs)
            await db.flush()
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()

            # 1) Crash recovery repairs dangling tool calls with `TOOL_ALREADY_EXECUTED` vs `TOOL_OUTCOME_UNKNOWN`
            dangling_hist = ModelMessagesTypeAdapter.dump_json(
                [
                    ModelRequest(parts=[UserPromptPart(content="建节点并生成")]),
                    ModelResponse(
                        parts=[
                            ToolCallPart(tool_name="canvas_ops", args={}, tool_call_id="tc_done"),
                            ToolCallPart(tool_name="generate", args={}, tool_call_id="tc_unknown"),
                        ]
                    ),
                ]
            ).decode("utf-8")
            crash_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="建节点并生成",
                status="running",
                state={
                    "messages_json": dangling_hist,
                    "executed_tool_calls": {"tc_done": "新建 1 项画布节点"},
                },
            )
            db.add(crash_run)
            await db.commit()

            observed_dangling: list[str] = []

            def _crash_resume_model(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                for m in msgs:
                    if isinstance(m, ModelRequest):
                        for p in m.parts:
                            if isinstance(p, ToolReturnPart):
                                observed_dangling.append(str(p.content))
                return ModelResponse(parts=[TextPart(content="已核对黑板状态并安全完成恢复。")])

            res_crash = await run_canvas_agent_session(
                db=db,
                run=crash_run,
                models=models,
                storage=storage,
                resume_reason="crash_recovery",
                allow_sandbox=True,
                override_model=FunctionModel(_crash_resume_model),
            )
            assert res_crash["status"] == "completed"
            assert any("TOOL_ALREADY_EXECUTED" in s for s in observed_dangling)
            assert any("TOOL_OUTCOME_UNKNOWN" in s for s in observed_dangling)

            # 2) Context overflow error triggers forced compaction + seamless retry!
            for idx in range(6):
                db.add(Message(thread_id=thd.id, sender_role="user", content=f"历史提问 {idx} " * 80))
                db.add(
                    Message(
                        thread_id=thd.id, sender_role="assistant", content=f"历史回答 {idx} " * 80
                    )
                )
            ovf_run = AgentRun(
                canvas_id=cvs.id, thread_id=thd.id, goal="继续推进当前方案", status="planning"
            )
            db.add(ovf_run)
            await db.commit()

            ovf_calls = {"n": 0}

            def _overflow_then_ok(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                ovf_calls["n"] += 1
                if ovf_calls["n"] == 1:
                    raise RuntimeError("Error code: 400 - context_length_exceeded: prompt is too long")
                return ModelResponse(parts=[TextPart(content="自动压缩上下文后已成功恢复回复！")])

            res_ovf = await run_canvas_agent_session(
                db=db,
                run=ovf_run,
                models=models,
                storage=storage,
                allow_sandbox=True,
                override_model=FunctionModel(_overflow_then_ok),
            )
            assert res_ovf["status"] == "completed"
            assert ovf_calls["n"] == 2
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. Adversarial Review Regression Suite (ImageUrl Offload, Titles, ASR, Steers & Attachments)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adversarial_review_regressions(tmp_path: Path, monkeypatch) -> None:
    # 6a. `ImageUrl` quantum-of-4 offloading alongside `BinaryContent`
    url_imgs = [ImageUrl(url=f"https://cdn.example.com/img_{i}.jpg") for i in range(10)]
    url_msgs: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart(content=["审看 10 张外链图", *url_imgs])])
    ]
    pruned_urls = prune_large_run_observations(url_msgs, max_obs_tokens=40_000)
    url_content = pruned_urls[0].parts[0].content  # type: ignore[attr-defined]
    rem_url_imgs = [x for x in url_content if isinstance(x, ImageUrl)]
    offloaded_placeholders = [x for x in url_content if isinstance(x, str) and "归档省流" in x]
    assert len(rem_url_imgs) == 6
    assert rem_url_imgs[0].url == "https://cdn.example.com/img_4.jpg"
    assert len(offloaded_placeholders) == 4

    # Pass-2 observation shrink reaches (900, 400) even for items shrunk in Pass 1
    bulky_obs = [
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="inspect",
                    content=f"HEAD_{i}_" + ("a" * 10_000) + f"_TAIL_{i}",
                    tool_call_id=f"tc_b_{i}",
                )
            ]
        )
        for i in range(12)
    ]
    pruned_p2 = prune_large_run_observations(bulky_obs, max_obs_tokens=12_000)
    p2_first = pruned_p2[0].parts[0].content  # type: ignore[attr-defined]
    assert len(p2_first) < 1500
    assert "HEAD_0_" in p2_first and "_TAIL_0" in p2_first

    # 6b. `is_untitled_canvas_name` covers traditional CJK & numbered variants
    assert is_untitled_canvas_name("未命名画布") is True
    assert is_untitled_canvas_name("未命名畫布") is True
    assert is_untitled_canvas_name("未命名画布 2") is True
    assert is_untitled_canvas_name("Untitled Canvas") is True
    assert is_untitled_canvas_name("Untitled Canvas 2") is True
    assert is_untitled_canvas_name("") is True
    assert is_untitled_canvas_name("赛博霓虹概念设计") is False

    # 6c. Colon-less `"deepseek-tts"` / `"deepseek-flash"` credential checks
    volc_only_reg = get_registry_for_credentials(
        deepseek_api_key="", ark_api_key="ark-1", speech_api_key="sp-1"
    )
    with pytest.raises(RuntimeError, match="DeepSeek"):
        assert_registry_can_generate(volc_only_reg, modality="audio", model_spec="deepseek-tts")
    with pytest.raises(RuntimeError, match="DeepSeek"):
        assert_registry_can_generate(volc_only_reg, modality="text", model_spec="deepseek-flash")

    volc_only_user = User(username="volcu", nickname="Volc", password_hash="x")
    from app.core.user_credentials import apply_user_credentials_patch

    apply_user_credentials_patch(
        volc_only_user,
        {"volcengine_ark_api_key": "ark-1", "volcengine_speech_api_key": "sp-1"},
    )
    with pytest.raises(HTTPException) as exc_info:
        require_user_credentials_for_generation(
            volc_only_user, modality="audio", model_spec="deepseek-tts"
        )
    assert exc_info.value.status_code == 400
    assert "DeepSeek" in str(exc_info.value.detail)

    # 6d. `DeepSeekAudioProvider` HTTP-200 JSON error guard on `stream_transcribe` & `sample_rate` clamping
    asr_state: dict[str, Any] = {"return_error": True, "wav_sr": 0}

    def _asr_mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/tools/asr"
        raw_body = request.content
        riff_pos = raw_body.find(b"RIFF")
        assert riff_pos >= 0
        asr_state["wav_sr"] = struct.unpack_from("<I", raw_body, riff_pos + 24)[0]
        if asr_state["return_error"]:
            return httpx.Response(200, json={"error": {"message": "audio corrupt"}})
        return httpx.Response(200, json={"text": "采样率钳制成功"})

    orig_async_client = httpx.AsyncClient
    mock_transport = httpx.MockTransport(_asr_mock_handler)

    def _patched_asr_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return orig_async_client(*args, transport=mock_transport, **kwargs)

    monkeypatch.setattr("app.providers.deepseek.audio.httpx.AsyncClient", _patched_asr_client)
    ds_audio = DeepSeekAudioProvider(Settings(deepseek_api_key="sk-asr"))

    async def _one_chunk() -> AsyncIterator[bytes]:
        yield b"\x01\x00" * 800

    with pytest.raises(RuntimeError, match="audio corrupt"):
        _ = [
            ch
            async for ch in ds_audio.stream_transcribe(
                _one_chunk(), audio_format="pcm", sample_rate=192000
            )
        ]
    assert asr_state["wav_sr"] == 48000  # Clamped from 192000 -> 48000!

    asr_state["return_error"] = False
    ok_chunks = [
        ch
        async for ch in ds_audio.stream_transcribe(
            _one_chunk(), audio_format="pcm", sample_rate=2000
        )
    ]
    assert asr_state["wav_sr"] == 8000  # Clamped from 2000 -> 8000!
    assert ok_chunks[0].text == "采样率钳制成功"
    monkeypatch.setattr(httpx, "AsyncClient", orig_async_client)

    # 6e. Steer completion race (`P0-B1`), recalled steer wakeup (`P0-B2`), attachment dedup (`P0-Cross2`)
    #     & mid-run overflow intra-run tool preservation (`P1-B4`)
    monkeypatch.setattr(
        "app.agents.canvas_agent.publish_canvas_event", lambda *_a, **_k: _async_val("1-0")
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.publish_canvas_event", lambda *_a, **_k: _async_val("1-0")
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.acquire_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.renew_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.release_run_lease", lambda *_a, **_k: _async_val(None)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.is_run_cancelled", lambda _r: _async_val(False)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.get_canvas_presence_entries", lambda _c: _async_val([])
    )

    woke_jobs: list[tuple[Any, ...]] = []

    class _WakePool:
        async def enqueue_job(self, *args: Any, **_kwargs: Any) -> None:
            woke_jobs.append(args)

    monkeypatch.setattr("app.orchestration.task_executor.get_arq_pool", lambda: _async_val(_WakePool()))

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'adv_reg.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)

    png_buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(120, 40, 200)).save(png_buf, format="PNG")
    store = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://localhost:8000/static/storage",
            deepseek_api_key="sk-test",
        )
    )
    models = ModelRegistry(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://localhost:8000/static/storage",
            deepseek_api_key="sk-test",
        )
    )

    try:
        async with maker() as db:
            cvs = Canvas(title="未命名畫布")
            db.add(cvs)
            await db.flush()
            stored_att = await store.put_bytes(
                png_buf.getvalue(),
                object_key=f"canvas/{cvs.id}/att.png",
                content_type="image/png",
            )
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()

            # P0-B2: Recalled steer (`queued_steers=[]`) on `user_steer` re-parks WITHOUT running LLM on `run.goal`
            t_node = CanvasNode(canvas_id=cvs.id, node_type="image", title="后台海报", status="queued")
            db.add(t_node)
            await db.flush()
            recalled_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="绝不能被重复注入的原始目标",
                status="running",
                state={
                    "messages_json": ModelMessagesTypeAdapter.dump_json(
                        [ModelRequest(parts=[UserPromptPart(content="初始目标")])]
                    ).decode("utf-8"),
                    "queued_steers": [],
                },
            )
            db.add(recalled_run)
            await db.flush()
            bg_task = TaskItem(
                run_id=recalled_run.id,
                canvas_id=cvs.id,
                target_node_id=t_node.id,
                title="后台海报",
                instruction="poster",
                assigned_agent="image_agent",
                status="running",
            )
            db.add(bg_task)
            await db.flush()
            recalled_run.state = {**dict(recalled_run.state), "active_generation_task_ids": [bg_task.id]}
            await db.commit()

            llm_called = {"count": 0}

            def _should_not_run(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
                llm_called["count"] += 1
                return ModelResponse(parts=[TextPart(content="unexpected")])

            rec_res = await run_canvas_agent_session(
                db=db,
                run=recalled_run,
                models=models,
                storage=store,
                resume_reason="user_steer",
                allow_sandbox=True,
                override_model=FunctionModel(_should_not_run),
            )
            assert rec_res["status"] == "waiting_generation"
            assert llm_called["count"] == 0

            # P0-B1: Background task finishes (`completed`) DURING `user_steer` -> transitions to `generation_done`!
            recalled_run.state = {
                **dict(recalled_run.state),
                "queued_steers": [{"message_id": "m_race", "content": "顺便改一下标题思路"}],
                "pending_wake_reason": "user_steer",
                "active_generation_task_ids": [bg_task.id],
            }
            await db.commit()

            async def _finish_bg_during_steer(
                _msgs: list[ModelMessage], _info: AgentInfo
            ) -> ModelResponse:
                bg_task.status = "completed"
                t_node.status = "done"
                t_node.output = {"url": stored_att.public_url, "mime_type": "image/png"}
                await db.commit()
                return ModelResponse(parts=[TextPart(content="收到补充思路，马上审看刚生成的图片！")])

            woke_jobs.clear()
            race_res = await run_canvas_agent_session(
                db=db,
                run=recalled_run,
                models=models,
                storage=store,
                resume_reason="user_steer",
                allow_sandbox=True,
                override_model=FunctionModel(_finish_bg_during_steer),
            )
            assert race_res["status"] == "waiting_generation"
            assert any(j[0] == "job_run_reception" and j[3] == "generation_done" for j in woke_jobs)

            # P0-Cross2: Canvas-backed attachment deduplication + transient attachment perception
            att_canvas_node = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="用户上传参考图",
                status="done",
                output={"url": stored_att.public_url, "mime_type": "image/png"},
            )
            db.add(att_canvas_node)
            await db.flush()
            att_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="参考我刚上传的两张图片设计海报",
                status="planning",
                state={
                    "run_config": {
                        "model": "deepseek-flash",
                        "attachments": [
                            {
                                "name": "ref1.png",
                                "node_id": att_canvas_node.id,
                                "url": stored_att.public_url,
                                "mime_type": "image/png",
                            },
                            {
                                "name": "transient_ref2.png",
                                "node_id": "nod_not_yet_on_canvas",
                                "url": stored_att.public_url,
                                "mime_type": "image/png",
                            },
                        ],
                    }
                },
            )
            db.add(att_run)
            await db.commit()

            captured_att_parts: list[Any] = []

            def _att_inspect_model(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                captured_att_parts.extend(msgs[-1].parts)
                return ModelResponse(parts=[TextPart(content="已看清两张参考图！")])

            att_res = await run_canvas_agent_session(
                db=db,
                run=att_run,
                models=models,
                storage=store,
                allow_sandbox=True,
                override_model=FunctionModel(_att_inspect_model),
            )
            assert att_res["status"] == "completed"
            up_content = captured_att_parts[0].content
            assert isinstance(up_content, list)
            prompt_str = str(up_content[0])
            inline_bins = [x for x in up_content if isinstance(x, BinaryContent)]
            assert "已在画布创建参考节点" in prompt_str
            assert "无需重复调用 create_node" in prompt_str
            assert "create_node(attachment_index=1)" in prompt_str
            assert "create_node(attachment_index=0)" not in prompt_str
            assert len(inline_bins) == 2  # BOTH canvas-backed AND transient attachment perceived!

            # P1-B4: Mid-run `context_length_exceeded` after Step 1 tool call preserves intra-run history
            for idx in range(5):
                db.add(Message(thread_id=thd.id, sender_role="user", content=f"长历史提问 {idx} " * 90))
                db.add(
                    Message(
                        thread_id=thd.id, sender_role="assistant", content=f"长历史回答 {idx} " * 90
                    )
                )
            mid_ovf_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="先新建一个文本节点再回复我",
                status="planning",
            )
            db.add(mid_ovf_run)
            await db.commit()

            mid_step = {"n": 0, "saw_tool_return_on_retry": False, "goal_occurrences_on_retry": 0}

            def _mid_overflow_model(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                mid_step["n"] += 1
                if mid_step["n"] == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="canvas_ops",
                                args={
                                    "ops": [
                                        {
                                            "op": "create_node",
                                            "node_type": "text",
                                            "title": "不许重复创建的脚本卡",
                                            "text": "第一幕正文",
                                        }
                                    ]
                                },
                                tool_call_id="tc_mid_ovf_1",
                            )
                        ]
                    )
                if mid_step["n"] == 2:
                    raise RuntimeError("400 context_length_exceeded: maximum context length")
                for m in msgs:
                    if isinstance(m, ModelRequest):
                        for p in m.parts:
                            if isinstance(p, ToolReturnPart) and "不许重复创建的脚本卡" in str(
                                p.content
                            ):
                                mid_step["saw_tool_return_on_retry"] = True
                            if isinstance(p, UserPromptPart) and "先新建一个文本节点再回复我" in str(
                                p.content
                            ):
                                mid_step["goal_occurrences_on_retry"] += 1
                return ModelResponse(parts=[TextPart(content="压缩后基于已有节点直接完成收尾！")])

            mid_res = await run_canvas_agent_session(
                db=db,
                run=mid_ovf_run,
                models=models,
                storage=store,
                allow_sandbox=True,
                override_model=FunctionModel(_mid_overflow_model),
            )
            assert mid_res["status"] == "completed"
            assert mid_step["saw_tool_return_on_retry"] is True
            assert mid_step["goal_occurrences_on_retry"] == 1
    finally:
        await engine.dispose()
