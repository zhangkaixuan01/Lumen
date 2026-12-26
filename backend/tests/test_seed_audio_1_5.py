"""End-to-end unit tests for Volcengine Ark Seed-Audio-1.5 (`doubao-seed-audio-1-5-261128`)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.serializers import (
    normalize_node_model_spec,
    resolve_smart_default_node_model,
)
from app.core.config import Settings
from app.core.pricing import estimate_generation_cost_cny
from app.core.user_credentials import (
    apply_user_credentials_patch,
    assert_registry_can_generate,
    registry_for_user,
    require_user_credentials_for_generation,
)
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.user import User
from app.orchestration.direct_runner import execute_node_directly
from app.providers.base import AudioGenerationRequest, MediaGenerationResult
from app.providers.registry import ModelRegistry
from app.providers.volcengine.audio import (
    SEED_AUDIO_1_5_MODEL_ID,
    VolcengineAudioProvider,
    format_seed_audio_1_5_voice_uri,
    is_seed_audio_1_5_model,
)
from app.providers.volcengine.client import ARK_PROBE_MODELS
from app.services.usage_audit import drain_pending_audit_tasks, set_audit_session_factory
from app.storage.local import LocalStorageProvider


def test_seed_audio_1_5_payload_builder_all_four_task_modes() -> None:
    prov = VolcengineAudioProvider(Settings(volcengine_ark_api_key="ark-test-key"))

    assert is_seed_audio_1_5_model("doubao-seed-audio-1-5-261128") is True
    assert is_seed_audio_1_5_model("seed-audio-1.0") is False
    assert format_seed_audio_1_5_voice_uri("zh_female_vv_uranus_bigtts") == "speaker://zh_female_vv_uranus_bigtts"
    assert format_seed_audio_1_5_voice_uri("file-v-12345") == "file://file-v-12345"
    assert format_seed_audio_1_5_voice_uri("https://cdn.example.com/v.wav") == "https://cdn.example.com/v.wav"

    # 1. Text-to-audio + SRT subtitle
    p_t2a = prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="播音员温柔地说道：[0.5s:3.2s]“欢迎使用 Seed Audio 1.5。”",
            audio_format="wav",
            sample_rate=40000,  # 40000 is deprecated in 1.5 -> falls back to 44100
            speech_rate=10,
            loudness_rate=5,
            pitch_rate=-2,
            enable_subtitle=True,
            watermark=True,
        )
    )
    assert p_t2a["model"] == SEED_AUDIO_1_5_MODEL_ID
    assert p_t2a["content"] == [{"type": "text", "text": "播音员温柔地说道：[0.5s:3.2s]“欢迎使用 Seed Audio 1.5。”"}]
    assert p_t2a["output_format"] == "wav"
    assert p_t2a["audio_config"] == {
        "sample_rate": 44100,
        "speech_rate": 10,
        "loudness_rate": 5,
        "pitch_rate": -2,
    }
    assert p_t2a["include"] == ["subtitles.srt"]
    assert p_t2a["watermark"] is True

    # 2. TAV2A (video + speaker + audio refs): omits speech_rate when include_video=True!
    p_tav = prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="旁白用 @音频1 的音色讲述怀表故事：“出发那天……”",
            voice_id="zh_female_vv_uranus_bigtts",
            reference_audio_urls=["https://cdn.example.com/ref.wav", "file://file-v-999"],
            reference_video_url="https://cdn.example.com/clip.mp4",
            include_video=True,
            audio_format="ogg_opus",
            sample_rate=16000,  # ogg_opus forces 48000
            speech_rate=20,
            loudness_rate=0,
            pitch_rate=0,
            enable_subtitle=True,
        )
    )
    assert p_tav["audio_config"]["sample_rate"] == 48000
    assert "speech_rate" not in p_tav["audio_config"]
    assert p_tav["include"] == ["video_url", "subtitles.srt"]
    assert [c.get("role") for c in p_tav["content"][1:]] == [
        "reference_video",
        "reference_audio",
        "reference_audio",
        "reference_audio",
    ]
    # User reference audios keep @音频1/@音频2 indices; bound voice_id is appended after them
    assert p_tav["content"][2]["audio_url"]["url"] == "https://cdn.example.com/ref.wav"
    assert p_tav["content"][3]["audio_url"]["url"] == "file://file-v-999"
    assert p_tav["content"][4]["audio_url"]["url"] == "speaker://zh_female_vv_uranus_bigtts"

    # Image + audio/video mutual exclusion rejected
    with pytest.raises(ValueError, match="混用"):
        prov.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="台词",
                reference_image_url="https://cdn.example.com/face.png",
                reference_audio_urls=["https://cdn.example.com/ref.wav"],
            )
        )

    # 3. Audio stem separation: omits speed/loudness/pitch and subtitles
    p_sep = prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="",
            audio_task_type="separate",
            reference_audio_urls=["https://cdn.example.com/mix.wav"],
            audio_format="wav",
            speech_rate=30,
            enable_subtitle=True,
        )
    )
    assert p_sep["content"][1] == {
        "type": "audio_url",
        "audio_url": {"url": "https://cdn.example.com/mix.wav"},
        "role": "separate_audio",
    }
    assert p_sep["audio_config"] == {"sample_rate": 44100}
    assert "include" not in p_sep

    # 4. Video dubbing: NO text prompt, strict dubbing_config + bilingual subtitles
    p_dub = prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="ignored in dubbing",
            audio_task_type="dubbing",
            reference_video_url="tos://my-bucket/videos/demo.mp4",
            dubbing_config={
                "target_language": "fr",
                "dialogue_enhancement": "medium",
                "glossaries": [{"source": "火山方舟", "target": "ModelArk"}],
            },
            include_video=True,
            enable_subtitle=True,
        )
    )
    assert p_dub["content"] == [
        {
            "type": "video_url",
            "video_url": {"url": "tos://my-bucket/videos/demo.mp4"},
            "role": "dubbing_video",
        }
    ]
    assert p_dub["dubbing_config"] == {
        "target_language": "fr",
        "dialogue_enhancement": "medium",
        "glossaries": [{"source": "火山方舟", "target": "ModelArk"}],
    }
    assert p_dub["include"] == ["video_url", "subtitles.srt", "subtitles_source.srt"]
    assert p_dub["audio_config"] == {"sample_rate": 44100}

    # Base64 video rejected clearly
    with pytest.raises(ValueError, match="HTTP"):
        prov.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="",
                audio_task_type="dubbing",
                reference_video_url="data:video/mp4;base64,AAAA",
            )
        )


@pytest.mark.asyncio
async def test_seed_audio_1_5_http_call_and_subtitle_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_calls: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, status_code: int, data: Any = None, text: str = "") -> None:
            self.status_code = status_code
            self._data = data
            self.text = text

        def json(self) -> Any:
            return self._data

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
            seen_calls.append(("POST", url))
            assert headers["Authorization"] == "Bearer ark-live-key"
            assert json["model"] == SEED_AUDIO_1_5_MODEL_ID
            return _FakeResp(
                200,
                {
                    "id": "cg-2026-audio15-01",
                    "model": SEED_AUDIO_1_5_MODEL_ID,
                    "content": {
                        "video_url": "https://cdn.example.com/dubbed_fr.mp4",
                        "audios": [{"url": "https://cdn.example.com/dubbed_fr.wav"}],
                        "subtitles": [{"format": "srt", "url": "https://cdn.example.com/fr.srt"}],
                        "subtitles_source": [{"format": "srt", "url": "https://cdn.example.com/zh.srt"}],
                    },
                    "output_format": "wav",
                    "usage": {"duration_ms": 18080, "final_duration_ms": 18000},
                },
            )

        async def get(self, url: str, **kwargs: Any) -> _FakeResp:
            seen_calls.append(("GET", url))
            if url.endswith("fr.srt"):
                return _FakeResp(200, text="1\n00:00:00,000 --> 00:00:02,000\nBonjour\n")
            return _FakeResp(200, text="1\n00:00:00,000 --> 00:00:02,000\n你好\n")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    settings = Settings(volcengine_ark_api_key="ark-live-key")
    reg = ModelRegistry(settings)
    prov, mid = reg.resolve_audio("volcengine:doubao-seed-audio-1-5-261128")
    assert prov.provider_name == "volcengine"
    assert mid == SEED_AUDIO_1_5_MODEL_ID

    res = await prov.generate_audio(
        AudioGenerationRequest(
            model_id=mid,
            text="",
            audio_task_type="dubbing",
            reference_video_url="https://cdn.example.com/src.mp4",
            dubbing_config={"target_language": "fr"},
            include_video=True,
            enable_subtitle=True,
        )
    )
    assert res.media_url == "https://cdn.example.com/dubbed_fr.wav"
    assert res.metadata["duration"] == 18.0
    assert res.metadata["video_url"] == "https://cdn.example.com/dubbed_fr.mp4"
    assert "Bonjour" in res.metadata["subtitle_srt"]
    assert "你好" in res.metadata["subtitle_source_srt"]
    assert seen_calls[0] == ("POST", "https://ark.cn-beijing.volces.com/api/v3/contents/generations")


def test_seed_audio_1_5_credentials_routing_probe_and_connection_validator() -> None:
    # 1. Seed Audio 1.5 uses Volcengine Ark API Key (NOT speech key!) and never falls back to DeepSeek TTS
    user = User(id="u_sa15", username="u_sa15", nickname="u_sa15", password_hash="x")
    apply_user_credentials_patch(
        user,
        {
            "deepseek_api_key": "sk-ds-test",
            "volcengine_ark_api_key": "ark-only-key",
        },
    )
    require_user_credentials_for_generation(
        user, modality="audio", model_spec="volcengine:doubao-seed-audio-1-5-261128"
    )
    reg = registry_for_user(user)
    assert_registry_can_generate(reg, modality="audio", model_spec="volcengine:doubao-seed-audio-1-5-261128")
    prov, mid = reg.resolve_audio("seed-audio-1.5")
    assert prov.provider_name == "volcengine"
    assert mid == SEED_AUDIO_1_5_MODEL_ID

    # Without Ark key, Seed Audio 1.5 is blocked even if DeepSeek/Speech keys exist
    user_no_ark = User(id="u_noark", username="u_noark", nickname="u_noark", password_hash="x")
    apply_user_credentials_patch(
        user_no_ark,
        {"deepseek_api_key": "sk-ds-test", "volcengine_speech_api_key": "sp-only"},
    )
    with pytest.raises(HTTPException) as exc:
        require_user_credentials_for_generation(
            user_no_ark, modality="audio", model_spec="volcengine:doubao-seed-audio-1-5-261128"
        )
    assert exc.value.status_code == 400

    # 2. Ark probe list includes Seed Audio 1.5
    assert any(m[0] == SEED_AUDIO_1_5_MODEL_ID and m[2] == "audio" for m in ARK_PROBE_MODELS)

    # 3. Shorthands, pricing & Agent smart routing
    assert normalize_node_model_spec("audio", "seed-audio-1.5") == (
        "volcengine:doubao-seed-audio-1-5-261128",
        None,
    )
    assert (
        resolve_smart_default_node_model("audio", user_text="用音频1.5做一段旁白配音")
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model("audio", user_text="把这段音频做人声分离", params={"purpose": "separate"})
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio", user_text="生成配音", params={"purpose": "voice"}, ark_enabled=True, speech_enabled=False
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert estimate_generation_cost_cny("audio", "volcengine:doubao-seed-audio-1-5-261128", {"purpose": "dubbing"}) == (
        0.75,
        False,
    )

    # 4. Connection validator allows 1 video + up to 6 audios on Seed Audio 1.5, rejects video on 1.0
    aud15 = CanvasNode(
        id="n_a15",
        canvas_id="c1",
        node_type="audio",
        title="配音 1.5",
        config={"model": "volcengine:doubao-seed-audio-1-5-261128", "params": {"purpose": "voice"}},
    )
    aud10 = CanvasNode(
        id="n_a10",
        canvas_id="c1",
        node_type="audio",
        title="配音 1.0",
        config={"model": "volcengine:seed-audio-1.0", "params": {"purpose": "voice"}},
    )
    vid_src = CanvasNode(id="n_v1", canvas_id="c1", node_type="video", title="源视频")
    aud_refs = [CanvasNode(id=f"a_{i}", canvas_id="c1", node_type="audio", title=f"音频{i}") for i in range(6)]
    edges_5 = [
        CanvasEdge(
            id=f"e_{i}",
            canvas_id="c1",
            source_node_id=f"a_{i}",
            target_node_id="n_a15",
            edge_meta={"slot": "reference"},
        )
        for i in range(5)
    ]
    # 6th audio ref succeeds on 1.5
    r_aud6 = validate_agent_connection(
        source=aud_refs[5],
        target=aud15,
        requested_slot="reference",
        all_nodes=[aud15, vid_src, *aud_refs],
        all_edges=edges_5,
    )
    assert r_aud6.ok is True
    # Video ref succeeds alongside audio refs on 1.5
    r_vid15 = validate_agent_connection(
        source=vid_src,
        target=aud15,
        requested_slot="video_ref",
        all_nodes=[aud15, vid_src, *aud_refs],
        all_edges=edges_5,
    )
    assert r_vid15.ok is True
    assert r_vid15.resolved_slot == "video_ref"
    # Video ref on 1.0 auto-upgrades cleanly to Seed Audio 1.5 (matching frontend validator)
    r_vid10 = validate_agent_connection(
        source=vid_src,
        target=aud10,
        requested_slot=None,
        all_nodes=[aud10, vid_src],
        all_edges=[],
    )
    assert r_vid10.ok is True
    assert r_vid10.resolved_slot == "video_ref"
    assert r_vid10.upgrade_target_model == "volcengine:doubao-seed-audio-1-5-261128"
    assert "Seed Audio 1.5" in (r_vid10.notice or "")

    # Video ref on 1.0 with an existing image ref is rejected (image/video mutual exclusion)
    img_src = CanvasNode(id="n_img1", canvas_id="c1", node_type="image", title="参考图")
    img_edge = CanvasEdge(
        id="e_img1",
        canvas_id="c1",
        source_node_id="n_img1",
        target_node_id="n_a10",
        edge_meta={"slot": "reference"},
    )
    r_vid10_conflict = validate_agent_connection(
        source=vid_src,
        target=aud10,
        requested_slot="video_ref",
        all_nodes=[aud10, vid_src, img_src],
        all_edges=[img_edge],
    )
    assert r_vid10_conflict.ok is False


@pytest.mark.asyncio
async def test_direct_runner_spawns_seed_audio_1_5_stems_dubbed_video_and_srt(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "sa15_runner.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)

    async def _fake_lock(*_a, **_kw):
        return "tok_sa15"

    async def _fake_unlock(*_a, **_kw):
        return True

    async def _fake_pub(*_a, **_kw):
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    # Stub VolcengineAudioProvider.generate_audio to return multi-stem + dubbed video + SRT
    async def _fake_gen_audio(self, req: AudioGenerationRequest, *, on_progress=None):
        return MediaGenerationResult(
            provider="volcengine",
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            media_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
            mime_type="audio/wav",
            metadata={
                "duration": 12.5,
                "track_type": "speaker",
                "track_description": "人声",
                "extra_audios": [
                    {"url": "https://cdn.example.com/bgm.wav", "type": "bgm", "description": "背景音乐"},
                ],
                "video_url": "https://cdn.example.com/dubbed.mp4",
                "subtitle_srt": "1\n00:00:00,000 --> 00:00:03,000\nHello world\n",
            },
        )

    async def _fake_persist(db, node, storage, media_url, media_bytes, mime_type, *, owner_user_id=None, prompt=""):
        return {
            "url": media_url or "/static/storage/mock_primary.wav",
            "mime_type": mime_type,
        }

    monkeypatch.setattr(VolcengineAudioProvider, "generate_audio", _fake_gen_audio)
    monkeypatch.setattr("app.orchestration.direct_runner._persist_media_result", _fake_persist)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="/static/storage",
        )
    )
    reg = ModelRegistry(Settings(volcengine_ark_api_key="ark-runner-key"))

    try:
        async with session_factory() as db:
            cvs = Canvas(id="cvs_sa15", title="SA15 Test")
            nd = CanvasNode(
                id="nod_sa15",
                canvas_id="cvs_sa15",
                node_type="audio",
                title="分轨测试",
                status="idle",
                position_x=100.0,
                position_y=100.0,
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "params": {"purpose": "separate"},
                },
                output={},
            )
            db.add(cvs)
            db.add(nd)
            await db.commit()

            out = await execute_node_directly(
                db=db,
                node=nd,
                prompt="分成人声与背景音乐两轨",
                model_spec="volcengine:doubao-seed-audio-1-5-261128",
                params={"purpose": "separate"},
                models=reg,
                storage=storage,
                allow_sandbox=False,
            )
            assert out["track_type"] == "speaker"
            assert out["dubbed_video_url"] == "https://cdn.example.com/dubbed.mp4"
            assert len(out["spawned_audio_derived_node_ids"]) == 2
            assert len(out["spawned_audio_derived_edge_ids"]) == 2
            # Provider explicitly returned subtitle_srt -> spawns real SRT node
            assert out.get("spawned_subtitle_node_id")

            all_nodes = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == "cvs_sa15"))).all())
            titles = {n.title for n in all_nodes}
            assert "分轨测试 · 背景音乐" in titles
            assert any("配音视频" in t for t in titles)
            bgm_nd = next(n for n in all_nodes if n.title == "分轨测试 · 背景音乐")
            assert (bgm_nd.config or {}).get("params", {}).get("purpose") == "music"
            assert (bgm_nd.config or {}).get("params", {}).get("audio_task_type") == "generate"
            sub_nd = next(n for n in all_nodes if n.node_type == "text")
            assert "Hello world" in str((sub_nd.output or {}).get("text") or "")
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_audio_1_5_review_regressions(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression coverage for P0/P1 review fixes:
    - Ark ep-... endpoint IDs & shorthands across is_seed_audio_1_5_model / registry / credentials
    - _resolve_ref_tokens_to_provider_urls preserving tos://, speaker://, file://
    - Local-only video rejected clearly (no Base64), public HTTPS video passed through
    - >300s (340.0s) audio duration preserved without double ms/1000 division
    - HTTP 302 redirect NOT stored as SRT subtitle; bilingual SRT parsed cleanly in build_normalized_srt
    - Separate/dubbing prompt fallback does not inject node.title; pure BGM not misrouted to 1.5
    - Asset.media_type == 'video' for dubbed video output & dubbed SRT spawned properly
    """
    from app.agents.tools.generation_tools import _compute_effective_prompt_for_node
    from app.models.asset import Asset
    from app.orchestration.direct_runner import _resolve_ref_tokens_to_provider_urls
    from app.providers.volcengine.client import translate_volcengine_error
    from app.services.video_clip import build_normalized_srt

    # 1. Unified 1.5 detection including shorthands & Ark Endpoint IDs (ep-...)
    assert is_seed_audio_1_5_model("audio-1.5") is True
    assert is_seed_audio_1_5_model("Seed Audio 1.5") is True
    assert is_seed_audio_1_5_model("volcengine:ep-20261209-audio") is True
    assert is_seed_audio_1_5_model("ep-20261209-audio") is True
    assert is_seed_audio_1_5_model("deepseek:deepseek-tts") is False

    reg = ModelRegistry(Settings(volcengine_ark_api_key="ark-ep-key"))
    prov_ep, mid_ep = reg.resolve_audio("volcengine:ep-20261209-audio")
    assert prov_ep.provider_name == "volcengine"
    assert mid_ep == "ep-20261209-audio"

    # 2. Validation polish: case-insensitive BCP-47, empty glossary filtered before mutual exclusion,
    #    separate rejects speaker:// and >1 audio
    p_dub_norm = prov_ep.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id="ep-20261209-audio",
            text="",
            audio_task_type="dubbing",
            reference_video_url="https://cdn.example.com/v.mp4",
            dubbing_config={
                "target_language": "pt-br",
                "glossaries": [{"source": "", "target": ""}],
                "custom_subtitle": "https://cdn.example.com/sub.srt",
            },
        )
    )
    assert p_dub_norm["model"] == "ep-20261209-audio"
    assert p_dub_norm["dubbing_config"]["target_language"] == "pt-BR"
    assert "glossaries" not in p_dub_norm["dubbing_config"]
    assert p_dub_norm["dubbing_config"]["custom_subtitle"] == {
        "format": "srt",
        "url": "https://cdn.example.com/sub.srt",
    }

    with pytest.raises(ValueError, match="1 段"):
        prov_ep.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="分轨",
                audio_task_type="separate",
                reference_audio_urls=["https://cdn.example.com/a.wav", "https://cdn.example.com/b.wav"],
            )
        )
    with pytest.raises(ValueError, match="speaker://"):
        prov_ep.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="分轨",
                audio_task_type="separate",
                reference_audio_urls=["speaker://zh_female_vv_uranus_bigtts"],
            )
        )

    # 3. 401 regex in translate_volcengine_error must not misclassify dates/request IDs like 20260401
    msg_400 = translate_volcengine_error("BadRequest req_id=20260401999 invalid param")
    assert msg_400 is None

    # 4. Smart routing respects explicit 1.0, routes Ark-only pure BGM to 1.5 (now supported!),
    # and keeps dual-key <=120s unspecified pure BGM on 1.0 for lower cost
    assert (
        resolve_smart_default_node_model(
            "audio", user_text="请用 Seed Audio 1.0 生成配音", ark_enabled=True, speech_enabled=False
        )
        == "volcengine:seed-audio-1.0"
    )
    assert (
        resolve_smart_default_node_model(
            "audio", user_text="生成一段纯钢琴背景音乐无对白", ark_enabled=True, speech_enabled=False
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="生成一段纯钢琴背景音乐无对白",
            params={"purpose": "music"},
            ark_enabled=True,
            speech_enabled=True,
        )
        == "volcengine:seed-audio-1.0"
    )
    assert (
        resolve_smart_default_node_model("audio", user_text="帮我把这段视频做英文翻配")
        == "volcengine:doubao-seed-audio-1-5-261128"
    )

    # 5. Agent _compute_effective_prompt returns "" for dubbing and does not inject node.title for separate
    nd_dub = CanvasNode(
        id="n_d",
        canvas_id="c1",
        node_type="audio",
        title="英语翻配节点",
        config={"model": "volcengine:doubao-seed-audio-1-5-261128", "params": {"purpose": "dubbing"}},
    )
    nd_sep = CanvasNode(
        id="n_s",
        canvas_id="c1",
        node_type="audio",
        title="音频分轨",
        config={"model": "volcengine:doubao-seed-audio-1-5-261128", "params": {"purpose": "separate"}},
    )
    assert _compute_effective_prompt_for_node({"prompt": ""}, nd_dub) == ""
    assert _compute_effective_prompt_for_node({"prompt": "不应该存在的提示词"}, nd_dub) == ""
    assert _compute_effective_prompt_for_node({"prompt": ""}, nd_sep) == ""

    # 6. Bilingual SRT section extraction in build_normalized_srt prevents overlapping timestamps
    bilingual_md = (
        "# 音频字幕 (SRT 时间轴)\n\n"
        "## 目标语言字幕\n"
        "1\n00:00:00,000 --> 00:00:02,000\nHello world\n\n"
        "## 源语言字幕\n"
        "1\n00:00:00,000 --> 00:00:02,000\n你好世界\n"
    )
    norm_srt = build_normalized_srt(bilingual_md, 10.0)
    assert "Hello world" in norm_srt
    assert "你好世界" not in norm_srt

    # 7. HTTP 302 redirect on SRT fetch (with no Location) is NOT stored as subtitle text
    class _RedirectClient:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> _RedirectClient:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> Any:
            return httpx.Response(
                200,
                json={
                    "id": "cg-302-test",
                    "model": SEED_AUDIO_1_5_MODEL_ID,
                    "content": {
                        "audios": [
                            {"url": "https://cdn.example.com/a1.wav", "type": "speaker", "description": "人声"},
                            {"url": "https://cdn.example.com/a2.wav", "type": "bgm", "description": "音乐"},
                        ],
                        "subtitles": [{"format": "srt", "url": "https://cdn.example.com/redir.srt"}],
                    },
                    "usage": {"final_duration_ms": 680000},  # 2 stems x 340s = 680s cumulative
                },
            )

        async def get(self, url: str, **kwargs: Any) -> Any:
            return httpx.Response(302, text="<html>Moved</html>")

    monkeypatch.setattr(httpx, "AsyncClient", _RedirectClient)
    res_302 = await prov_ep.generate_audio(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="分轨",
            audio_task_type="separate",
            reference_audio_urls=["https://cdn.example.com/mix.wav"],
        )
    )
    assert res_302.metadata["total_duration"] == 680.0
    assert res_302.metadata["duration"] == 340.0
    assert "subtitle_srt" not in res_302.metadata

    # 8. Direct runner: tos:///speaker:///file:// passthrough, 340.0s duration preserved,
    #    dubbed Asset.media_type == 'video', and local-only video rejected clearly (no Base64)
    db_file = tmp_path / "sa15_reg.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)

    async def _fake_lock(*_a, **_kw):
        return "tok_reg"

    async def _fake_unlock(*_a, **_kw):
        return True

    async def _fake_pub(*_a, **_kw):
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage_reg"),
            storage_public_base_url="/static/storage",
        )
    )

    # Mock mirror_from_url so real _persist_media_result runs and writes Asset rows!
    async def _fake_mirror(self, url: str, *, object_key_prefix: str = "generated", **kwargs: Any):
        ct = "video/mp4" if url.endswith(".mp4") else "audio/wav"
        data = b"\x00\x00\x00\x18ftypmp42" if ct == "video/mp4" else b"RIFF\x24\x00\x00\x00WAVEfmt "
        return await self.put_bytes(data, object_key=f"{object_key_prefix}/mock.{ct.split('/')[-1]}", content_type=ct)

    monkeypatch.setattr(LocalStorageProvider, "mirror_from_url", _fake_mirror)

    captured_reqs: list[AudioGenerationRequest] = []

    async def _fake_gen_dub(self, req: AudioGenerationRequest, *, on_progress=None):
        captured_reqs.append(req)
        return MediaGenerationResult(
            provider="volcengine",
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            media_url="https://cdn.example.com/dubbed_long.wav",
            mime_type="audio/wav",
            metadata={
                "duration": 340.0,  # 5m40s — MUST NOT be divided by 1000 into 0.34s!
                "video_url": "https://cdn.example.com/dubbed_long.mp4",
                "subtitle_srt": "1\n00:00:00,000 --> 00:00:04,000\nLong dub line\n",
            },
        )

    monkeypatch.setattr(VolcengineAudioProvider, "generate_audio", _fake_gen_dub)

    try:
        async with session_factory() as db:
            cvs = Canvas(id="cvs_reg", title="Reg Canvas")
            nd_audio = CanvasNode(
                id="nod_dub",
                canvas_id="cvs_reg",
                node_type="audio",
                title="长视频翻配",
                status="idle",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "params": {
                        "purpose": "dubbing",
                        "dubbing_config": {"target_language": "fr"},
                        "target_language": "ja",  # top-level MUST override stale nested 'fr'
                        "sample_rate": 48000,
                        "subtitles": True,
                        "include_video": True,
                    },
                },
                output={},
            )
            db.add(cvs)
            db.add(nd_audio)
            await db.commit()

            # Direct passthrough for tos://, speaker://, file://
            resolved_uris = await _resolve_ref_tokens_to_provider_urls(
                ["tos://bucket/v.mp4", "speaker://spk_01", "file://file-v-1"],
                db=db,
                canvas_id="cvs_reg",
                storage=storage,
                context_node=nd_audio,
            )
            assert resolved_uris == ["tos://bucket/v.mp4", "speaker://spk_01", "file://file-v-1"]

            # Execute dubbing with tos:// video ref and model_spec=None (must inherit node.config.model!)
            out_dub = await execute_node_directly(
                db=db,
                node=nd_audio,
                prompt="",
                model_spec=None,
                params={
                    "purpose": "dubbing",
                    "dubbing_config": {"target_language": "fr"},
                    "target_language": "ja",
                    "reference_video_url": "tos://bucket/source.mp4",
                    "sample_rate": 48000,
                    "subtitles": True,
                    "include_video": True,
                },
                models=reg,
                storage=storage,
                allow_sandbox=False,
            )
            assert captured_reqs[-1].sample_rate == 48000
            assert captured_reqs[-1].dubbing_config["target_language"] == "ja"
            assert captured_reqs[-1].reference_video_url == "tos://bucket/source.mp4"
            assert out_dub["duration"] == 340.0
            assert out_dub.get("spawned_subtitle_node_id")
            assert len(out_dub.get("spawned_audio_derived_node_ids") or []) == 1

            # Verify dubbed video persisted as Asset with media_type == "video" (NOT "audio"!)
            assets = list((await db.scalars(select(Asset))).all())
            assert any(a.media_type == "video" for a in assets)
            assert any(a.media_type == "audio" for a in assets)

            # Verify separate mode with subtitles=True and NO provider SRT does NOT fabricate a bogus SRT node
            nd_sep_nosrt = CanvasNode(
                id="nod_sep_nosrt",
                canvas_id="cvs_reg",
                node_type="audio",
                title="纯分轨无字幕",
                status="idle",
                config={
                    "model": "volcengine:doubao-seed-audio-1-5-261128",
                    "params": {"purpose": "separate", "subtitles": True},
                },
                output={},
            )
            db.add(nd_sep_nosrt)
            await db.commit()

            async def _fake_gen_sep_nosrt(self, req: AudioGenerationRequest, *, on_progress=None):
                assert req.enable_subtitle is False
                return MediaGenerationResult(
                    provider="volcengine",
                    model_id=SEED_AUDIO_1_5_MODEL_ID,
                    media_url="https://cdn.example.com/stem1.wav",
                    mime_type="audio/wav",
                    metadata={"duration": 15.0, "track_type": "speaker", "track_description": "人声"},
                )

            monkeypatch.setattr(VolcengineAudioProvider, "generate_audio", _fake_gen_sep_nosrt)
            out_sep_nosrt = await execute_node_directly(
                db=db,
                node=nd_sep_nosrt,
                prompt="分成人声与伴奏",
                model_spec="volcengine:doubao-seed-audio-1-5-261128",
                params={"purpose": "separate", "subtitles": True},
                models=reg,
                storage=storage,
                allow_sandbox=False,
            )
            assert not out_sep_nosrt.get("spawned_subtitle_node_id")

            # Local-only video (/static/storage/...) must raise actionable error instead of Base64 or silent drop
            with pytest.raises(ValueError, match="公网 HTTP"):
                await execute_node_directly(
                    db=db,
                    node=nd_audio,
                    prompt="",
                    model_spec="volcengine:doubao-seed-audio-1-5-261128",
                    params={
                        "purpose": "dubbing",
                        "reference_video_url": "/static/storage/local_only.mp4",
                    },
                    models=reg,
                    storage=storage,
                    allow_sandbox=False,
                )
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()
