"""Tests for pluggable StorageProvider, multi-vendor ModelRegistry, and Volcengine adapters."""

from __future__ import annotations

import gzip
import json
import struct
from typing import Any

import pytest

from app.core.config import Settings
from app.providers.base import (
    AudioGenerationRequest,
    ImageGenerationRequest,
    VideoGenerationRequest,
)
from app.providers.registry import ModelRegistry, parse_model_spec
from app.providers.volcengine.audio import (
    VolcengineAudioProvider,
    decode_sauc_response,
    encode_sauc_audio_frame,
    encode_sauc_full_request,
)
from app.providers.volcengine.image import VolcengineImageProvider
from app.providers.volcengine.video import VolcengineVideoProvider
from app.storage.factory import list_storage_providers
from app.storage.local import LocalStorageProvider


def test_parse_model_spec() -> None:
    provider, model_id = parse_model_spec("volcengine:doubao-seed-2-1-pro-260915")
    assert provider == "volcengine"
    assert model_id == "doubao-seed-2-1-pro-260915"

    with pytest.raises(ValueError):
        parse_model_spec("invalid-spec-without-colon")


def test_model_registry_defaults_match_volcengine_docs() -> None:
    from pydantic_ai.models.openai import OpenAIResponsesModel

    from app.providers.deepseek import normalize_deepseek_effort

    settings = Settings()
    registry = ModelRegistry(settings)

    # Agent LLM defaults to official DeepSeek `deepseek-flash` over Responses API
    agent_llm, agent_id = registry.resolve_agent_llm()
    assert agent_llm.provider_name == "deepseek"
    assert agent_id == "deepseek-flash"
    assert isinstance(agent_llm.build_pydantic_ai_model(agent_id), OpenAIResponsesModel)

    pro_llm, pro_id = registry.resolve_agent_llm("deepseek-v4-pro")
    assert pro_llm.provider_name == "deepseek"
    assert pro_id == "deepseek-v4-pro"

    assert normalize_deepseek_effort(None) == "high"
    assert normalize_deepseek_effort("none") == "none"
    assert normalize_deepseek_effort("low") == "low"
    assert normalize_deepseek_effort("high") == "high"
    assert normalize_deepseek_effort("max") == "max"
    assert normalize_deepseek_effort("off") == "none"
    assert normalize_deepseek_effort("fast") == "low"
    assert normalize_deepseek_effort("expert") == "high"

    # Unified Canvas Agent keeps identical Zone 1 system_prompt & 12 tool schemas across web_search toggles
    # so DeepSeek KV prefix cache never invalidates mid-conversation!
    from app.agents.canvas_agent import build_unified_canvas_agent
    from app.core.pricing import calculate_deepseek_cost_cny
    from app.providers.deepseek.llm import resolve_adaptive_deepseek_effort

    assert resolve_adaptive_deepseek_effort("auto", goal="帮我排一下版") == "low"
    assert resolve_adaptive_deepseek_effort("auto", goal="策划一套三幕分镜脚本与首尾帧视频方案") == "high"
    assert resolve_adaptive_deepseek_effort("auto", goal="复杂方案", is_wrapup_step=True) == "low"
    assert resolve_adaptive_deepseek_effort("max", goal="排个版") == "max"
    assert resolve_adaptive_deepseek_effort("none", goal="策划全套方案") == "none"

    agent_no_ws = build_unified_canvas_agent(
        registry, model_spec="deepseek-flash", thinking_effort="high", web_search=False
    )
    agent_with_ws = build_unified_canvas_agent(
        registry, model_spec="deepseek-flash", thinking_effort="low", web_search=True
    )
    assert "web_search" in agent_no_ws._function_toolset.tools
    assert "web_search" in agent_with_ws._function_toolset.tools
    assert "web_fetch" in agent_with_ws._function_toolset.tools
    assert "mcp_call" in agent_no_ws._function_toolset.tools
    assert len(agent_no_ws._function_toolset.tools) == 13
    assert len(agent_with_ws._function_toolset.tools) == 13
    assert agent_no_ws._system_prompts == agent_with_ws._system_prompts
    assert (
        calculate_deepseek_cost_cny(
            "deepseek-flash",
            input_tokens=100_000,
            cache_read_tokens=80_000,
            output_tokens=1_000,
        )
        > 0
    )

    # Direct Text Node LLM defaults to Volcengine Doubao Seed
    volc_llm, llm_id = registry.resolve_llm()
    assert volc_llm.provider_name == "volcengine"
    assert llm_id == "doubao-seed-2-1-pro-260915"

    oai_llm, oai_id = registry.resolve_llm("openai:gpt-4o")
    assert oai_llm.provider_name == "openai"
    assert oai_id == "gpt-4o"

    img_provider, img_id = registry.resolve_image()
    vid_provider, vid_id = registry.resolve_video()
    aud_provider, aud_id = registry.resolve_audio()
    assert img_provider.provider_name == "volcengine"
    assert img_id == "doubao-seedream-5-5-261028"
    assert vid_provider.provider_name == "volcengine"
    assert vid_id == "doubao-seedance-2-5-260628"
    assert aud_provider.provider_name == "volcengine"
    assert aud_id == "seed-audio-1.0"


def test_seedream_5_5_transparent_rgba_enforces_png() -> None:
    provider = VolcengineImageProvider(Settings())
    kwargs = provider.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-5-261028",
            prompt="透明亚克力贴纸",
            output_format="jpeg",
            background="transparent",
        )
    )
    assert kwargs["output_format"] == "png"
    assert kwargs["background"] == "transparent"
    assert kwargs["size"] == "2K"

    wide_kwargs = provider.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-5-261028",
            prompt="宽银幕雨夜街景",
            size="2K",
            ratio="16:9",
        )
    )
    assert wide_kwargs["size"] == "2816x1584"

    tall_kwargs = provider.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-5-261028",
            prompt="竖版手机海报",
            size="4K",
            ratio="9:16",
        )
    )
    assert tall_kwargs["size"] == "2160x3840"


def test_seedance_2_5_guardrails() -> None:
    provider = VolcengineVideoProvider(Settings())

    # First-frame task must enforce ratio="adaptive"
    frame_kwargs = provider.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="镜头推进",
            first_frame_url="https://example.com/frame1.png",
            ratio="16:9",
        )
    )
    assert frame_kwargs["ratio"] == "adaptive"

    # Video edit task must enforce ratio="adaptive" and duration=-1
    edit_kwargs = provider.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="修改 @video1 中的背景为雪景",
            reference_video_urls=["https://example.com/v1.mp4"],
            omni_reference_task_type="edit",
            ratio="16:9",
            duration_seconds=10,
            output_format="mov",
        )
    )
    assert edit_kwargs["ratio"] == "adaptive"
    assert edit_kwargs["duration"] == -1
    assert edit_kwargs["extra_body"]["omni_reference_task_type"] == "edit"
    assert edit_kwargs["extra_body"]["output_format"] == "mov"


def test_doubao_audio_payload_and_mutual_exclusion() -> None:
    provider = VolcengineAudioProvider(Settings())
    payload = provider.build_audio_create_payload(
        AudioGenerationRequest(
            model_id="seed-audio-1.0",
            text="海浪声中，低沉男声说道：出发吧。",
            voice_id="zh_male_demo",
            audio_format="mp3",
        )
    )
    assert payload["model"] == "seed-audio-1.0"
    assert payload["references"] == [{"speaker": "zh_male_demo"}]

    with pytest.raises(ValueError, match="does not allow mixing image reference"):
        provider.build_audio_create_payload(
            AudioGenerationRequest(
                model_id="seed-audio-1.0",
                text="test",
                voice_id="spk_1",
                reference_image_url="https://example.com/a.png",
            )
        )


def test_sauc_v3_binary_frame_codec() -> None:
    full_frame = encode_sauc_full_request(1, {"request": {"model_name": "bigmodel"}})
    assert full_frame[0] == 0x11
    assert full_frame[1] == 0x11

    last_audio = encode_sauc_audio_frame(5, b"\x00\x01\x02\x03", is_last=True)
    assert last_audio[1] == 0x23  # CLIENT_AUDIO_ONLY | NEG_WITH_SEQUENCE
    assert struct.unpack(">i", last_audio[4:8])[0] == -5

    # Construct a mock SERVER_FULL_RESPONSE with gzipped JSON & last_package flag
    body = gzip.compress(json.dumps({"result": {"text": "你好世界"}}).encode("utf-8"))
    mock_server_frame = bytes([0x11, 0x93, 0x11, 0x00]) + struct.pack(">i", 5) + struct.pack(">I", len(body)) + body
    decoded = decode_sauc_response(mock_server_frame)
    assert decoded["code"] == 0
    assert decoded["is_last_package"] is True
    assert decoded["payload_msg"]["result"]["text"] == "你好世界"


def test_storage_providers_registered() -> None:
    providers = list_storage_providers()
    assert {"local", "tos", "s3", "oss"}.issubset(set(providers))


@pytest.mark.asyncio
async def test_local_storage_put_and_delete(tmp_path) -> None:
    settings = Settings(
        storage_provider="local",
        storage_local_root=str(tmp_path),
        storage_public_base_url="http://localhost:8000/static/storage",
    )
    storage = LocalStorageProvider(settings)
    key = storage.build_object_key(category="test", filename="sample.png", content_type="image/png")
    stored = await storage.put_bytes(b"fake-png-bytes", object_key=key, content_type="image/png")

    assert stored.provider == "local"
    assert stored.size == len(b"fake-png-bytes")
    assert stored.public_url.endswith(key)
    assert (tmp_path / key).exists()

    await storage.delete(key)
    assert not (tmp_path / key).exists()


@pytest.mark.asyncio
async def test_multimodal_perception_bridge_and_node_cache(tmp_path, monkeypatch) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.agents.perception import perceive_media_nodes_for_agent
    from app.models import Base
    from app.models.canvas import Canvas, CanvasNode
    from app.models.user import User
    from app.providers.base import LLMProvider, TextGenerationRequest, TextGenerationResult

    db_file = tmp_path / "perception.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    settings = Settings(
        storage_provider="local",
        storage_local_root=str(tmp_path / "store"),
        storage_public_base_url="http://localhost:8000/static/storage",
        deepseek_api_key="sk-test-ds",
        volcengine_ark_api_key="ark-test-key",
    )
    storage = LocalStorageProvider(settings)

    import io
    import wave

    # Audio is decoded before any recognition request. Supply non-zero, decodable PCM.
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes((b"\x00\x20" * 20 + b"\x00\xe0" * 20) * 400)
    wav_bytes = buf.getvalue()

    calls: list[tuple[str, str]] = []

    class FakeLLM(LLMProvider):
        def __init__(self, name: str) -> None:
            self.provider_name = name

        def build_pydantic_ai_model(self, model_id: str):
            return model_id

        async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
            calls.append((self.provider_name, req.model_id))
            if req.image_urls:
                assert req.image_urls[0].startswith("data:image/png;base64,")
                return TextGenerationResult(
                    provider=self.provider_name,
                    model_id=req.model_id,
                    text="赛博朋克雨夜霓虹街景，蓝紫冷暖对比构图",
                )
            if req.video_urls:
                assert req.video_urls[0].startswith("data:video/mp4;base64,")
                return TextGenerationResult(
                    provider=self.provider_name,
                    model_id=req.model_id,
                    text="镜头缓慢向前推进穿过雨幕街道，主体转身回眸",
                )
            if req.audio_urls:
                assert req.audio_urls[0].startswith("data:audio/wav;base64,")
                return TextGenerationResult(
                    provider=self.provider_name,
                    model_id=req.model_id,
                    text="低沉男声旁白：这座城市从不入睡，配低频合成器氛围乐",
                )
            raise AssertionError("Unexpected generate_text request")

    registry = ModelRegistry(settings)
    registry.register_llm("deepseek", FakeLLM("deepseek"))
    registry.register_llm("volcengine", FakeLLM("volcengine"))

    try:
        async with factory() as db:
            user = User(username="u1", nickname="U1", password_hash="x")
            db.add(user)
            await db.flush()
            canvas = Canvas(user_id=user.id, title="多模态测试")
            db.add(canvas)
            await db.flush()

            img_obj = await storage.put_bytes(
                png_bytes, object_key=f"canvas/{canvas.id}/ref.png", content_type="image/png"
            )
            vid_obj = await storage.put_bytes(
                mp4_bytes, object_key=f"canvas/{canvas.id}/clip.mp4", content_type="video/mp4"
            )
            aud_obj = await storage.put_bytes(
                wav_bytes, object_key=f"canvas/{canvas.id}/voice.wav", content_type="audio/wav"
            )

            img_node = CanvasNode(
                id="nod_img",
                canvas_id=canvas.id,
                node_type="image",
                title="参考海报",
                output={"url": img_obj.public_url, "mime_type": "image/png"},
            )
            vid_node = CanvasNode(
                id="nod_vid",
                canvas_id=canvas.id,
                node_type="video",
                title="参考运镜",
                output={"url": vid_obj.public_url, "mime_type": "video/mp4"},
            )
            aud_node = CanvasNode(
                id="nod_aud",
                canvas_id=canvas.id,
                node_type="audio",
                title="参考旁白",
                output={"url": aud_obj.public_url, "mime_type": "audio/wav"},
            )
            db.add_all([img_node, vid_node, aud_node])
            await db.commit()

            # 1. `deepseek-flash` gets raw BinaryContent for Image (0 caption LLM calls!),
            #    while Video & Audio are bridged once via Volcengine multimodal LLM and cached.
            bundle_flash = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[img_node, vid_node, aud_node],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
            )
            assert len(bundle_flash.binary_images) == 1
            assert bundle_flash.binary_images[0].media_type == "image/png"
            assert "镜头缓慢向前推进" in bundle_flash.context_block
            assert "这座城市从不入睡" in bundle_flash.context_block
            assert len(calls) == 2  # only video + audio called Volcengine!

            # 2. `deepseek-v4-pro` is text-only: receives 0 binary_images, bridges Image via
            #    `deepseek-flash` once, and reuses cached Video & Audio captions (0 repeat Volcengine calls!).
            calls.clear()
            bundle_pro = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[img_node, vid_node, aud_node],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-v4-pro",
            )
            assert bundle_pro.binary_images == []
            assert "赛博朋克雨夜霓虹街景" in bundle_pro.context_block
            assert "镜头缓慢向前推进" in bundle_pro.context_block
            assert "这座城市从不入睡" in bundle_pro.context_block
            assert calls == [("deepseek", "deepseek-flash")]

            # 3. Subsequent `deepseek-v4-pro` call hits node-level cache for ALL 3 nodes -> 0 API calls!
            calls.clear()
            bundle_pro_cached = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[img_node, vid_node, aud_node],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-v4-pro",
            )
            assert calls == []
            assert "赛博朋克雨夜霓虹街景" in bundle_pro_cached.context_block

            # A header without complete PCM must not reach the provider or inherit a stale transcript.
            damaged = await storage.put_bytes(
                wav_bytes[:-32], object_key=f"canvas/{canvas.id}/broken.wav", content_type="audio/wav"
            )
            broken = CanvasNode(
                id="broken",
                canvas_id=canvas.id,
                node_type="audio",
                title="损坏的旁白",
                output={"url": damaged.public_url, "mime_type": "audio/wav", "transcript": "旧版内容"},
            )
            db.add(broken)
            await db.flush()
            bad = await perceive_media_nodes_for_agent(
                db=db, nodes=[broken], models=registry, storage=storage, agent_model_spec="deepseek:deepseek-v4-pro"
            )
            assert "无法完整解码" in bad.context_block and "旧版内容" not in bad.context_block
            assert calls == []

            # 4. Unreachable public OSS/CDN URL fails closed with unreadable notice (no raw dead ImageUrl crash!),
            #    while reachable public URLs download & normalize into safe inline BinaryContent!
            from pydantic_ai import BinaryContent

            import app.agents.perception as _perc

            oss_node = CanvasNode(
                id="nod_oss_img",
                canvas_id=canvas.id,
                node_type="image",
                title="OSS公网图",
                output={"url": "https://lumen-assets.oss-cn-hangzhou.aliyuncs.com/demo.jpg"},
            )
            db.add(oss_node)
            await db.commit()

            # 4a. Unreachable external URL fails closed cleanly without leaking broken ImageUrl to DeepSeek
            async def _fake_unreachable(*args: Any, **kwargs: Any) -> _perc.LoadedMedia | None:
                return None

            monkeypatch.setattr(_perc, "_safe_fetch_http_media", _fake_unreachable)
            bundle_oss_dead = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[oss_node],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
            )
            assert bundle_oss_dead.binary_images == []
            assert _perc.MEDIA_UNREADABLE_NOTICE in bundle_oss_dead.context_block

            # 4b. Reachable external URL is downloaded & normalized into inline BinaryContent
            async def _fake_reachable(*args: Any, **kwargs: Any) -> _perc.LoadedMedia:
                return _perc.LoadedMedia(
                    mime_type="image/png",
                    url="https://lumen-assets.oss-cn-hangzhou.aliyuncs.com/demo.jpg",
                    size=len(png_bytes),
                    data=png_bytes,
                )

            monkeypatch.setattr(_perc, "_safe_fetch_http_media", _fake_reachable)
            bundle_oss_ok = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[oss_node],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
            )
            assert len(bundle_oss_ok.binary_images) == 1
            assert isinstance(bundle_oss_ok.binary_images[0], BinaryContent)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_tos_provider_legacy_local_fallback_and_safety(tmp_path) -> None:
    import io

    from app.storage.base import StorageObjectTooLargeError
    from app.storage.tos import VolcengineTOSProvider

    legacy_dir = tmp_path / "legacy_storage"
    legacy_file = legacy_dir / "users" / "u1" / "old.png"
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_file.write_bytes(b"LEGACY-PNG-BYTES")

    outside_file = tmp_path / "secret.txt"
    outside_file.write_bytes(b"TOP-SECRET")

    settings = Settings(
        storage_provider="tos",
        storage_local_root=str(legacy_dir),
        storage_public_base_url="http://localhost:8000/static/storage",
        tos_access_key="ak-test",
        tos_secret_key="sk-test",
        tos_bucket="lumen-media-dev",
        tos_region="cn-beijing",
        tos_endpoint="tos-cn-beijing.volces.com",
    )
    provider = VolcengineTOSProvider(settings)

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)
            self.content_length = len(payload)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def close(self) -> None:
            self._buf.close()

    class _FakeTosClient:
        def get_object(self, bucket: str, key: str) -> _FakeResp:
            if key == "users/u1/new.png":
                return _FakeResp(b"CLOUD-TOS-BYTES")
            raise RuntimeError("NoSuchKey")

    provider._client = _FakeTosClient()

    # 1. Cloud TOS hit takes priority over local disk
    assert await provider.get_bytes("users/u1/new.png") == b"CLOUD-TOS-BYTES"
    # 2. TOS miss falls back read-only to pre-migration local file
    assert await provider.get_bytes("users/u1/old.png") == b"LEGACY-PNG-BYTES"
    # 3. Missing from both TOS and local returns None
    assert await provider.get_bytes("users/u1/missing.png") is None
    # 4. Path traversal fails closed
    assert await provider.get_bytes("../secret.txt") is None
    # 5. max_bytes limit is enforced on legacy local fallback
    with pytest.raises(StorageObjectTooLargeError):
        await provider.get_bytes("users/u1/old.png", max_bytes=4)


def test_create_app_mounts_legacy_static_storage_under_tos(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app import main as app_main

    legacy_dir = tmp_path / "legacy_static"
    sample = legacy_dir / "canvas" / "c1" / "old.png"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_bytes(b"\x89PNG\r\n\x1a\nlegacy")

    settings = Settings(
        storage_provider="tos",
        storage_local_root=str(legacy_dir),
        storage_public_base_url="http://localhost:8000/static/storage",
        tos_access_key="ak-test",
        tos_secret_key="sk-test",
        tos_bucket="lumen-media-dev",
        tos_region="cn-beijing",
        tos_endpoint="tos-cn-beijing.volces.com",
    )
    monkeypatch.setattr(app_main, "get_settings", lambda: settings)

    app = app_main.create_app()
    client = TestClient(app)
    resp = client.get("/static/storage/canvas/c1/old.png")
    assert resp.status_code == 200
    assert resp.content == b"\x89PNG\r\n\x1a\nlegacy"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "sandbox" in (resp.headers.get("content-security-policy") or "")

    # Empty storage_local_root must NOT mount the current working directory!
    empty_settings = settings.model_copy(update={"storage_local_root": ""})
    monkeypatch.setattr(app_main, "get_settings", lambda: empty_settings)
    app_no_mount = app_main.create_app()
    assert not any(getattr(r, "path", "") == "/static/storage" for r in app_no_mount.routes)


@pytest.mark.asyncio
async def test_hybrid_direct_upload_presign_complete_and_security(tmp_path, monkeypatch) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.api.v1 import assets as assets_route
    from app.core.database import get_db
    from app.core.security import create_access_token
    from app.models import Base
    from app.models.asset import Asset
    from app.models.user import User
    from app.storage.base import ObjectHead, PresignedUpload

    db_file = tmp_path / "direct_upload.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    test_settings = Settings(
        storage_provider="tos",
        storage_local_root=str(tmp_path / "empty_local"),
        jwt_secret_key="test-direct-upload-secret-key-32bytes-long!!",
        tos_bucket="lumen-media-dev",
        tos_region="cn-beijing",
        tos_endpoint="tos-cn-beijing.volces.com",
    )
    monkeypatch.setattr(assets_route, "get_settings", lambda: test_settings)
    from app.core import security as sec_mod

    monkeypatch.setattr(sec_mod, "get_settings", lambda: test_settings)

    class _MockDirectTOS(LocalStorageProvider):
        name = "tos"

        def __init__(self) -> None:
            super().__init__(
                Settings(
                    storage_provider="local",
                    storage_local_root=str(tmp_path / "mock_tos_backing"),
                    storage_public_base_url="https://lumen-media-dev.tos-cn-beijing.volces.com",
                )
            )
            self.objects: dict[str, ObjectHead] = {}
            self.prefixes: dict[str, bytes] = {}
            self.deleted: list[str] = []

        async def create_presigned_put(
            self,
            *,
            object_key: str,
            content_type: str,
            content_length: int,
            expires_seconds: int = 600,
        ) -> PresignedUpload | None:
            return PresignedUpload(
                upload_url=f"https://lumen-media-dev.tos-cn-beijing.volces.com/{object_key}?X-Tos-Signature=sig",
                method="PUT",
                headers={"Content-Type": content_type},
                expires_seconds=expires_seconds,
            )

        async def head_object(self, object_key: str) -> ObjectHead | None:
            return self.objects.get(object_key)

        async def delete(self, object_key: str) -> None:
            self.deleted.append(object_key)
            self.objects.pop(object_key, None)
            self.prefixes.pop(object_key, None)

        async def get_prefix_bytes(self, object_key: str, *, max_bytes: int = 512) -> bytes | None:
            if object_key in self.prefixes:
                return self.prefixes[object_key][:max_bytes]
            if object_key in self.objects:
                # Valid QuickTime/MP4 ftyp box header for .mov/.mp4 tests
                return b"\x00\x00\x00\x18ftypqt  \x00\x00\x00\x00qt  "[:max_bytes]
            return None

        def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
            return f"{self.get_public_url(object_key)}?x-tos-process=image/resize,w_{width}/format,webp"

    mock_tos = _MockDirectTOS()
    active_storage: dict[str, Any] = {"provider": mock_tos}
    monkeypatch.setattr(assets_route, "get_storage_provider", lambda: active_storage["provider"])

    app = FastAPI()
    app.include_router(assets_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        async with factory() as db:
            u1 = User(username="u1_direct", nickname="U1", password_hash="x")
            u2 = User(username="u2_direct", nickname="U2", password_hash="x")
            db.add_all([u1, u2])
            await db.commit()
            await db.refresh(u1)
            await db.refresh(u2)
            u1_id, u2_id = u1.id, u2.id

        h1 = {"Authorization": f"Bearer {create_access_token(u1_id)}"}
        h2 = {"Authorization": f"Bearer {create_access_token(u2_id)}"}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Local storage returns mode='proxy' gracefully
            local_provider = LocalStorageProvider(
                Settings(storage_provider="local", storage_local_root=str(tmp_path / "loc"))
            )
            active_storage["provider"] = local_provider
            r_proxy = await client.post(
                "/api/v1/assets/upload-presign",
                headers=h1,
                json={"filename": "clip.mp4", "content_type": "video/mp4", "file_size": 10_000_000},
            )
            assert r_proxy.status_code == 200
            assert r_proxy.json() == {"mode": "proxy"}

            from io import BytesIO

            from PIL import Image

            buf = BytesIO()
            Image.new("RGB", (641, 359)).save(buf, "PNG")
            raw_image = buf.getvalue()
            normal = await client.post(
                "/api/v1/assets/upload",
                headers=h1,
                data={"operation": "裁剪"},
                files={"file": ("crop.png", raw_image, "image/png")},
            )
            assert normal.status_code == 201, normal.text
            assert normal.json()["width"] == 641 and normal.json()["height"] == 359

            # A standard JPEG typically needs more than the 512-byte magic prefix.
            buf = BytesIO()
            Image.new("RGB", (641, 359)).save(buf, "JPEG", icc_profile=b"x" * 3000)
            jpeg = buf.getvalue()
            photo = await client.post(
                "/api/v1/assets/upload", headers=h1, files={"file": ("photo.jpg", jpeg, "image/jpeg")}
            )
            assert photo.status_code == 201, photo.text
            assert (photo.json()["width"], photo.json()["height"]) == (641, 359)

            # Switch to mock TOS
            active_storage["provider"] = mock_tos
            presign = await client.post(
                "/api/v1/assets/upload-presign",
                headers=h1,
                json={
                    "filename": "frame.jpg",
                    "file_size": len(jpeg),
                    "content_type": "image/jpeg",
                    "operation": "视频抓帧",
                },
            )
            pre_jpeg = presign.json()
            key = pre_jpeg["upload_url"].split("tos-cn-beijing.volces.com/", 1)[1].split("?", 1)[0]
            mock_tos.objects[key] = ObjectHead(size=len(jpeg), content_type="image/jpeg")
            mock_tos.prefixes[key] = jpeg
            complete = await client.post(
                "/api/v1/assets/upload-complete", headers=h1, json={"upload_token": pre_jpeg["upload_token"]}
            )
            assert complete.status_code == 201, complete.text
            direct = complete.json()
            assert direct["width"] == 641 and direct["height"] == 359
            async with factory() as db:
                for aid, operation in [(normal.json()["id"], "裁剪"), (direct["id"], "视频抓帧")]:
                    image_asset = await db.get(Asset, aid)
                    row = assets_route._serialize_asset(image_asset)
                    assert row["operation"] == operation and row["entry_kind"] == "derived"
                    assert row["source"] == "upload" and row["width"] == 641 and row["height"] == 359

            # 2. Validation rejections: SVG XSS, 0-byte, oversized >500MB
            r_svg = await client.post(
                "/api/v1/assets/upload-presign",
                headers=h1,
                json={"filename": "bad.svg", "content_type": "image/svg+xml", "file_size": 1024},
            )
            assert r_svg.status_code == 400

            r_zero = await client.post(
                "/api/v1/assets/upload-presign",
                headers=h1,
                json={"filename": "empty.mp4", "content_type": "video/mp4", "file_size": 0},
            )
            assert r_zero.status_code == 400

            r_huge = await client.post(
                "/api/v1/assets/upload-presign",
                headers=h1,
                json={"filename": "huge.mp4", "content_type": "video/mp4", "file_size": 600 * 1024 * 1024},
            )
            assert r_huge.status_code == 413

            # 3. Valid presign with empty browser content_type infers video/quicktime for .mov
            r_pre = await client.post(
                "/api/v1/assets/upload-presign",
                headers=h1,
                json={
                    "filename": "shot_01.MOV",
                    "content_type": "",
                    "file_size": 8 * 1024 * 1024,
                    "folder": "粗剪素材",
                },
            )
            assert r_pre.status_code == 200, r_pre.text
            pre = r_pre.json()
            assert pre["mode"] == "direct"
            assert pre["method"] == "PUT"
            assert pre["headers"] == {"Content-Type": "video/quicktime"}
            assert "Content-Length" not in pre["headers"]
            token = pre["upload_token"]

            # Extract object_key from signed URL for mock head_object simulation
            obj_key = pre["upload_url"].split("tos-cn-beijing.volces.com/", 1)[1].split("?", 1)[0]
            assert obj_key.startswith(f"users/{u1_id}/") and obj_key.endswith(".mov")

            # 4. Complete before upload exists -> 400
            r_early = await client.post(
                "/api/v1/assets/upload-complete",
                headers=h1,
                json={"upload_token": token},
            )
            assert r_early.status_code == 400

            # 5. Another user cannot complete u1's token -> 403
            mock_tos.objects[obj_key] = ObjectHead(size=8 * 1024 * 1024, content_type="video/quicktime")
            r_other = await client.post(
                "/api/v1/assets/upload-complete",
                headers=h2,
                json={"upload_token": token},
            )
            assert r_other.status_code == 403

            # 6. Size mismatch -> 400 and cleans up bad object
            mock_tos.objects[obj_key] = ObjectHead(size=1234, content_type="video/quicktime")
            r_mismatch = await client.post(
                "/api/v1/assets/upload-complete",
                headers=h1,
                json={"upload_token": token},
            )
            assert r_mismatch.status_code == 400
            assert obj_key in mock_tos.deleted

            # 6b. Spoofed magic bytes (HTML disguised as .mov) -> 400 and cleans up object
            mock_tos.deleted.clear()
            mock_tos.objects[obj_key] = ObjectHead(size=8 * 1024 * 1024, content_type="video/quicktime")
            mock_tos.prefixes[obj_key] = b"<html><script>alert(1)</script></html>"
            r_spoof = await client.post(
                "/api/v1/assets/upload-complete",
                headers=h1,
                json={"upload_token": token},
            )
            assert r_spoof.status_code == 400
            assert obj_key in mock_tos.deleted

            # 7. Valid HEAD + magic-byte match -> 201 creates Asset & idempotent retry returns same ID
            mock_tos.prefixes.pop(obj_key, None)
            mock_tos.objects[obj_key] = ObjectHead(size=8 * 1024 * 1024, content_type="video/quicktime")
            r_done = await client.post(
                "/api/v1/assets/upload-complete",
                headers=h1,
                json={"upload_token": token},
            )
            assert r_done.status_code == 201, r_done.text
            done = r_done.json()
            assert done["media_type"] == "video"
            assert done["title"] == "shot_01.MOV"
            assert done["url"].endswith(obj_key)

            r_retry = await client.post(
                "/api/v1/assets/upload-complete",
                headers=h1,
                json={"upload_token": token},
            )
            assert r_retry.status_code == 201
            assert r_retry.json()["id"] == done["id"]

        async with factory() as db:
            rows = (await db.scalars(select(Asset).where(Asset.object_key == obj_key))).all()
            assert len(rows) == 1
            assert rows[0].storage_provider == "tos"
            assert rows[0].file_size == 8 * 1024 * 1024
            assert (rows[0].meta or {}).get("folder") == "粗剪素材"
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "fmt,options",
    [
        ("JPEG", {}),
        ("GIF", {}),
        ("PNG", {}),
        ("WEBP", {}),
        ("WEBP", {"lossless": True}),
        ("WEBP", {"icc_profile": b"embedded"}),
    ],
)
def test_bounded_image_probe_handles_partial_bodies(fmt, options):
    from io import BytesIO

    from PIL import Image

    from app.api.v1.assets import _image_header_meta

    buf = BytesIO()
    Image.effect_noise((641, 359), 32).convert("RGB").save(buf, fmt, **options)
    data = buf.getvalue()
    assert len(data) > 1024
    assert _image_header_meta(data[:1024]) == {"width": 641, "height": 359}
    assert _image_header_meta(data[:16]) == {}


def test_bounded_image_probe_applies_jpeg_orientation():
    from io import BytesIO

    from PIL import Image

    from app.api.v1.assets import _image_header_meta

    buf = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (641, 359)).save(buf, "JPEG", exif=exif, icc_profile=b"x" * 3000)
    assert _image_header_meta(buf.getvalue()[:4096]) == {"width": 359, "height": 641}
