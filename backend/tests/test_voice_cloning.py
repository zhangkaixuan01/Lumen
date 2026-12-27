"""Comprehensive tests for Wave 2 Backend Voice Cloning & direct_runner upgrades."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import math
import struct
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import imageio_ffmpeg
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import configure_mappers

from app.agents.character_cards import (
    render_character_cards_blackboard,
    sanitize_character_cards,
)
from app.agents.ops.serializers import (
    can_downgrade_audio_model,
    is_voice_clone_audio_model,
    normalize_node_model_spec,
)
from app.core.config import Settings
from app.core.database import get_db
from app.core.pricing import calculate_actual_cost_cny, estimate_generation_cost_cny
from app.core.user_credentials import (
    assert_registry_can_generate,
    require_user_credentials_for_generation,
)
from app.main import app
from app.models import Base, UserVoiceClone
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.team import Team, TeamMember
from app.models.user import User
from app.orchestration.direct_runner import execute_node_directly
from app.providers.base import AudioGenerationRequest, MediaGenerationResult
from app.providers.dashscope.audio import (
    COSYVOICE_V3_FLASH_MODEL_ID,
    COSYVOICE_V3_PLUS_MODEL_ID,
    DASHSCOPE_VOICE_CLONE_MODELS,
    DEFAULT_DASHSCOPE_AUDIO_BASE_URL,
    LEGACY_QWEN_TTS_VC_MODEL_ID,
    QWEN_TTS_VC_MODEL_ID,
    DashScopeAudioProvider,
    _wrap_pcm16le_mono_wav,
    is_dashscope_voice_clone_model,
    normalize_dashscope_audio_model_id,
    resolve_dashscope_audio_base_url,
    translate_dashscope_audio_error,
)
from app.providers.registry import ModelRegistry, get_registry_for_credentials
from app.providers.volcengine.audio import (
    SEED_AUDIO_1_5_MODEL_ID,
    SEED_ICL_2_0_MODEL_ID,
    VolcengineAudioProvider,
    is_seed_icl_2_0_model,
)
from app.services.tts_prompt_sanitizer import (
    extract_spoken_script_for_verbatim_tts,
    sanitize_verbatim_tts_prompt,
)
from app.services.usage_audit import (
    begin_audit,
    current_audit_handle_var,
    drain_pending_audit_tasks,
    set_audit_session_factory,
)
from app.services.voice_clone_prep import (
    prepare_voice_clone_sample_sync,
    resolve_or_enroll_voice_clone,
)
from app.storage.local import LocalStorageProvider


def _make_sine_wav_bytes(
    duration_sec: float,
    *,
    sample_rate: int = 24000,
    channels: int = 1,
    freq_hz: float = 440.0,
    amplitude: int = 12000,
) -> bytes:
    nframes = int(round(duration_sec * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(nframes):
            val = int(amplitude * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
            sample_bytes = struct.pack("<h", val)
            frames.extend(sample_bytes * channels)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def test_alembic_0010_migration_and_partial_unique_index(tmp_path: Path) -> None:
    configure_mappers()

    mig_path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0010_user_voice_clones.py"
    spec = importlib.util.spec_from_file_location("mig_0010", mig_path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert mig.revision == "0010_user_voice_clones"
    assert mig.down_revision == "0009_user_mcp_connectors"

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig_test.db'}")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE users (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(sa.text("INSERT INTO users (id) VALUES ('usr_1'), ('usr_2')"))

        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()

        insp = sa.inspect(conn)
        assert "user_voice_clones" in insp.get_table_names()
        idx_names = {ix["name"] for ix in insp.get_indexes("user_voice_clones")}
        assert "uq_user_voice_clones_active_sha" in idx_names

        # Insert failed & deleted rows for same (user, provider, model, sha) — MUST succeed!
        cols = (
            "(id, user_id, provider, target_model, vendor_voice_id, name, "
            "source_audio_sha256, status, train_count, meta)"
        )
        conn.execute(
            sa.text(
                f"INSERT INTO user_voice_clones {cols} VALUES "
                "('vcl_f1', 'usr_1', 'dashscope', 'qwen3-tts-vc-2026-01-22', "
                "'', 'f', 'sha_aaa', 'failed', 1, '{}'), "
                "('vcl_d1', 'usr_1', 'dashscope', 'qwen3-tts-vc-2026-01-22', "
                "'v0', 'd', 'sha_aaa', 'deleted', 1, '{}'), "
                "('vcl_r1', 'usr_1', 'dashscope', 'qwen3-tts-vc-2026-01-22', "
                "'v1', 'r', 'sha_aaa', 'ready', 1, '{}')"
            )
        )
        # Different user with same sha256 MUST succeed!
        conn.execute(
            sa.text(
                f"INSERT INTO user_voice_clones {cols} VALUES "
                "('vcl_r2', 'usr_2', 'dashscope', 'qwen3-tts-vc-2026-01-22', "
                "'v2', 'r2', 'sha_aaa', 'ready', 1, '{}')"
            )
        )
        # Second active row for SAME user + same sha MUST fail partial unique index!
        with pytest.raises(IntegrityError):
            conn.execute(
                sa.text(
                    f"INSERT INTO user_voice_clones {cols} VALUES "
                    "('vcl_dup', 'usr_1', 'dashscope', 'qwen3-tts-vc-2026-01-22', "
                    "'v3', 'dup', 'sha_aaa', 'enrolling', 1, '{}')"
                )
            )

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.downgrade()
        assert "user_voice_clones" not in sa.inspect(conn).get_table_names()
    engine.dispose()


def test_dashscope_audio_url_validator_and_catalog_and_pricing() -> None:
    # Audio base URL allows empty -> dashscope.aliyuncs.com AND *.maas.aliyuncs.com
    assert resolve_dashscope_audio_base_url("") == DEFAULT_DASHSCOPE_AUDIO_BASE_URL
    assert resolve_dashscope_audio_base_url(None) == DEFAULT_DASHSCOPE_AUDIO_BASE_URL
    assert resolve_dashscope_audio_base_url("https://dashscope.aliyuncs.com/api/v1") == "https://dashscope.aliyuncs.com"
    assert resolve_dashscope_audio_base_url("llm-ws123") == "https://llm-ws123.cn-beijing.maas.aliyuncs.com"
    assert (
        resolve_dashscope_audio_base_url("https://llm-ws123.ap-southeast-1.maas.aliyuncs.com")
        == "https://llm-ws123.ap-southeast-1.maas.aliyuncs.com"
    )
    for bad in (
        "https://localhost/api",
        "https://127.0.0.1/api",
        "https://169.254.169.254/latest",
        "http://dashscope.aliyuncs.com",
        "https://dashscope.aliyuncs.com:8443",
        "https://evil.example.com",
    ):
        with pytest.raises(ValueError):
            resolve_dashscope_audio_base_url(bad)

    # Catalog & shorthands & predicates
    from app.api.v1.voice_clones import VoiceCloneEnrollRequest

    assert QWEN_TTS_VC_MODEL_ID == "qwen3-tts-vc-realtime-2026-01-15"
    assert LEGACY_QWEN_TTS_VC_MODEL_ID == "qwen3-tts-vc-2026-01-22"
    assert DASHSCOPE_VOICE_CLONE_MODELS == (
        COSYVOICE_V3_FLASH_MODEL_ID,
        COSYVOICE_V3_PLUS_MODEL_ID,
        QWEN_TTS_VC_MODEL_ID,
    )
    assert VoiceCloneEnrollRequest().target_model == f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}"

    # Default & legacy Qwen3-TTS-VC normalization
    assert normalize_dashscope_audio_model_id("") == COSYVOICE_V3_FLASH_MODEL_ID
    assert normalize_dashscope_audio_model_id(None) == COSYVOICE_V3_FLASH_MODEL_ID
    for legacy_qwen in (
        "dashscope:qwen3-tts-vc-2026-01-22",
        "qwen3-tts-vc-2026-01-22",
        "qwen3-tts-vc",
        "qwen3-tts-vc-realtime",
        "qwen-tts-vc",
        "qwen3-tts",
        "qwen-vc",
    ):
        assert normalize_dashscope_audio_model_id(legacy_qwen) == QWEN_TTS_VC_MODEL_ID
    assert (
        normalize_dashscope_audio_model_id("dashscope:qwen3-tts-vc-realtime-2026-05-01")
        == "qwen3-tts-vc-realtime-2026-05-01"
    )

    assert normalize_node_model_spec("audio", "qwen3-tts-vc")[0] == f"dashscope:{QWEN_TTS_VC_MODEL_ID}"
    assert (
        normalize_node_model_spec("audio", "dashscope:qwen3-tts-vc-2026-01-22")[0]
        == f"dashscope:{QWEN_TTS_VC_MODEL_ID}"
    )
    assert normalize_node_model_spec("audio", "cosyvoice-v3-plus")[0] == f"dashscope:{COSYVOICE_V3_PLUS_MODEL_ID}"
    assert normalize_node_model_spec("audio", "cosyvoice-v3-flash")[0] == f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}"
    assert normalize_node_model_spec("audio", "icl-2.0")[0] == f"volcengine:{SEED_ICL_2_0_MODEL_ID}"
    assert is_voice_clone_audio_model(f"dashscope:{QWEN_TTS_VC_MODEL_ID}")
    assert is_voice_clone_audio_model(f"dashscope:{LEGACY_QWEN_TTS_VC_MODEL_ID}")
    assert is_voice_clone_audio_model("volcengine", SEED_ICL_2_0_MODEL_ID)
    assert is_dashscope_voice_clone_model(COSYVOICE_V3_PLUS_MODEL_ID)
    assert is_seed_icl_2_0_model("volcengine:seed-icl-2.0")
    assert not is_voice_clone_audio_model("volcengine:seed-audio-1.0")

    ok_music, reason_music = can_downgrade_audio_model(f"dashscope:{QWEN_TTS_VC_MODEL_ID}", params={"purpose": "music"})
    assert not ok_music and reason_music and "人声" in reason_music

    # Pricing: enroll ¥0.01 & TTS rates (both realtime and legacy model IDs)
    enroll_bd = calculate_actual_cost_cny(
        category="voice_enroll",
        provider="dashscope",
        model_id="qwen-voice-enrollment",
        status="success",
        media_count=1,
    )
    assert enroll_bd.cost_cny == pytest.approx(0.01)
    assert enroll_bd.cost_basis == "exact_usage"

    for qwen_mid in (QWEN_TTS_VC_MODEL_ID, LEGACY_QWEN_TTS_VC_MODEL_ID):
        tts_bd = calculate_actual_cost_cny(
            category="audio",
            provider="dashscope",
            model_id=qwen_mid,
            usage={"characters": 1000},
            status="success",
        )
        assert tts_bd.cost_cny == pytest.approx(0.16)
        assert tts_bd.cost_basis == "exact_usage"

        tts_dur_bd = calculate_actual_cost_cny(
            category="audio",
            provider="dashscope",
            model_id=qwen_mid,
            usage={"duration_sec": 30.0},
            status="success",
        )
        assert tts_dur_bd.cost_cny == pytest.approx(0.12)

    icl_bd = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id=SEED_ICL_2_0_MODEL_ID,
        usage={"characters": 1000},
        status="success",
    )
    assert icl_bd.cost_cny == pytest.approx(0.45)

    est_qwen_uncached, _ = estimate_generation_cost_cny("audio", f"dashscope:{QWEN_TTS_VC_MODEL_ID}", {})
    est_qwen_cached, _ = estimate_generation_cost_cny(
        "audio", f"dashscope:{QWEN_TTS_VC_MODEL_ID}", {"voice_clone_id": "vcl_123"}
    )
    assert est_qwen_uncached == pytest.approx(est_qwen_cached + 0.01)

    # Character card sanitization preserves voice_clone_id, voice_model_spec, voice_reference_audio_url
    cards = sanitize_character_cards(
        [
            {
                "name": "小咕咕",
                "voice_clone_id": "vcl_abc123",
                "voice_model_spec": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                "voice_reference_audio_url": "https://cdn.example.com/gugu.wav",
            }
        ]
    )
    assert cards[0]["voice_clone_id"] == "vcl_abc123"
    assert cards[0]["voice_model_spec"] == f"dashscope:{QWEN_TTS_VC_MODEL_ID}"
    assert cards[0]["voice_reference_audio_url"] == "https://cdn.example.com/gugu.wav"
    bb = render_character_cards_blackboard(cards)
    assert "vcl_abc123" in bb


def test_credentials_and_registry_routing_guards() -> None:
    # 1. Qwen3-TTS-VC requires ONLY dashscope_api_key (no dashscope_endpoint!)
    reg_ds_only = get_registry_for_credentials(dashscope_api_key="sk-ds-only")
    assert_registry_can_generate(reg_ds_only, modality="audio", model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}")
    prov, mid = reg_ds_only.resolve_audio(f"dashscope:{QWEN_TTS_VC_MODEL_ID}")
    assert isinstance(prov, DashScopeAudioProvider)
    assert mid == QWEN_TTS_VC_MODEL_ID
    prov_leg, mid_leg = reg_ds_only.resolve_audio(f"dashscope:{LEGACY_QWEN_TTS_VC_MODEL_ID}")
    assert isinstance(prov_leg, DashScopeAudioProvider)
    assert mid_leg == QWEN_TTS_VC_MODEL_ID

    # Video HappyWan still requires dashscope_endpoint!
    with pytest.raises(RuntimeError, match="专属域名"):
        assert_registry_can_generate(reg_ds_only, modality="video", model_spec="dashscope:happywan")

    # 2. Volcengine ICL 2.0 NEVER falls back silently to DeepSeek TTS!
    reg_deepseek_only = get_registry_for_credentials(deepseek_api_key="sk-deepseek-only")
    prov_icl, mid_icl = reg_deepseek_only.resolve_audio(f"volcengine:{SEED_ICL_2_0_MODEL_ID}")
    assert isinstance(prov_icl, VolcengineAudioProvider)
    assert mid_icl == SEED_ICL_2_0_MODEL_ID
    with pytest.raises(RuntimeError, match="豆包语音"):
        assert_registry_can_generate(
            reg_deepseek_only, modality="audio", model_spec=f"volcengine:{SEED_ICL_2_0_MODEL_ID}"
        )

    # 3. User credential check allows Volcengine speech app_id + access_token + icl_speaker_id
    reg_icl = get_registry_for_credentials(
        speech_api_key="sp-key",
        speech_app_id="app-123",
        speech_access_token="tok-456",
        icl_speaker_id="S_my_slot_1",
    )
    assert reg_icl.settings.volcengine_speech_app_id == "app-123"
    assert reg_icl.settings.volcengine_speech_access_token == "tok-456"
    assert reg_icl.settings.volcengine_icl_speaker_id == "S_my_slot_1"

    u_empty = User(id="u_empty", username="ue", nickname="ue", password_hash="x", provider_credentials={})
    with pytest.raises(HTTPException) as exc_info:
        require_user_credentials_for_generation(
            u_empty, modality="audio", model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}"
        )
    assert exc_info.value.status_code == 400
    assert "百炼 API Key" in str(exc_info.value.detail)


def test_prepare_voice_clone_sample_sync(tmp_path: Path) -> None:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    # 1. Too short (<3.0s) raises clear Chinese ValueError
    short_in = tmp_path / "short.wav"
    short_in.write_bytes(_make_sine_wav_bytes(1.5, sample_rate=44100, channels=2))
    with pytest.raises(ValueError, match="不足 3 秒"):
        prepare_voice_clone_sample_sync(ffmpeg_exe, short_in, tmp_path / "w_short")

    # 2. Normal 4.5s stereo 44.1kHz WAV -> 24000Hz mono 16-bit PCM WAV + SHA-256
    ok_in = tmp_path / "ok.wav"
    ok_in.write_bytes(_make_sine_wav_bytes(4.5, sample_rate=44100, channels=2))
    wav_b, dur_s, sha_hex = prepare_voice_clone_sample_sync(ffmpeg_exe, ok_in, tmp_path / "w_ok")
    assert len(sha_hex) == 64
    assert 3.0 <= dur_s <= 5.0
    assert len(wav_b) < 5 * 1024 * 1024
    with wave.open(io.BytesIO(wav_b), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 24000

    # 3. Long 24.0s WAV -> trimmed to best 15.0s window
    long_in = tmp_path / "long.wav"
    long_in.write_bytes(_make_sine_wav_bytes(24.0, sample_rate=24000, channels=1))
    wav_long, dur_long, _ = prepare_voice_clone_sample_sync(ffmpeg_exe, long_in, tmp_path / "w_long")
    assert 14.5 <= dur_long <= 15.5
    assert len(wav_long) < 5 * 1024 * 1024


@pytest.mark.asyncio
async def test_dashscope_audio_provider_qwen_http_and_cosyvoice_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import websockets as ws_pkg

    fake_wav = _make_sine_wav_bytes(1.0)
    raw_pcm = fake_wav[44:]
    assert _wrap_pcm16le_mono_wav(raw_pcm, sample_rate=24000) == fake_wav
    assert _wrap_pcm16le_mono_wav(fake_wav, sample_rate=24000) == fake_wav

    # Realtime WS error event translation
    ws_err = translate_dashscope_audio_error(
        None,
        {
            "type": "error",
            "event_id": "evt_err_0",
            "error": {"code": "InvalidParameter", "message": "voice not found"},
        },
        model_id=QWEN_TTS_VC_MODEL_ID,
    )
    assert "复刻音色无效" in str(ws_err)

    http_calls: list[tuple[str, str, Any]] = []

    class _FakeResp:
        def __init__(
            self,
            status_code: int,
            data: Any,
            content: bytes = b"",
            headers: dict[str, str] | None = None,
        ) -> None:
            self.status_code = status_code
            self._data = data
            self.content = content
            self.text = json.dumps(data) if isinstance(data, dict) else str(data)
            self.headers = headers or {"content-type": "audio/wav"}

        def json(self) -> Any:
            return self._data

    class _FakeHttpClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeHttpClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
            http_calls.append(("POST", url, json))
            if json.get("model") == "qwen-voice-enrollment":
                act = json["input"]["action"]
                if act == "create":
                    return _FakeResp(200, {"request_id": "req_enr_1", "output": {"voice": "qwen-vc-001"}})
                if act == "delete":
                    return _FakeResp(200, {"request_id": "req_del_1", "output": {}})
            if json.get("model") == "voice-enrollment":
                act = json["input"]["action"]
                if act == "create_voice":
                    return _FakeResp(200, {"request_id": "req_cv_1", "output": {"voice_id": "cosyvoice-v3-001"}})
                if act == "query_voice":
                    return _FakeResp(200, {"request_id": "req_cv_q1", "output": {"status": "OK"}})
                if act == "delete_voice":
                    return _FakeResp(200, {"request_id": "req_cv_del", "output": {}})
            raise AssertionError(f"Unexpected POST {url}: {json}")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeHttpClient)
    monkeypatch.setattr(
        "app.providers.dashscope.audio.create_ssrf_safe_async_client",
        lambda **_kw: _FakeHttpClient(),
    )

    prov = DashScopeAudioProvider(Settings(dashscope_api_key="sk-bailian-test", dashscope_base_url=""))

    # 1. Qwen3-TTS-VC enroll + Realtime WebSocket synthesis (including legacy ID normalization) + delete
    enr = await prov.enroll_qwen_voice(fake_wav, preferred_name="宝宝声音", target_model=LEGACY_QWEN_TTS_VC_MODEL_ID)
    assert enr["voice_id"] == "qwen-vc-001"
    assert enr["target_model"] == QWEN_TTS_VC_MODEL_ID
    assert http_calls[0][1] == "https://dashscope.aliyuncs.com/api/v1/services/audio/tts/customization"
    assert http_calls[0][2]["input"]["target_model"] == QWEN_TTS_VC_MODEL_ID

    qwen_ws_connects: list[tuple[str, dict[str, Any]]] = []
    qwen_sent_msgs: list[dict[str, Any]] = []
    b64_pcm_1 = base64.b64encode(raw_pcm[:1200]).decode("ascii")
    b64_pcm_2 = base64.b64encode(raw_pcm[1200:]).decode("ascii")

    class _FakeQwenRealtimeWS:
        def __init__(self, frames: list[Any]) -> None:
            self._queue = list(frames)

        async def __aenter__(self) -> _FakeQwenRealtimeWS:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send(self, msg: str) -> None:
            qwen_sent_msgs.append(json.loads(msg))

        async def recv(self) -> Any:
            if not self._queue:
                raise ws_pkg.exceptions.ConnectionClosedOK(None, None)
            item = self._queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    def _connect_qwen_ok(url: str, **kwargs: Any) -> _FakeQwenRealtimeWS:
        qwen_ws_connects.append((url, kwargs))
        return _FakeQwenRealtimeWS(
            [
                json.dumps(
                    {
                        "event_id": "evt_created_1",
                        "type": "session.created",
                        "session": {"id": "sess_qwen_rt_1"},
                    }
                ),
                json.dumps(
                    {
                        "event_id": "evt_updated_1",
                        "type": "session.updated",
                        "session": {"id": "sess_qwen_rt_1", "mode": "commit"},
                    }
                ),
                json.dumps({"event_id": "evt_d1", "type": "response.audio.delta", "delta": b64_pcm_1}),
                json.dumps({"event_id": "evt_d2", "type": "response.audio.delta", "delta": b64_pcm_2}),
                json.dumps(
                    {
                        "event_id": "evt_done",
                        "type": "response.done",
                        "response": {"usage": {"characters": 12}},
                    }
                ),
                json.dumps({"event_id": "evt_fin", "type": "session.finished"}),
            ]
        )

    monkeypatch.setattr("app.providers.dashscope.audio.websockets.connect", _connect_qwen_ok)

    # Pass legacy model ID to verify seamless normalization to qwen3-tts-vc-realtime-2026-01-15
    res_qwen = await prov.generate_audio(
        AudioGenerationRequest(
            model_id=LEGACY_QWEN_TTS_VC_MODEL_ID,
            text="取消上班！今天全员放假！",
            voice_id="qwen-vc-001",
        )
    )
    assert res_qwen.media_bytes == fake_wav
    assert res_qwen.mime_type == "audio/wav"
    assert res_qwen.model_id == QWEN_TTS_VC_MODEL_ID
    assert res_qwen.vendor_request_id == "sess_qwen_rt_1"
    assert res_qwen.vendor_task_id == "sess_qwen_rt_1"
    assert res_qwen.metadata["usage"]["characters"] == 12
    assert qwen_ws_connects[0][0] == (f"wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={QWEN_TTS_VC_MODEL_ID}")
    assert qwen_ws_connects[0][1]["additional_headers"] == {"Authorization": "Bearer sk-bailian-test"}
    assert [m["type"] for m in qwen_sent_msgs] == [
        "session.update",
        "input_text_buffer.append",
        "input_text_buffer.commit",
        "session.finish",
    ]
    assert qwen_sent_msgs[0]["session"] == {
        "mode": "commit",
        "voice": "qwen-vc-001",
        "language_type": "Chinese",
        "response_format": "pcm",
        "sample_rate": 24000,
    }
    assert qwen_sent_msgs[1]["text"] == "取消上班！今天全员放假！"

    # Verify Realtime WS error event raises translated RuntimeError with code & vendor_request_id
    monkeypatch.setattr(
        "app.providers.dashscope.audio.websockets.connect",
        lambda url, **kw: _FakeQwenRealtimeWS(
            [
                json.dumps({"type": "session.created", "session": {"id": "sess_err_99"}}),
                json.dumps(
                    {
                        "type": "error",
                        "event_id": "evt_err_99",
                        "error": {"code": "InvalidParameter", "message": "voice does not exist"},
                    }
                ),
            ]
        ),
    )
    with pytest.raises(RuntimeError, match="复刻音色无效") as ws_exc_info:
        await prov.synthesize_qwen_tts_vc("测试错误事件", "bad-voice-id")
    assert getattr(ws_exc_info.value, "vendor_request_id", None) == "sess_err_99"
    assert getattr(ws_exc_info.value, "code", None) == "InvalidParameter"

    assert await prov.delete_voice("qwen-vc-001", QWEN_TTS_VC_MODEL_ID) is True
    assert await prov.delete_voice("qwen-vc-001", LEGACY_QWEN_TTS_VC_MODEL_ID) is True

    # 2. CosyVoice v3 enroll + WebSocket synthesis + delete
    cv_enr = await prov.enroll_cosyvoice(
        fake_wav,
        prefix="MyVoice_99",
        target_model=COSYVOICE_V3_PLUS_MODEL_ID,
        poll_interval_seconds=0.01,
    )
    assert cv_enr["voice_id"] == "cosyvoice-v3-001"
    assert any(
        c[0] == "POST"
        and isinstance(c[2], dict)
        and c[2].get("model") == "voice-enrollment"
        and c[2].get("input", {}).get("action") == "query_voice"
        for c in http_calls
    )
    assert await prov.delete_voice("cosyvoice-v3-001", COSYVOICE_V3_PLUS_MODEL_ID) is True

    sent_ws_msgs: list[dict[str, Any]] = []

    class _FakeWS:
        def __init__(self) -> None:
            self._queue: list[Any] = [
                json.dumps({"header": {"event": "task-started"}}),
                fake_wav[:500],
                fake_wav[500:],
                json.dumps({"header": {"event": "task-finished"}, "payload": {"usage": {"characters": 8}}}),
            ]

        async def __aenter__(self) -> _FakeWS:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send(self, msg: str) -> None:
            sent_ws_msgs.append(json.loads(msg))

        async def recv(self) -> Any:
            return self._queue.pop(0)

    monkeypatch.setattr("app.providers.dashscope.audio.websockets.connect", lambda *a, **kw: _FakeWS())
    res_cv = await prov.generate_audio(
        AudioGenerationRequest(
            model_id=COSYVOICE_V3_PLUS_MODEL_ID,
            text="你好世界",
            voice_id="cosyvoice-v3-001",
            audio_format="wav",
            sample_rate=24000,
        )
    )
    assert res_cv.media_bytes == fake_wav
    assert [m["header"]["action"] for m in sent_ws_msgs] == ["run-task", "continue-task", "finish-task"]
    assert sent_ws_msgs[0]["payload"]["function"] == "SpeechSynthesizer"


@pytest.mark.asyncio
async def test_volcengine_icl_2_0_enroll_and_ndjson_synthesis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_wav = _make_sine_wav_bytes(1.0)
    raw_pcm = fake_wav[44:]
    b64_part1 = base64.b64encode(raw_pcm[:400]).decode("ascii")
    b64_part2 = base64.b64encode(raw_pcm[400:]).decode("ascii")

    # Missing app_id gives clear Chinese guidance
    prov_no_app = VolcengineAudioProvider(Settings(volcengine_speech_api_key="sp-only"))
    with pytest.raises(RuntimeError, match="App ID"):
        await prov_no_app.enroll_icl_2_0(fake_wav, speaker_id="S_slot_01")

    # Missing access_token raises explicit ValueError (never falls back to V3 X-Api-Key)
    prov_no_tok = VolcengineAudioProvider(
        Settings(volcengine_speech_app_id="app-001", volcengine_speech_api_key="sp-only")
    )
    with pytest.raises(ValueError, match="Access Token"):
        await prov_no_tok.enroll_icl_2_0(fake_wav, speaker_id="S_slot_01")

    poll_counter = 0
    uploaded = False

    class _FakeResp:
        def __init__(self, status_code: int, text_or_json: Any, headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self._obj = text_or_json
            self.text = text_or_json if isinstance(text_or_json, str) else json.dumps(text_or_json)
            self.headers = headers or {"X-Tt-Logid": "log_icl_1"}

        def json(self) -> Any:
            return self._obj

    class _FakeHttpClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeHttpClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
            nonlocal poll_counter, uploaded
            if "mega_tts/audio/upload" in url:
                assert headers["Resource-Id"] == "seed-icl-2.0"
                assert headers["Authorization"] == "Bearer;tok-secret"
                assert json["model_type"] == 4
                uploaded = True
                return _FakeResp(200, {"BaseResp": {"StatusCode": 0, "StatusMessage": "OK"}})
            if "mega_tts/status" in url:
                if not uploaded:
                    return _FakeResp(200, {"BaseResp": {"StatusCode": 0}, "status": 0})
                poll_counter += 1
                if poll_counter == 1:
                    return _FakeResp(200, {"BaseResp": {"StatusCode": 0}, "status": 1})
                return _FakeResp(200, {"BaseResp": {"StatusCode": 0}, "status": 2, "version": "v1"})
            if "tts/unidirectional" in url:
                assert headers["X-Api-Resource-Id"] == "seed-icl-2.0"
                if json["req_params"]["speaker"] == "S_bad_slot":
                    return _FakeResp(200, '{"code": 55000000, "message": "speaker not found"}\n')
                if json["req_params"]["speaker"] == "S_truncated":
                    return _FakeResp(200, f'{{"code": 0, "data": "{b64_part1}"}}\n')
                assert json["req_params"]["audio_params"]["format"] == "pcm"
                ndjson = "\n".join(
                    [
                        f'{{"code": 0, "data": "{b64_part1}"}}',
                        f'{{"code": 0, "data": "{b64_part2}"}}',
                        '{"code": 20000000, "message": "ok", "usage": {"text_words": 6}}',
                    ]
                )
                return _FakeResp(200, ndjson)
            raise AssertionError(f"Unexpected POST {url}")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeHttpClient)

    prov = VolcengineAudioProvider(
        Settings(
            volcengine_speech_api_key="sp-key",
            volcengine_speech_app_id="app-001",
            volcengine_speech_access_token="tok-secret",
        )
    )
    enr = await prov.enroll_icl_2_0(fake_wav, speaker_id="S_slot_01", poll_interval_seconds=0.01)
    assert enr["speaker_id"] == "S_slot_01"
    assert enr["status"] == 2
    assert poll_counter == 2

    res = await prov.generate_audio(
        AudioGenerationRequest(
            model_id=SEED_ICL_2_0_MODEL_ID,
            text="欢迎来到火山语音",
            voice_id="S_slot_01",
            audio_format="wav",
            sample_rate=24000,
        )
    )
    assert res.media_bytes == fake_wav
    assert res.model_id == SEED_ICL_2_0_MODEL_ID

    # Truncated NDJSON stream without terminal code=20000000 MUST fail!
    with pytest.raises(RuntimeError, match="未收到结束帧"):
        await prov.generate_audio(
            AudioGenerationRequest(
                model_id=SEED_ICL_2_0_MODEL_ID,
                text="断流测试",
                voice_id="S_truncated",
                audio_format="wav",
            )
        )

    with pytest.raises(RuntimeError, match="音色槽位"):
        await prov.generate_audio(
            AudioGenerationRequest(
                model_id=SEED_ICL_2_0_MODEL_ID,
                text="失败测试",
                voice_id="S_bad_slot",
            )
        )


@pytest.mark.asyncio
async def test_voice_clone_cache_team_byok_isolation_and_independent_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vc_cache.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)

    enroll_calls: list[tuple[str, str]] = []

    async def _fake_enroll_qwen(
        self: DashScopeAudioProvider,
        wav_bytes: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        api_key = self.settings.dashscope_api_key
        enroll_calls.append((api_key, preferred_name))
        return {
            "voice_id": f"qwen_voice_{api_key}_{len(enroll_calls)}",
            "request_id": f"req_{len(enroll_calls)}",
            "target_model": target_model,
        }

    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", _fake_enroll_qwen)

    sample_wav = _make_sine_wav_bytes(4.0)
    try:
        async with session_factory() as db:
            u_alice = User(id="usr_alice", username="alice", nickname="Alice", password_hash="x")
            u_bob = User(id="usr_bob", username="bob", nickname="Bob", password_hash="x")
            db.add_all([u_alice, u_bob])
            await db.commit()

            reg_alice = ModelRegistry(Settings(dashscope_api_key="key_alice"))
            reg_bob = ModelRegistry(Settings(dashscope_api_key="key_bob"))

            # Verify independent audit does NOT clobber an active parent AuditHandle!
            outer_audit = await begin_audit(
                category="audio",
                provider="dashscope",
                model_id=QWEN_TTS_VC_MODEL_ID,
                user_id="usr_alice",
            )
            with outer_audit.bind():
                assert current_audit_handle_var.get() is outer_audit
                clone_a1, hit_a1 = await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="usr_alice",
                    models=reg_alice,
                    provider_name="dashscope",
                    target_model=QWEN_TTS_VC_MODEL_ID,
                    raw_audio_bytes=sample_wav,
                    name="AliceVoice",
                )
                assert current_audit_handle_var.get() is outer_audit
            assert hit_a1 is False
            assert clone_a1.vendor_voice_id == "qwen_voice_key_alice_1"

            # Second call by Alice with SAME audio -> cache hit (0 extra vendor calls!)
            clone_a2, hit_a2 = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_alice",
                models=reg_alice,
                provider_name="dashscope",
                target_model=QWEN_TTS_VC_MODEL_ID,
                raw_audio_bytes=sample_wav,
                name="AliceVoice",
            )
            assert hit_a2 is True
            assert clone_a2.id == clone_a1.id
            assert len(enroll_calls) == 1

            # Bob with SAME audio -> MUST NOT reuse Alice's vendor_voice_id! Enrolls under Bob's own key!
            clone_b1, hit_b1 = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_bob",
                models=reg_bob,
                provider_name="dashscope",
                target_model=QWEN_TTS_VC_MODEL_ID,
                raw_audio_bytes=sample_wav,
                name="BobVoice",
            )
            assert hit_b1 is False
            assert clone_b1.user_id == "usr_bob"
            assert clone_b1.vendor_voice_id == "qwen_voice_key_bob_2"
            assert clone_b1.vendor_voice_id != clone_a1.vendor_voice_id
            assert len(enroll_calls) == 2

            await drain_pending_audit_tasks()
            audit_rows = list(
                (await db.scalars(select(UsageAuditLog).where(UsageAuditLog.category == "voice_enroll"))).all()
            )
            assert len(audit_rows) == 2
            assert all(float(r.cost_cny) == pytest.approx(0.01) for r in audit_rows)
    finally:
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_voice_clones_rest_api_and_volcengine_overwrite_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vc_api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr("app.api.v1.voice_clones.get_storage_provider", lambda: storage)

    deleted_cloud_voices: list[str] = []

    async def _fake_enroll_qwen(
        self: DashScopeAudioProvider,
        wav_bytes: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        return {"voice_id": "ds_voice_api_1", "request_id": "req_1", "target_model": target_model}

    async def _fake_delete_voice(self: DashScopeAudioProvider, vendor_voice_id: str, target_model: str) -> bool:
        deleted_cloud_voices.append(vendor_voice_id)
        return True

    async def _fake_enroll_icl(
        self: VolcengineAudioProvider,
        wav_bytes: bytes,
        speaker_id: str,
        **_kw: Any,
    ) -> dict[str, Any]:
        return {"speaker_id": speaker_id, "status": 2, "request_id": "req_icl"}

    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", _fake_enroll_qwen)
    monkeypatch.setattr(DashScopeAudioProvider, "delete_voice", _fake_delete_voice)
    monkeypatch.setattr(VolcengineAudioProvider, "enroll_icl_2_0", _fake_enroll_icl)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:

            async def _reg(username: str) -> tuple[str, dict[str, str]]:
                res = await client.post(
                    "/api/v1/auth/register",
                    json={"nickname": username, "username": username, "password": "password123"},
                )
                assert res.status_code == 201
                b = res.json()
                return b["user"]["id"], {"Authorization": f"Bearer {b['access_token']}"}

            alice_uid, alice_hdr = await _reg("vcalice01")
            _, bob_hdr = await _reg("vcbob01")

            # Configure Alice's Bailian + Volcengine Speech keys
            upd = await client.put(
                "/api/v1/settings/providers",
                headers=alice_hdr,
                json={
                    "dashscope_api_key": "sk-alice-ds",
                    "volcengine_speech_api_key": "sp-alice",
                    "volcengine_speech_app_id": "app-alice",
                    "volcengine_speech_access_token": "tok-alice",
                    "volcengine_icl_speaker_id": "S_alice_01",
                },
            )
            assert upd.status_code == 200
            assert upd.json()["dashscope_audio_enabled"] is True

            # Enroll via data URI on DashScope Qwen3-TTS-VC
            wav1_b64 = base64.b64encode(_make_sine_wav_bytes(4.0, freq_hz=440.0)).decode("ascii")
            wav2_b64 = base64.b64encode(_make_sine_wav_bytes(4.0, freq_hz=660.0)).decode("ascii")
            enr1 = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=alice_hdr,
                json={
                    "source_audio_url": f"data:audio/wav;base64,{wav1_b64}",
                    "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    "name": "咕咕原声",
                },
            )
            assert enr1.status_code == 200
            body1 = enr1.json()
            assert body1["cache_hit"] is False
            assert body1["vendor_voice_id"] == "ds_voice_api_1"
            assert body1["source_audio_url"] and body1["source_audio_url"].endswith(".wav")
            clone_id = body1["id"]

            # List: Alice sees it, Bob sees empty list (strict isolation!)
            assert len((await client.get("/api/v1/voice-clones", headers=alice_hdr)).json()["items"]) == 1
            assert len((await client.get("/api/v1/voice-clones", headers=bob_hdr)).json()["items"]) == 0

            # Volcengine ICL 2.0 enroll slot S_alice_01 -> second different audio requires confirm_overwrite!
            icl1 = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=alice_hdr,
                json={
                    "source_audio_url": f"data:audio/wav;base64,{wav1_b64}",
                    "target_model": f"volcengine:{SEED_ICL_2_0_MODEL_ID}",
                    "speaker_id": "S_alice_01",
                    "name": "ICL音色A",
                },
            )
            assert icl1.status_code == 200
            assert icl1.json()["train_count"] == 1

            icl_conflict = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=alice_hdr,
                json={
                    "source_audio_url": f"data:audio/wav;base64,{wav2_b64}",
                    "target_model": f"volcengine:{SEED_ICL_2_0_MODEL_ID}",
                    "speaker_id": "S_alice_01",
                    "name": "ICL音色B",
                    "confirm_overwrite": False,
                },
            )
            assert icl_conflict.status_code == 409
            assert icl_conflict.json()["detail"]["code"] == "overwrite_confirmation_required"

            icl2 = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=alice_hdr,
                json={
                    "source_audio_url": f"data:audio/wav;base64,{wav2_b64}",
                    "target_model": f"volcengine:{SEED_ICL_2_0_MODEL_ID}",
                    "speaker_id": "S_alice_01",
                    "name": "ICL音色B",
                    "confirm_overwrite": True,
                },
            )
            assert icl2.status_code == 200
            assert icl2.json()["train_count"] == 2

            # Internal storage URL authorization check (Alice allowed for own key, Bob denied 403!)
            alice_wav_key = storage.build_object_key(
                category=f"users/{alice_uid}/voice",
                filename="alice_ref.wav",
                content_type="audio/wav",
            )
            alice_stored = await storage.put_bytes(
                _make_sine_wav_bytes(4.0, freq_hz=440.0),
                object_key=alice_wav_key,
                content_type="audio/wav",
            )
            bob_idor = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=bob_hdr,
                json={
                    "source_audio_url": alice_stored.public_url,
                    "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                },
            )
            # Bob has no dashscope key yet -> 400; configure Bob's key then verify 403 IDOR block!
            assert bob_idor.status_code == 400
            await client.put(
                "/api/v1/settings/providers",
                headers=bob_hdr,
                json={"dashscope_api_key": "sk-bob-ds"},
            )
            bob_idor2 = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=bob_hdr,
                json={
                    "source_audio_url": alice_stored.public_url,
                    "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                },
            )
            assert bob_idor2.status_code == 403

            # Bob cannot delete Alice's clone; Alice deletes it and DashScope delete_voice is invoked!
            assert (await client.delete(f"/api/v1/voice-clones/{clone_id}", headers=bob_hdr)).status_code == 404
            del_res = await client.delete(f"/api/v1/voice-clones/{clone_id}", headers=alice_hdr)
            assert del_res.status_code == 200
            assert del_res.json()["vendor_deleted"] is True
            assert deleted_cloud_voices == ["ds_voice_api_1"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_direct_runner_progress_source_cleanup_dubbed_versioning_and_vc_team_byok(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dr_vc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    published_events: list[Any] = []

    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "tok"

    async def _fake_unlock(*_a: Any, **_kw: Any) -> bool:
        return True

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        published_events.append(ev)
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    sample_wav = _make_sine_wav_bytes(4.0)
    synth_wav = _make_sine_wav_bytes(1.5)
    ds_synth_requests: list[AudioGenerationRequest] = []
    ds_enroll_keys: list[str] = []

    async def _fake_ds_enroll(
        self: DashScopeAudioProvider,
        wav_bytes: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        ds_enroll_keys.append(self.settings.dashscope_api_key)
        return {
            "voice_id": f"qwen_enrolled_{self.settings.dashscope_api_key}",
            "request_id": "req_enr_dr",
            "target_model": target_model,
        }

    async def _fake_ds_gen(
        self: DashScopeAudioProvider,
        req: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        if on_progress:
            await on_progress(60, "百炼合成中...")
        ds_synth_requests.append(req)
        return MediaGenerationResult(
            provider="dashscope",
            model_id=req.model_id,
            media_bytes=synth_wav,
            mime_type="audio/wav",
            metadata={"duration": 1.5, "usage": {"characters": len(req.text)}},
        )

    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", _fake_ds_enroll)
    monkeypatch.setattr(DashScopeAudioProvider, "generate_audio", _fake_ds_gen)

    # Also mock Seed Audio 1.5 returning a dubbed video URL (data URI for offline mirroring)
    sa15_call_num = 0
    fake_mp4_b64 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom").decode("ascii")

    async def _fake_volc_gen(
        self: VolcengineAudioProvider,
        req: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        nonlocal sa15_call_num
        sa15_call_num += 1
        if on_progress:
            await on_progress(55, "方舟音频合成中...")
        if is_seed_icl_2_0_model(req.model_id):
            return MediaGenerationResult(
                provider="volcengine",
                model_id=SEED_ICL_2_0_MODEL_ID,
                media_bytes=synth_wav,
                mime_type="audio/wav",
                metadata={"duration": 1.5, "speaker_id": req.voice_id, "usage": {"characters": len(req.text)}},
            )
        return MediaGenerationResult(
            provider="volcengine",
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            media_bytes=synth_wav,
            mime_type="audio/wav",
            metadata={
                "duration": 1.5,
                "video_url": f"data:video/mp4;base64,{fake_mp4_b64}",
                "usage": {"duration_ms": 1500},
            },
        )

    monkeypatch.setattr(VolcengineAudioProvider, "generate_audio", _fake_volc_gen)

    try:
        async with session_factory() as db:
            u_alice = User(id="usr_dr_a", username="dra01", nickname="A", password_hash="x")
            u_bob = User(id="usr_dr_b", username="drb01", nickname="B", password_hash="x")
            db.add_all([u_alice, u_bob])
            await db.flush()

            team = Team(id="tm_dr", name="VoiceTeam", owner_id="usr_dr_a")
            db.add(team)
            await db.flush()
            db.add_all(
                [
                    TeamMember(team_id="tm_dr", user_id="usr_dr_a", role="owner"),
                    TeamMember(team_id="tm_dr", user_id="usr_dr_b", role="member"),
                ]
            )

            # Store a shared reference audio in local storage
            ref_key = storage.build_object_key(category="canvas/cvs_dr", filename="ref.wav", content_type="audio/wav")
            stored_ref = await storage.put_bytes(sample_wav, object_key=ref_key, content_type="audio/wav")

            cvs = Canvas(
                id="cvs_dr",
                user_id="usr_dr_a",
                team_id="tm_dr",
                space_type="team",
                title="Team Voice Clone Canvas",
                settings={
                    "character_cards": sanitize_character_cards(
                        [
                            {
                                "id": "chr_gugu",
                                "name": "咕咕",
                                # Incompatible Volcengine preset MUST NOT be passed to DashScope!
                                "voice_id": "zh_female_warm",
                                "voice_clone_id": "vcl_alice_private",
                                "voice_model_spec": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                                "voice_reference_audio_url": stored_ref.public_url,
                            }
                        ]
                    )
                },
            )
            db.add(cvs)
            await db.flush()

            # Seed Alice's private clone row
            db.add(
                UserVoiceClone(
                    id="vcl_alice_private",
                    user_id="usr_dr_a",
                    provider="dashscope",
                    target_model=QWEN_TTS_VC_MODEL_ID,
                    vendor_voice_id="qwen_alice_secret_voice",
                    name="Alice咕咕",
                    source_audio_sha256="a" * 64,
                    status="ready",
                )
            )

            # Audio node previously marked uploaded (testing is_uploaded cleanup + generated source stamp!)
            aud_node = CanvasNode(
                id="nod_vc_aud",
                canvas_id="cvs_dr",
                node_type="audio",
                title="咕咕新台词",
                status="done",
                config={
                    "prompt": "",
                    "model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    "params": {
                        "is_uploaded": True,
                        "source": "upload",
                        "voice_clone_id": "vcl_alice_private",
                        "voice_reference_audio_url": stored_ref.public_url,
                    },
                },
                output={"url": stored_ref.public_url, "source": "upload"},
            )
            # Ref audio node connected via edge to authorize storage key cleanly
            ref_node = CanvasNode(
                id="nod_ref_aud",
                canvas_id="cvs_dr",
                node_type="audio",
                title="参考人声",
                status="done",
                config={},
                output={"url": stored_ref.public_url, "object_key": stored_ref.object_key},
            )
            db.add_all([aud_node, ref_node])
            db.add(
                CanvasEdge(
                    id="edg_ref_to_vc",
                    canvas_id="cvs_dr",
                    source_node_id="nod_ref_aud",
                    target_node_id="nod_vc_aud",
                )
            )
            await db.commit()

            # 1. Bob runs generation on shared canvas referencing Alice's `vcl_alice_private`:
            #    - External `on_progress` callback receives progress updates!
            #    - Bob does NOT use `qwen_alice_secret_voice`; Bob enrolls under Bob's own DashScope key!
            #    - `purpose` forced to "voice" (no "[纯音乐氛围配乐]" prefix!)
            #    - Incompatible `zh_female_warm` preset NOT sent to DashScope!
            #    - `result_entry` gets `source="generated"` + `generation_provider="dashscope"`,
            #      and `node.config["params"]` has `is_uploaded` & `source` cleared!
            progress_log: list[tuple[int, str]] = []

            async def _ext_progress(pct: int, msg: str) -> None:
                progress_log.append((pct, msg))

            reg_bob = ModelRegistry(Settings(dashscope_api_key="bob_ds_key"))
            out_bob = await execute_node_directly(
                db=db,
                node=aud_node,
                prompt="@咕咕 明天取消上班！",
                models=reg_bob,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params=dict(aud_node.config["params"]),
                requester_user_id="usr_dr_b",
                on_progress=_ext_progress,
            )
            assert len(progress_log) >= 2
            assert any(p == 60 for p, _ in progress_log)
            assert ds_enroll_keys == ["bob_ds_key"]
            assert len(ds_synth_requests) == 1
            assert ds_synth_requests[0].voice_id == "qwen_enrolled_bob_ds_key"
            assert ds_synth_requests[0].text == "明天取消上班！"
            assert not ds_synth_requests[0].text.startswith("[纯音乐氛围配乐]")
            assert out_bob["purpose"] == "voice"
            assert out_bob["source"] == "generated"
            assert out_bob["generation_provider"] == "dashscope"

            refreshed_aud = await db.get(CanvasNode, "nod_vc_aud")
            assert refreshed_aud is not None
            assert "is_uploaded" not in (refreshed_aud.config.get("params") or {})
            assert "source" not in (refreshed_aud.config.get("params") or {})

            # 2. Volcengine ICL 2.0 Mode A (explicit S_... with no ref audio -> direct synthesis)
            icl_node = CanvasNode(
                id="nod_icl_direct",
                canvas_id="cvs_dr",
                node_type="audio",
                title="ICL直连配音",
                status="idle",
                config={"model": f"volcengine:{SEED_ICL_2_0_MODEL_ID}", "params": {"speaker_id": "S_direct_99"}},
                output={},
            )
            db.add(icl_node)
            await db.commit()
            reg_volc = ModelRegistry(Settings(volcengine_speech_api_key="sp_key", volcengine_ark_api_key="ark_key"))
            out_icl = await execute_node_directly(
                db=db,
                node=icl_node,
                prompt="火山直连合成测试",
                models=reg_volc,
                storage=storage,
                model_spec=f"volcengine:{SEED_ICL_2_0_MODEL_ID}",
                params={"speaker_id": "S_direct_99"},
                requester_user_id="usr_dr_a",
            )
            assert out_icl["purpose"] == "voice"
            assert out_icl["source"] == "generated"
            assert out_icl["generation_provider"] == "volcengine"

            # 3. Seed Audio 1.5 `dubbed_video_url` stacks versions IN PLACE on re-run!
            dub_aud_node = CanvasNode(
                id="nod_sa15_dub",
                canvas_id="cvs_dr",
                node_type="audio",
                title="视频配音",
                status="idle",
                config={"model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}", "params": {}},
                output={},
            )
            db.add(dub_aud_node)
            await db.commit()

            out_run1 = await execute_node_directly(
                db=db,
                node=dub_aud_node,
                prompt="第一版配音",
                models=reg_volc,
                storage=storage,
                model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                params={},
                requester_user_id="usr_dr_a",
            )
            derived_vid_id = out_run1.get("derived_dubbed_video_node_id")
            assert derived_vid_id
            assert derived_vid_id in out_run1["spawned_audio_derived_node_ids"]
            assert "updated_dubbed_video_node_id" not in out_run1

            # Second run MUST append v2 in place on `derived_vid_id` without spawning a 2nd video node!
            published_events.clear()
            dub_aud_node_fresh = await db.get(CanvasNode, "nod_sa15_dub")
            assert dub_aud_node_fresh is not None
            out_run2 = await execute_node_directly(
                db=db,
                node=dub_aud_node_fresh,
                prompt="第二版配音",
                models=reg_volc,
                storage=storage,
                model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                params={},
                requester_user_id="usr_dr_a",
            )
            assert out_run2["derived_dubbed_video_node_id"] == derived_vid_id
            assert out_run2["updated_dubbed_video_node_id"] == derived_vid_id
            assert out_run2["updated_dubbed_video_before_version"] == 1
            assert out_run2["updated_dubbed_video_before_status"] == "done"
            assert derived_vid_id not in out_run2.get("spawned_audio_derived_node_ids", [])

            derived_vid = await db.get(CanvasNode, derived_vid_id)
            assert derived_vid is not None
            assert derived_vid.version == 2
            assert len(derived_vid.output["versions"]) == 2

            # Verify canvas.patch SSE event emitted with updated dubbed video node
            patch_events = [e for e in published_events if getattr(e, "type", "") == "canvas.patch"]
            assert patch_events
            patched_node_ids = {n["id"] for n in patch_events[-1].data["nodes"]}
            assert derived_vid_id in patched_node_ids
    finally:
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_cosyvoice_enroll_polling_undeployed_http_error_timeout_and_ws_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_wav = _make_sine_wav_bytes(1.0)
    prov = DashScopeAudioProvider(Settings(dashscope_api_key="sk-bailian-test", dashscope_base_url=""))

    class _FakeResp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data
            self.text = json.dumps(data) if isinstance(data, dict) else str(data)
            self.headers = {"x-request-id": "req_hdr_1"}

        def json(self) -> Any:
            return self._data

    def _patch_http(handler: Any) -> None:
        class _Client:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> _Client:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
                return handler(url, headers, json)

        monkeypatch.setattr(httpx, "AsyncClient", _Client)

    # 1. Empty initial status MUST poll query_voice until OK
    q_count = 0

    def _empty_then_ok(_u: str, _h: dict[str, str], body: dict[str, Any]) -> _FakeResp:
        nonlocal q_count
        act = body["input"]["action"]
        if act == "create_voice":
            return _FakeResp(200, {"request_id": "req_e1", "output": {"voice_id": "cv_empty_1"}})
        q_count += 1
        st = "DEPLOYING" if q_count == 1 else "OK"
        return _FakeResp(200, {"request_id": f"req_q{q_count}", "output": {"status": st}})

    _patch_http(_empty_then_ok)
    res_ok = await prov.enroll_cosyvoice(fake_wav, prefix="okv", poll_interval_seconds=0.01, timeout_seconds=1.0)
    assert res_ok["voice_id"] == "cv_empty_1"
    assert q_count == 2

    # 2. UNDEPLOYED rejection (during poll) raises RuntimeError
    def _poll_undeployed(_u: str, _h: dict[str, str], body: dict[str, Any]) -> _FakeResp:
        if body["input"]["action"] == "create_voice":
            return _FakeResp(200, {"request_id": "req_u1", "output": {"voice_id": "cv_und_1"}})
        return _FakeResp(200, {"request_id": "req_u2", "output": {"status": "UNDEPLOYED"}})

    _patch_http(_poll_undeployed)
    with pytest.raises(RuntimeError, match="UNDEPLOYED"):
        await prov.enroll_cosyvoice(fake_wav, prefix="und", poll_interval_seconds=0.01, timeout_seconds=1.0)

    # 3. Poll HTTP error raises translated RuntimeError with attached request_id/status_code
    def _poll_http_err(_u: str, _h: dict[str, str], body: dict[str, Any]) -> _FakeResp:
        if body["input"]["action"] == "create_voice":
            return _FakeResp(200, {"request_id": "req_h1", "output": {"voice_id": "cv_err_1"}})
        return _FakeResp(500, {"request_id": "req_h2", "code": "InternalError", "message": "boom"})

    _patch_http(_poll_http_err)
    with pytest.raises(RuntimeError, match="InternalError") as err_info:
        await prov.enroll_cosyvoice(fake_wav, prefix="err", poll_interval_seconds=0.01, timeout_seconds=1.0)
    assert getattr(err_info.value, "status_code", None) == 500
    assert getattr(err_info.value, "vendor_request_id", None) == "req_h2"

    # 4. Timeout MUST raise TimeoutError (never return success!)
    def _poll_timeout(_u: str, _h: dict[str, str], body: dict[str, Any]) -> _FakeResp:
        if body["input"]["action"] == "create_voice":
            return _FakeResp(200, {"request_id": "req_t1", "output": {"voice_id": "cv_to_1"}})
        return _FakeResp(200, {"request_id": "req_t2", "output": {"status": "DEPLOYING"}})

    _patch_http(_poll_timeout)
    with pytest.raises(TimeoutError, match="超时"):
        await prov.enroll_cosyvoice(fake_wav, prefix="tmo", poll_interval_seconds=0.01, timeout_seconds=0.03)

    # 5. P2-6: Uppercase format="MP3" preserved & streaming WAV duplicate RIFF header stripped + sizes patched
    sent_params: list[dict[str, Any]] = []

    class _FakeWSFormat:
        def __init__(self, msgs: list[Any]) -> None:
            self._queue = list(msgs)

        async def __aenter__(self) -> _FakeWSFormat:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send(self, msg: str) -> None:
            sent_params.append(json.loads(msg))

        async def recv(self) -> Any:
            return self._queue.pop(0)

    monkeypatch.setattr(
        "app.providers.dashscope.audio.websockets.connect",
        lambda *a, **kw: _FakeWSFormat(
            [
                json.dumps({"header": {"event": "task-started"}}),
                b"ID3mp3payload",
                json.dumps({"header": {"event": "task-finished"}}),
            ]
        ),
    )
    res_mp3 = await prov.synthesize_cosyvoice_ws("测试大写格式", "cv_1", format="  MP3 ")
    assert res_mp3.mime_type == "audio/mpeg"
    assert sent_params[0]["payload"]["parameters"]["format"] == "mp3"

    # Duplicate RIFF header on 2nd chunk + placeholder 0xFFFFFFFF sizes on 1st chunk
    part_a = bytearray(fake_wav[:500])
    struct.pack_into("<I", part_a, 4, 0xFFFFFFFF)
    struct.pack_into("<I", part_a, 40, 0xFFFFFFFF)
    part_b = fake_wav[:44] + fake_wav[500:]  # duplicate 44-byte RIFF header!
    monkeypatch.setattr(
        "app.providers.dashscope.audio.websockets.connect",
        lambda *a, **kw: _FakeWSFormat(
            [
                json.dumps({"header": {"event": "task-started"}}),
                bytes(part_a),
                part_b,
                json.dumps({"header": {"event": "task-finished"}}),
            ]
        ),
    )
    res_wav = await prov.synthesize_cosyvoice_ws("测试流式WAV", "cv_1", format="WAV")
    assert res_wav.media_bytes == fake_wav


@pytest.mark.asyncio
async def test_alembic_0011_split_unique_indexes_and_prep_hardening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app.services.voice_clone_prep import (
        _LOCAL_FALLBACK_LOCKS,
        VOLCENGINE_ICL_MAX_TRAIN_COUNT,
        _acquire_distributed_lock,
        _find_cached_ready_clone,
    )

    # 1. Verify Alembic 0010 -> 0011 upgrade & downgrade index behavior
    mig10_path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0010_user_voice_clones.py"
    mig11_path = (
        Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0011_split_voice_clone_unique_indexes.py"
    )
    spec10 = importlib.util.spec_from_file_location("mig_0010_b", mig10_path)
    spec11 = importlib.util.spec_from_file_location("mig_0011", mig11_path)
    assert spec10 and spec10.loader and spec11 and spec11.loader
    mig10 = importlib.util.module_from_spec(spec10)
    mig11 = importlib.util.module_from_spec(spec11)
    spec10.loader.exec_module(mig10)
    spec11.loader.exec_module(mig11)
    assert mig11.revision == "0011_split_vc_unique_indexes"
    assert len(mig11.revision) <= 32
    assert mig11.down_revision == "0010_user_voice_clones"

    sync_engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig11.db'}")
    with sync_engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE users (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(sa.text("INSERT INTO users (id) VALUES ('u1')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig10.upgrade()
            mig11.upgrade()
        idx_names = {ix["name"] for ix in sa.inspect(conn).get_indexes("user_voice_clones")}
        assert "uq_user_voice_clones_active_sha" not in idx_names
        assert "uq_user_voice_clones_active_sha_ds" in idx_names
        assert "uq_user_voice_clones_active_sha_volc" in idx_names

        cols = (
            "(id, user_id, provider, target_model, vendor_voice_id, name, "
            "source_audio_sha256, status, train_count, meta)"
        )
        # Volcengine allows same SHA across S_1 and S_2!
        conn.execute(
            sa.text(
                f"INSERT INTO user_voice_clones {cols} VALUES "
                "('v_s1', 'u1', 'volcengine', 'seed-icl-2.0', 'S_1', 'slot1', 'sha_same', 'ready', 1, '{}'), "
                "('v_s2', 'u1', 'volcengine', 'seed-icl-2.0', 'S_2', 'slot2', 'sha_same', 'ready', 1, '{}')"
            )
        )
        # Duplicate Volcengine same SHA + SAME slot S_1 MUST fail!
        with pytest.raises(IntegrityError):
            conn.execute(
                sa.text(
                    f"INSERT INTO user_voice_clones {cols} VALUES "
                    "('v_s1_dup', 'u1', 'volcengine', 'seed-icl-2.0', 'S_1', 'dup', 'sha_same', 'enrolling', 1, '{}')"
                )
            )
        # DashScope still enforces active-SHA uniqueness across ready + enrolling!
        conn.execute(
            sa.text(
                f"INSERT INTO user_voice_clones {cols} VALUES "
                "('d_1', 'u1', 'dashscope', 'qwen3-tts-vc-2026-01-22', 'vid_1', 'ds1', 'sha_ds', 'ready', 1, '{}')"
            )
        )
        with pytest.raises(IntegrityError):
            conn.execute(
                sa.text(
                    f"INSERT INTO user_voice_clones {cols} VALUES "
                    "('d_2', 'u1', 'dashscope', 'qwen3-tts-vc-2026-01-22', '', 'ds2', 'sha_ds', 'enrolling', 1, '{}')"
                )
            )
    with sync_engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM user_voice_clones"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig11.downgrade()
        idx_down = {ix["name"] for ix in sa.inspect(conn).get_indexes("user_voice_clones")}
        assert "uq_user_voice_clones_active_sha" in idx_down
        assert "uq_user_voice_clones_active_sha_ds" not in idx_down
        assert "uq_user_voice_clones_active_sha_volc" not in idx_down
    sync_engine.dispose()

    # 2. SQL pushdown, stale enrolling reaper, 10-train quota guard, savepoint no-expire, local lock cleanup
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'prep_hardening.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    sample_wav = _make_sine_wav_bytes(4.0)
    sample_wav_2 = _make_sine_wav_bytes(4.0, freq_hz=550.0)
    enroll_calls = 0

    async def _fake_enroll_icl(
        self: VolcengineAudioProvider, wav_bytes: bytes, speaker_id: str, **_kw: Any
    ) -> dict[str, Any]:
        nonlocal enroll_calls
        enroll_calls += 1
        return {"speaker_id": speaker_id, "status": 2, "request_id": f"req_{enroll_calls}"}

    monkeypatch.setattr(VolcengineAudioProvider, "enroll_icl_2_0", _fake_enroll_icl)

    try:
        async with session_factory() as db:
            u1 = User(id="usr_h1", username="h1", nickname="H1", password_hash="x")
            db.add(u1)
            await db.commit()

            reg = ModelRegistry(
                Settings(
                    volcengine_speech_app_id="app1",
                    volcengine_speech_access_token="tok1",
                    volcengine_speech_api_key="sp1",
                )
            )
            # Enroll same audio to S_slot_A AND S_slot_B -> both succeed!
            r_a, hit_a = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_h1",
                models=reg,
                provider_name="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                raw_audio_bytes=sample_wav,
                speaker_id="S_slot_A",
            )
            r_b, hit_b = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_h1",
                models=reg,
                provider_name="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                raw_audio_bytes=sample_wav,
                speaker_id="S_slot_B",
            )
            assert not hit_a and not hit_b
            assert r_a.vendor_voice_id == "S_slot_A"
            assert r_b.vendor_voice_id == "S_slot_B"

            # SQL pushdown finds S_slot_A even though S_slot_B was updated more recently!
            found_a = await _find_cached_ready_clone(
                db,
                requester_user_id="usr_h1",
                provider="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                sha256_hex=r_a.source_audio_sha256,
                speaker_id="S_slot_A",
            )
            assert found_a is not None and found_a.id == r_a.id

            # Stale `enrolling` row (>360s old) is reaped cleanly inside lock (with or without Redis)!
            stale_row = UserVoiceClone(
                id="vcl_stale_1",
                user_id="usr_h1",
                provider="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                vendor_voice_id="S_slot_C",
                name="stale",
                source_audio_sha256=r_a.source_audio_sha256,
                status="enrolling",
                train_count=1,
                meta={},
                updated_at=datetime.now(UTC) - timedelta(seconds=400),
            )
            db.add(stale_row)
            await db.commit()
            r_c, hit_c = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_h1",
                models=reg,
                provider_name="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                raw_audio_bytes=sample_wav,
                speaker_id="S_slot_C",
            )
            assert not hit_c and r_c.status == "ready"
            stale_reloaded = await db.get(UserVoiceClone, "vcl_stale_1")
            assert stale_reloaded is not None and stale_reloaded.status == "failed"
            assert stale_reloaded.meta.get("error") == "stale_enrolling_recovered"

            # 10-train quota guard rejects 11th train BEFORE calling vendor!
            db.add(
                UserVoiceClone(
                    id="vcl_max10",
                    user_id="usr_h1",
                    provider="volcengine",
                    target_model=SEED_ICL_2_0_MODEL_ID,
                    vendor_voice_id="S_slot_FULL",
                    name="full",
                    source_audio_sha256="b" * 64,
                    status="ready",
                    train_count=VOLCENGINE_ICL_MAX_TRAIN_COUNT,
                    meta={},
                )
            )
            await db.commit()
            calls_before = enroll_calls
            with pytest.raises(ValueError, match="10 次训练上限"):
                await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="usr_h1",
                    models=reg,
                    provider_name="volcengine",
                    target_model=SEED_ICL_2_0_MODEL_ID,
                    raw_audio_bytes=sample_wav_2,
                    speaker_id="S_slot_FULL",
                    confirm_overwrite=True,
                )
            assert enroll_calls == calls_before

            # P1-0 savepoint insert: IntegrityError on flush MUST NOT expire outer ORM object `u1`!
            orig_flush = db.flush

            async def _boom_once_flush(*args: Any, **kwargs: Any) -> None:
                monkeypatch.setattr(db, "flush", orig_flush)
                raise IntegrityError("INSERT", {}, Exception("simulated race"))

            monkeypatch.setattr(db, "flush", _boom_once_flush)
            with pytest.raises(RuntimeError, match="正在复刻注册中"):
                await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="usr_h1",
                    models=reg,
                    provider_name="volcengine",
                    target_model=SEED_ICL_2_0_MODEL_ID,
                    raw_audio_bytes=sample_wav_2,
                    speaker_id="S_slot_RACE",
                )
            # Outer session object `u1` MUST remain unexpired (no MissingGreenlet)!
            assert u1.username == "h1"

            # Local fallback lock yields False, cleans up idle keys & raises RuntimeError on timeout
            monkeypatch.setattr(
                "app.services.voice_clone_prep.get_redis",
                lambda: (_ for _ in ()).throw(ConnectionError("redis offline")),
            )
            loop = asyncio.get_running_loop()
            async with _acquire_distributed_lock(
                "test:lock:k1", ttl_seconds=10, wait_timeout_seconds=1.0
            ) as is_dist_local:
                assert is_dist_local is False
                with pytest.raises(RuntimeError, match="复刻注册中"):
                    async with _acquire_distributed_lock("test:lock:k1", ttl_seconds=10, wait_timeout_seconds=0.05):
                        pass
            assert "test:lock:k1" not in (_LOCAL_FALLBACK_LOCKS.get(loop) or {})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_volcengine_icl_retrain_race_and_probe_dashscope_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.providers.dashscope.audio import probe_dashscope_audio_connection

    fake_wav = _make_sine_wav_bytes(1.0)
    uploaded = False
    post_upload_polls = 0

    class _FakeResp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data
            self.text = json.dumps(data)
            self.headers = {"X-Tt-Logid": "log_retrain"}

        def json(self) -> Any:
            return self._data

    class _RetrainClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _RetrainClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
            nonlocal uploaded, post_upload_polls
            if "mega_tts/audio/upload" in url:
                uploaded = True
                return _FakeResp(200, {"BaseResp": {"StatusCode": 0}})
            if "mega_tts/status" in url:
                if not uploaded:
                    # Pre-upload snapshot sees previous ready state v1
                    return _FakeResp(
                        200,
                        {"BaseResp": {"StatusCode": 0}, "status": 2, "version": "v1", "demo_audio": "old.wav"},
                    )
                post_upload_polls += 1
                if post_upload_polls == 1:
                    # Stale status=2 with identical v1 -> MUST be skipped!
                    return _FakeResp(
                        200,
                        {"BaseResp": {"StatusCode": 0}, "status": 2, "version": "v1", "demo_audio": "old.wav"},
                    )
                # Poll 2 reflects updated version v2 -> accepted!
                return _FakeResp(
                    200,
                    {"BaseResp": {"StatusCode": 0}, "status": 2, "version": "v2", "demo_audio": "new.wav"},
                )
            if "voice-enrollment" in str(json.get("model", "")):
                assert json["input"]["action"] == "list_voice"
                assert json["input"]["page_size"] == 1
                if headers.get("Authorization") == "Bearer sk-bad":
                    return _FakeResp(401, {"code": "InvalidApiKey", "message": "bad key"})
                return _FakeResp(200, {"output": {"voice_list": []}})
            raise AssertionError(f"Unexpected URL {url}")

    monkeypatch.setattr(httpx, "AsyncClient", _RetrainClient)
    prov = VolcengineAudioProvider(Settings(volcengine_speech_app_id="app1", volcengine_speech_access_token="tok1"))
    enr = await prov.enroll_icl_2_0(fake_wav, speaker_id="S_retrain", poll_interval_seconds=0.01)
    assert post_upload_polls == 2
    assert enr["version"] == "v2"

    ok_good, msg_good = await probe_dashscope_audio_connection("sk-good")
    assert ok_good is True and "声音复刻可用" in msg_good
    ok_bad, msg_bad = await probe_dashscope_audio_connection("sk-bad")
    assert ok_bad is False and "InvalidApiKey" in msg_bad


@pytest.mark.asyncio
async def test_voice_clones_api_trimmed_clean_wav_and_download_error_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vc_trim.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr("app.api.v1.voice_clones.get_storage_provider", lambda: storage)

    async def _fake_enroll_qwen(
        self: DashScopeAudioProvider,
        wav_bytes: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        return {"voice_id": "ds_trimmed_1", "request_id": "req_t1", "target_model": target_model}

    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", _fake_enroll_qwen)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            reg = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "trimmer", "username": "trimmer01", "password": "password123"},
            )
            assert reg.status_code == 201
            hdr = {"Authorization": f"Bearer {reg.json()['access_token']}"}
            await client.put(
                "/api/v1/settings/providers",
                headers=hdr,
                json={"dashscope_api_key": "sk-trim-ds"},
            )
            cvs = await client.post(
                "/api/v1/canvases",
                headers=hdr,
                json={"title": "Trim Canvas", "space_type": "personal", "seed_starter_node": False},
            )
            cid = cvs.json()["id"]
            src_key = storage.build_object_key(
                category=f"canvas/{cid}", filename="long_src.wav", content_type="audio/wav"
            )
            stored_src = await storage.put_bytes(
                _make_sine_wav_bytes(6.0), object_key=src_key, content_type="audio/wav"
            )
            async with session_factory() as seed_db:
                seed_db.add(
                    CanvasNode(
                        id="nod_src_trim",
                        canvas_id=cid,
                        node_type="audio",
                        title="原音频",
                        status="done",
                        config={},
                        output={"url": stored_src.public_url, "object_key": stored_src.object_key},
                    )
                )
                await seed_db.commit()

            # Enrolling with start_sec/end_sec uploads clean WAV under canvas/{cid}/voice_clones/...!
            enr = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=hdr,
                json={
                    "audio_node_id": "nod_src_trim",
                    "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    "start_sec": 0.5,
                    "end_sec": 4.5,
                    "name": "裁剪片段",
                },
            )
            assert enr.status_code == 200
            body = enr.json()
            assert body["source_audio_url"] != stored_src.public_url
            assert f"canvas/{cid}/voice_clones/" in body["source_audio_url"]
            assert body["source_audio_url"].endswith(".wav")

            # P2-7: SSRF/network error returns clean HTTP 400 (never 500!)
            bad_url_res = await client.post(
                "/api/v1/voice-clones/enroll",
                headers=hdr,
                json={
                    "source_audio_url": "http://127.0.0.1/secret.wav",
                    "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                },
            )
            assert bad_url_res.status_code == 400
            assert "不安全" in bad_url_res.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_llm_enum_incomplete_video_safe_progress_and_audit_p2_fixes() -> None:
    import asyncio
    from enum import Enum

    from app.orchestration.direct_runner import ExecutionCancelledError
    from app.providers.dashscope.video import _safe_progress as ds_safe_progress
    from app.providers.deepseek.llm import _check_deepseek_response_error
    from app.providers.volcengine.video import _safe_progress as volc_safe_progress
    from app.services.usage_audit import _scrub_sensitive_text, resolve_key_source

    class _FakeReason(Enum):
        CONTENT_FILTER = "content_filter"

    # P2-5a: DeepSeek incomplete_details Enum uses coerced string value, not "_FakeReason.CONTENT_FILTER"
    with pytest.raises(RuntimeError) as ds_exc:
        _check_deepseek_response_error(
            {"status": "incomplete", "incomplete_details": {"reason": _FakeReason.CONTENT_FILTER}},
            out_text="partial",
        )
    assert str(ds_exc.value) == "DeepSeek response incomplete: content_filter"
    assert getattr(ds_exc.value, "code", None) == "content_filter"

    # P2-5b: video _safe_progress swallows normal exceptions but re-raises ExecutionCancelledError & CancelledError
    async def _boom_normal(_p: int, _m: str) -> None:
        raise ValueError("ui socket closed")

    async def _boom_exec_cancel(_p: int, _m: str) -> None:
        raise ExecutionCancelledError("user stopped")

    async def _boom_async_cancel(_p: int, _m: str) -> None:
        raise asyncio.CancelledError()

    await ds_safe_progress(_boom_normal, 50, "running")
    await volc_safe_progress(_boom_normal, 50, "running")
    with pytest.raises(ExecutionCancelledError):
        await ds_safe_progress(_boom_exec_cancel, 50, "running")
    with pytest.raises(ExecutionCancelledError):
        await volc_safe_progress(_boom_exec_cancel, 50, "running")
    with pytest.raises(asyncio.CancelledError):
        await ds_safe_progress(_boom_async_cancel, 50, "running")
    with pytest.raises(asyncio.CancelledError):
        await volc_safe_progress(_boom_async_cancel, 50, "running")

    # P2-8: Semicolon Bearer redaction & voice_enroll key_source resolution
    scrubbed = _scrub_sensitive_text("Authorization: Bearer;tok_secret_12345678 and Bearer abcdefgh1234")
    assert "tok_secret_12345678" not in scrubbed
    assert "abcdefgh1234" not in scrubbed
    assert "Bearer;***REDACTED***" in scrubbed
    assert "Bearer ***REDACTED***" in scrubbed

    assert (
        resolve_key_source(
            "volcengine",
            category="voice_enroll",
            model_id=SEED_ICL_2_0_MODEL_ID,
            user_credentials={"volcengine_speech_access_token": "tok_only"},
        )
        == "byok"
    )


@pytest.mark.asyncio
async def test_r2_audit_voice_clone_hardening_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app.providers.dashscope.audio import (
        _assemble_streaming_wav_chunks,
        probe_dashscope_audio_connection,
    )
    from app.providers.dashscope.video import probe_dashscope_connection
    from app.providers.volcengine.audio import (
        _assemble_icl_wav_audio,
        _patch_streaming_wav_header,
    )
    from app.storage.base import StorageObjectTooLargeError

    # 1. R2-P2-2: Non-ASCII / newline API key rejected cleanly by both DashScope probes
    for bad_key in ("sk-中文密钥", "sk-line1\nline2", "sk-line1\r\nline2"):
        ok_a, msg_a = await probe_dashscope_audio_connection(bad_key)
        assert ok_a is False and "ASCII" in msg_a
        res_v = await probe_dashscope_connection(bad_key, "llm-demo")
        assert res_v["ok"] is False and res_v["status"] == "auth_error" and "ASCII" in res_v["detail"]

    # 2. R2-P2-5: Empty leading chunk + RIFF subchunk walking + trailing metadata preservation
    base_wav = _make_sine_wav_bytes(0.5)
    # Empty leading chunk must NOT strip the real WAV header from chunk 1!
    assembled_empty_lead = _assemble_streaming_wav_chunks([b"", base_wav[:500], base_wav[:44] + base_wav[500:]])
    assert assembled_empty_lead == base_wav
    assert _assemble_icl_wav_audio([b"", base_wav[:500], base_wav[:44] + base_wav[500:]], 24000) == base_wav

    # Valid WAV with odd-sized leading LIST chunk containing b"data" + trailing LIST metadata chunk
    fmt_chunk = base_wav[12:36]  # 24 bytes: b"fmt " + size(16) + 16 bytes
    pcm_payload = base_wav[44:]
    lead_list_body = b"INFOdata_inside_tag"  # 19 bytes (odd -> requires 1 pad byte!)
    lead_list_chunk = b"LIST" + struct.pack("<I", len(lead_list_body)) + lead_list_body + b"\x00"
    data_chunk = b"data" + struct.pack("<I", len(pcm_payload)) + pcm_payload
    trail_body = b"INFOtrailing_meta!"  # 18 bytes (even)
    trail_chunk = b"LIST" + struct.pack("<I", len(trail_body)) + trail_body
    riff_body = b"WAVE" + fmt_chunk + lead_list_chunk + data_chunk + trail_chunk
    valid_meta_wav = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
    assert _assemble_streaming_wav_chunks([valid_meta_wav]) == valid_meta_wav
    assert _patch_streaming_wav_header(valid_meta_wav) == valid_meta_wav
    assert _assemble_icl_wav_audio([valid_meta_wav], 24000) == valid_meta_wav

    # 3. R2-P2-3: Volcengine enroll_icl_2_0 stale status=3 grace window + explicit per-request timeouts
    fake_wav = _make_sine_wav_bytes(1.0)
    retry_uploaded = False
    retry_polls = 0
    seen_timeouts: list[tuple[str, Any]] = []

    def _mock_transport_handler(request: httpx.Request) -> httpx.Response:
        nonlocal retry_uploaded, retry_polls
        url = str(request.url)
        seen_timeouts.append((url, request.extensions.get("timeout")))
        if "mega_tts/audio/upload" in url:
            retry_uploaded = True
            return httpx.Response(200, json={"BaseResp": {"StatusCode": 0}})
        if "mega_tts/status" in url:
            if not retry_uploaded:
                # Pre-upload status was 3 (previous failed attempt)
                return httpx.Response(200, json={"BaseResp": {"StatusCode": 0}, "status": 3})
            retry_polls += 1
            if retry_polls == 1:
                # Eventually-consistent stale status=3 -> MUST be tolerated within grace window!
                return httpx.Response(200, json={"BaseResp": {"StatusCode": 0}, "status": 3})
            return httpx.Response(200, json={"BaseResp": {"StatusCode": 0}, "status": 2, "version": "v3"})
        raise AssertionError(f"Unexpected URL {url}")

    real_transport = httpx.MockTransport(_mock_transport_handler)
    prov_volc = VolcengineAudioProvider(
        Settings(volcengine_speech_app_id="app1", volcengine_speech_access_token="tok1")
    )
    prov_volc._http_client = httpx.AsyncClient(transport=real_transport)
    prov_volc._http_client_loop_id = id(asyncio.get_running_loop())
    try:
        enr_retry = await prov_volc.enroll_icl_2_0(
            fake_wav, speaker_id="S_retry3", poll_interval_seconds=0.01, timeout_seconds=30.0
        )
        assert retry_polls == 2
        assert enr_retry["status"] == 2
        assert enr_retry["version"] == "v3"
        # Verify explicit per-request timeouts on pre_resp (10s), up_resp (60s), st_resp (<=20s)
        pre_t = seen_timeouts[0][1]
        up_t = seen_timeouts[1][1]
        st_t = seen_timeouts[2][1]
        assert pre_t["read"] == 10.0
        assert up_t["read"] == 60.0
        assert 5.0 <= st_t["read"] <= 20.0
    finally:
        await prov_volc.aclose()

    # 4. R2-P1-1, R2-P1-3, R2-P2-1, R2-P2-4: Isolated failure cleanup, preflight creds, fallback age guard,
    # ready race recovery
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r2_prep.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)
    sample_wav = _make_sine_wav_bytes(4.0)

    monkeypatch.setattr(
        "app.services.voice_clone_prep.get_redis",
        lambda: (_ for _ in ()).throw(ConnectionError("redis offline")),
    )
    try:
        async with session_factory() as db:
            db.add(User(id="usr_r2", username="r2usr", nickname="R2", password_hash="x"))
            await db.commit()

            # R2-P1-3: Missing Volcengine training creds fails fast with ValueError BEFORE inserting DB/audit rows
            reg_no_train = ModelRegistry(Settings(volcengine_speech_api_key="sp-only"))
            with pytest.raises(ValueError, match="需要先在"):
                await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="usr_r2",
                    models=reg_no_train,
                    provider_name="volcengine",
                    target_model=SEED_ICL_2_0_MODEL_ID,
                    raw_audio_bytes=sample_wav,
                    speaker_id="S_no_creds",
                )
            await drain_pending_audit_tasks()
            rows_after_preflight = list((await db.scalars(select(UserVoiceClone))).all())
            audits_after_preflight = list((await db.scalars(select(UsageAuditLog))).all())
            assert rows_after_preflight == []
            assert audits_after_preflight == []

            # R2-P1-3: Existing cached row STILL hits cache even without training creds!
            _, _, wav_sha = prepare_voice_clone_sample_sync(
                imageio_ffmpeg.get_ffmpeg_exe(),
                tmp_path / "dummy.wav" if (tmp_path / "dummy.wav").write_bytes(sample_wav) else tmp_path / "dummy.wav",
                tmp_path / "prep_sha",
            )
            cached_row = UserVoiceClone(
                id="vcl_cached_no_train",
                user_id="usr_r2",
                provider="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                vendor_voice_id="S_cached_only",
                name="cached",
                source_audio_sha256=wav_sha,
                status="ready",
                train_count=1,
                meta={},
            )
            db.add(cached_row)
            await db.commit()
            hit_row, was_hit = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_r2",
                models=reg_no_train,
                provider_name="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                raw_audio_bytes=sample_wav,
                speaker_id="S_cached_only",
            )
            assert was_hit is True and hit_row.id == "vcl_cached_no_train"

            # R2-P2-4: When Redis is offline (not is_distributed), a fresh (1s-old) enrolling row is NOT reaped!
            reg_ok = ModelRegistry(
                Settings(
                    volcengine_speech_app_id="app1",
                    volcengine_speech_access_token="tok1",
                    volcengine_speech_api_key="sp1",
                )
            )
            fresh_enr = UserVoiceClone(
                id="vcl_fresh_enr",
                user_id="usr_r2",
                provider="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                vendor_voice_id="S_fresh_lock",
                name="fresh",
                source_audio_sha256=wav_sha,
                status="enrolling",
                train_count=1,
                meta={},
                updated_at=datetime.now(UTC),
            )
            db.add(fresh_enr)
            await db.commit()
            with pytest.raises(RuntimeError, match="正在复刻注册中"):
                await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="usr_r2",
                    models=reg_ok,
                    provider_name="volcengine",
                    target_model=SEED_ICL_2_0_MODEL_ID,
                    raw_audio_bytes=sample_wav,
                    speaker_id="S_fresh_lock",
                )
            fresh_check = await db.scalar(
                select(UserVoiceClone)
                .where(UserVoiceClone.id == "vcl_fresh_enr")
                .execution_options(populate_existing=True)
            )
            assert fresh_check is not None and fresh_check.status == "enrolling"

            # R2-P1-1: Failure cleanup uses isolated AsyncSession without touching caller `db`!
            async def _boom_enroll(self: VolcengineAudioProvider, *_a: Any, **_kw: Any) -> dict[str, Any]:
                raise RuntimeError("vendor boom")

            monkeypatch.setattr(VolcengineAudioProvider, "enroll_icl_2_0", _boom_enroll)
            with pytest.raises(RuntimeError, match="vendor boom"):
                await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="usr_r2",
                    models=reg_ok,
                    provider_name="volcengine",
                    target_model=SEED_ICL_2_0_MODEL_ID,
                    raw_audio_bytes=sample_wav,
                    speaker_id="S_fail_iso",
                )
            async with session_factory() as verify_db:
                failed_row = await verify_db.scalar(
                    select(UserVoiceClone).where(UserVoiceClone.vendor_voice_id == "S_fail_iso")
                )
                assert failed_row is not None
                assert failed_row.status == "failed"
                assert "vendor boom" in str((failed_row.meta or {}).get("error") or "")

            # R2-P2-4: Savepoint IntegrityError recovery when another worker already committed `ready`
            async def _race_ready_enroll(
                self: VolcengineAudioProvider, wav_bytes: bytes, speaker_id: str, **_kw: Any
            ) -> dict[str, Any]:
                # Simulate another worker reaping our enrolling row & committing a ready row while we were in vendor I/O
                async with session_factory() as other_db:
                    mine = await other_db.scalar(
                        select(UserVoiceClone).where(
                            UserVoiceClone.vendor_voice_id == speaker_id,
                            UserVoiceClone.status == "enrolling",
                        )
                    )
                    assert mine is not None
                    mine.status = "failed"
                    other_db.add(
                        UserVoiceClone(
                            id="vcl_winner_ready",
                            user_id="usr_r2",
                            provider="volcengine",
                            target_model=SEED_ICL_2_0_MODEL_ID,
                            vendor_voice_id=speaker_id,
                            name="winner",
                            source_audio_sha256=wav_sha,
                            status="ready",
                            train_count=1,
                            meta={},
                        )
                    )
                    await other_db.commit()
                return {"speaker_id": speaker_id, "status": 2, "request_id": "req_loser"}

            monkeypatch.setattr(VolcengineAudioProvider, "enroll_icl_2_0", _race_ready_enroll)
            recovered_row, recovered_hit = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id="usr_r2",
                models=reg_ok,
                provider_name="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                raw_audio_bytes=sample_wav,
                speaker_id="S_race_win",
            )
            assert recovered_hit is True
            assert recovered_row.id == "vcl_winner_ready"

        # 5. R2-P1-2: StorageObjectTooLargeError on internal storage URL -> HTTP 400 (not 500!)
        storage = LocalStorageProvider(
            Settings(
                storage_local_root=str(tmp_path / "r2_store"),
                storage_public_base_url="http://testserver/static/storage",
            )
        )

        async def _override_get_db():
            async with session_factory() as session:
                yield session

        async def _too_large_get_bytes(
            self: LocalStorageProvider, object_key: str, *, max_bytes: int | None = None
        ) -> bytes | None:
            raise StorageObjectTooLargeError("too large", actual_size=30 * 1024 * 1024)

        monkeypatch.setattr("app.api.v1.voice_clones.get_storage_provider", lambda: storage)
        monkeypatch.setattr(LocalStorageProvider, "get_bytes", _too_large_get_bytes)
        app.dependency_overrides[get_db] = _override_get_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                reg_resp = await client.post(
                    "/api/v1/auth/register",
                    json={"nickname": "r2api", "username": "r2api01", "password": "password123"},
                )
                assert reg_resp.status_code == 201
                uid_api = reg_resp.json()["user"]["id"]
                hdr = {"Authorization": f"Bearer {reg_resp.json()['access_token']}"}
                await client.put(
                    "/api/v1/settings/providers",
                    headers=hdr,
                    json={"dashscope_api_key": "sk-r2-ds"},
                )
                res_big = await client.post(
                    "/api/v1/voice-clones/enroll",
                    headers=hdr,
                    json={
                        "source_audio_url": f"http://testserver/static/storage/users/{uid_api}/huge.wav",
                        "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    },
                )
                assert res_big.status_code == 400
                assert "25MB" in res_big.json()["detail"]

                # R2-P1-3: RuntimeError containing "需要先在" maps to HTTP 400 (not 502)
                async def _rt_need_config(*_a: Any, **_kw: Any) -> Any:
                    raise RuntimeError("应用内训练火山 ICL 2.0 音色需要先在个人设置中填写 App ID")

                monkeypatch.setattr(
                    "app.api.v1.voice_clones.resolve_or_enroll_voice_clone",
                    _rt_need_config,
                )
                b64_wav = base64.b64encode(base_wav).decode("ascii")
                res_cfg = await client.post(
                    "/api/v1/voice-clones/enroll",
                    headers=hdr,
                    json={
                        "source_audio_url": f"data:audio/wav;base64,{b64_wav}",
                        "target_model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    },
                )
                assert res_cfg.status_code == 400
                assert "需要先在" in res_cfg.json()["detail"]
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_verbatim_tts_prompt_sanitizer_and_direct_runner_cosyvoice_flash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Exact 185-char admin director prompt with @音频1, manner cues, and 重音落在 meta-quotes
    admin_prompt = (
        "参考 @音频1 中宝宝原本的童声音色与奶萌稚嫩声线质感，去掉剧烈哭腔并保持吐字清楚，只借鉴音色不照搬原词；"
        "小宝宝双手叉腰鼓起脸颊，以奶凶又气鼓鼓的语气大声说：“可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？”"
        "句尾微微上扬，句间只留简短自然气口，重音落在“可恶”“取消”“谁反对”；全程只有干净清晰的人声干声，无配乐、不加背景音乐、无其他声音，情绪饱满鲜活又很自然。"
    )
    assert len(admin_prompt) == 185
    spoken_1, extracted_1 = extract_spoken_script_for_verbatim_tts(admin_prompt)
    assert extracted_1 is True
    assert spoken_1 == "可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？"
    assert sanitize_verbatim_tts_prompt(admin_prompt) == "可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？"

    # 2. Multi-clause director prompt with 2 speech quotes -> joins both dialogue quotes cleanly
    multi_clause_prompt = (
        "参考 @音频1 中小宝宝的音色，先委屈巴巴地小声说：“呜呜，周末怎么一眨眼就过完了？”"
        "停顿半秒后突然叉腰大声宣布：“我宣布明天全员放假，谁都不许去上班！”重音落在“全员放假”、“不许”；无配乐。"
    )
    spoken_2, extracted_2 = extract_spoken_script_for_verbatim_tts(multi_clause_prompt)
    assert extracted_2 is True
    assert spoken_2 == "呜呜，周末怎么一眨眼就过完了？我宣布明天全员放假，谁都不许去上班！"

    # Multi-clause without terminal punctuation on first quote inserts Chinese comma cleanly
    multi_no_punct = "音色严格参考原片录音，先轻声问：“你们听见了吗”接着大喊：“明天取消上班！”重音落在“取消”；无配乐。"
    spoken_2b, extracted_2b = extract_spoken_script_for_verbatim_tts(multi_no_punct)
    assert extracted_2b is True
    assert spoken_2b == "你们听见了吗，明天取消上班！"

    # 3. Normal plain spoken sentence containing emphasis quotes -> preserved 100% verbatim!
    plain_with_emphasis = "大家今天别再叫我“咕咕嘎嘎”了，明天宣布“取消上班”！"
    spoken_3, extracted_3 = extract_spoken_script_for_verbatim_tts(plain_with_emphasis)
    assert extracted_3 is False
    assert spoken_3 == plain_with_emphasis
    assert sanitize_verbatim_tts_prompt(plain_with_emphasis) == plain_with_emphasis

    # Seedance inline speech block & unquoted @音频1 fallback
    sd_spoken, sd_ext = extract_spoken_script_for_verbatim_tts("{中文+奶凶童声+小宝宝+{可恶，明天又要上班！}}")
    assert sd_ext is True and sd_spoken == "可恶，明天又要上班！"

    # 4. direct_runner integration: CosyVoice v3 Flash receives sanitized dialogue & stores clean transcript
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dr_sanitizer.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "san_store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", lambda *_a, **_kw: _async_val("tok"))
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", lambda *_a, **_kw: _async_val(True))
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", lambda *_a, **_kw: _async_val("1-0"))

    synth_wav = _make_sine_wav_bytes(1.5)
    captured_reqs: list[AudioGenerationRequest] = []

    async def _fake_ds_gen(
        self: DashScopeAudioProvider,
        req: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        captured_reqs.append(req)
        return MediaGenerationResult(
            provider="dashscope",
            model_id=req.model_id,
            media_bytes=synth_wav,
            mime_type="audio/wav",
            metadata={"duration": 1.5, "usage": {"characters": len(req.text)}},
        )

    monkeypatch.setattr(DashScopeAudioProvider, "generate_audio", _fake_ds_gen)

    try:
        async with session_factory() as db:
            db.add(User(id="usr_san", username="san01", nickname="San", password_hash="x"))
            await db.flush()
            db.add(
                Canvas(
                    id="cvs_san",
                    user_id="usr_san",
                    space_type="personal",
                    title="Sanitizer Canvas",
                    settings={},
                )
            )
            await db.flush()
            db.add(
                UserVoiceClone(
                    id="vcl_cv_flash_1",
                    user_id="usr_san",
                    provider="dashscope",
                    target_model=COSYVOICE_V3_FLASH_MODEL_ID,
                    vendor_voice_id="cosyvoice-v3-flash-baby-01",
                    name="宝宝童声",
                    source_audio_sha256="c" * 64,
                    status="ready",
                )
            )
            aud_node = CanvasNode(
                id="nod_cv_flash",
                canvas_id="cvs_san",
                node_type="audio",
                title="宝宝配音",
                status="idle",
                config={
                    "prompt": admin_prompt,
                    "model": f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}",
                    "params": {"voice_clone_id": "vcl_cv_flash_1"},
                },
                output={},
            )
            db.add(aud_node)
            await db.commit()

            reg = ModelRegistry(Settings(dashscope_api_key="sk-san-ds"))
            out = await execute_node_directly(
                db=db,
                node=aud_node,
                prompt=admin_prompt,
                models=reg,
                storage=storage,
                model_spec=f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}",
                params={"voice_clone_id": "vcl_cv_flash_1"},
                requester_user_id="usr_san",
            )
            assert len(captured_reqs) == 1
            assert captured_reqs[0].model_id == COSYVOICE_V3_FLASH_MODEL_ID
            assert captured_reqs[0].voice_id == "cosyvoice-v3-flash-baby-01"
            assert captured_reqs[0].text == "可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？"
            assert out["transcript"] == "可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？"
            assert out["versions"][-1]["transcript"] == "可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？"
            assert out["prompt"] == admin_prompt
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()


async def _async_val(val: Any) -> Any:
    return val


@pytest.mark.asyncio
async def test_group_a_review_fixes_ws_status_sanitizer_migration_and_video_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from app.api.v1.voice_clones import list_my_voice_clones
    from app.providers.deepseek.audio import DeepSeekAudioProvider
    from app.services.usage_audit import _split_model_spec

    # 1. Trailing slash on workspace ID + post-synthesis failure pricing + bare model audit mapping
    assert resolve_dashscope_audio_base_url("llm-ws123/") == "https://llm-ws123.cn-beijing.maas.aliyuncs.com"
    failed_vc_cost = calculate_actual_cost_cny(
        category="audio",
        provider="dashscope",
        model_id=QWEN_TTS_VC_MODEL_ID,
        usage={"characters": 1000},
        status="failed",
    )
    assert failed_vc_cost.cost_cny == pytest.approx(0.16)
    assert failed_vc_cost.cost_basis == "exact_usage"
    assert _split_model_spec(None, QWEN_TTS_VC_MODEL_ID) == ("dashscope", QWEN_TTS_VC_MODEL_ID)
    assert _split_model_spec(None, "cosyvoice-v3-flash") == ("dashscope", "cosyvoice-v3-flash")
    assert _split_model_spec(None, "qwen-voice-enrollment") == ("dashscope", "qwen-voice-enrollment")
    assert _split_model_spec(None, SEED_ICL_2_0_MODEL_ID) == ("volcengine", SEED_ICL_2_0_MODEL_ID)
    assert _split_model_spec(None, "icl-2.0") == ("volcengine", "icl-2.0")

    # 2. Adversarial extract_spoken_script_for_verbatim_tts cases
    tutorial_script = "大家好，今天参考视频里的步骤，点击右上角的“导出”按钮即可保存高清成片。"
    assert extract_spoken_script_for_verbatim_tts(tutorial_script) == (tutorial_script, False)

    audiobook_narration = "林晚恢复了原本的温暖音色，轻声对他说：“别怕，我在呢。”四周寂静得再无其他声音。"
    assert extract_spoken_script_for_verbatim_tts(audiobook_narration) == (
        audiobook_narration,
        False,
    )

    action_beats_prompt = (
        "参考 @音频1 的音色，他先冷笑道：“就凭你？”随即拍桌怒吼：“给我滚出去！”"
        "最后低语：“下不为例。”重音落在“滚出去”；无配乐。"
    )
    assert extract_spoken_script_for_verbatim_tts(action_beats_prompt) == (
        "就凭你？给我滚出去！下不为例。",
        True,
    )

    poem_prompt = (
        "参考 @音频1 的温暖男声音色，像“老朋友”一样娓娓道来地朗读：\n"
        "“床前明月光，\n疑是地上霜。\n举头望明月，\n低头思故乡。”\n"
        "全程纯人声干声，无配乐。"
    )
    assert extract_spoken_script_for_verbatim_tts(poem_prompt) == (
        "床前明月光，\n疑是地上霜。\n举头望明月，\n低头思故乡。",
        True,
    )

    char_dir_quoted = "参考 @小咕咕 的童声音色，叉腰气鼓鼓地喊道：“今天不许加班！”重音落在“不许”；无BGM。"
    assert extract_spoken_script_for_verbatim_tts(char_dir_quoted) == ("今天不许加班！", True)

    char_dir_unquoted = "参考 @小咕咕 的音色奶凶地说：今天全员提前下班；无配乐，无其他声音。"
    assert extract_spoken_script_for_verbatim_tts(char_dir_unquoted) == (
        "今天全员提前下班",
        True,
    )

    # 3. Qwen3-TTS-VC & CosyVoice: punctuation-only guard, response.done failed status after partial audio,
    #    timeout request_id attachment, and characters=0 / >5000-char CJK billing accuracy
    prov_ds = DashScopeAudioProvider(Settings(dashscope_api_key="sk-ga-test", dashscope_base_url=""))
    for bad_punct in ("？！……", "   ---   ", "【】"):
        with pytest.raises(ValueError, match="可发音文字"):
            await prov_ds.synthesize_qwen_tts_vc(bad_punct, "qwen-vc-1")
        with pytest.raises(ValueError, match="可发音文字"):
            await prov_ds.synthesize_cosyvoice_ws(bad_punct, "cv-1")

    fake_wav = _make_sine_wav_bytes(0.5)
    b64_partial = base64.b64encode(fake_wav[44:644]).decode("ascii")

    class _FakeRTWS:
        def __init__(self, frames: list[Any]) -> None:
            self._q = list(frames)

        async def __aenter__(self) -> _FakeRTWS:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send(self, msg: str) -> None:
            return None

        async def recv(self) -> Any:
            item = self._q.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

    # Partial audio delta followed by response.done status="failed" MUST raise, never succeed!
    monkeypatch.setattr(
        "app.providers.dashscope.audio.websockets.connect",
        lambda *a, **kw: _FakeRTWS(
            [
                json.dumps({"type": "session.created", "session": {"id": "sess_fail_after_delta"}}),
                json.dumps({"type": "session.updated", "session": {"id": "sess_fail_after_delta"}}),
                json.dumps({"type": "response.audio.delta", "delta": b64_partial}),
                json.dumps(
                    {
                        "event_id": "evt_done_fail",
                        "type": "response.done",
                        "response": {
                            "status": "failed",
                            "status_details": {
                                "error": {
                                    "code": "DataInspectionFailed",
                                    "message": "inappropriate content detected",
                                }
                            },
                        },
                    }
                ),
            ]
        ),
    )
    with pytest.raises(RuntimeError, match="安全审核") as done_fail_exc:
        await prov_ds.synthesize_qwen_tts_vc("测试中途审核拦截", "qwen-vc-1")
    assert getattr(done_fail_exc.value, "vendor_request_id", None) == "sess_fail_after_delta"
    assert getattr(done_fail_exc.value, "code", None) == "DataInspectionFailed"

    # Timeout attaches vendor_request_id = session_id
    monkeypatch.setattr(
        "app.providers.dashscope.audio.websockets.connect",
        lambda *a, **kw: _FakeRTWS(
            [
                json.dumps({"type": "session.created", "session": {"id": "sess_timeout_77"}}),
                TimeoutError("recv timed out"),
            ]
        ),
    )
    with pytest.raises(RuntimeError, match="超时") as to_exc:
        await prov_ds.synthesize_qwen_tts_vc("测试超时携带会话ID", "qwen-vc-1")
    assert getattr(to_exc.value, "vendor_request_id", None) == "sess_timeout_77"

    # usage={"characters": 0} + 5000 chars bills CJK=2, ASCII=1
    b64_full = base64.b64encode(fake_wav[44:]).decode("ascii")
    monkeypatch.setattr(
        "app.providers.dashscope.audio.websockets.connect",
        lambda *a, **kw: _FakeRTWS(
            [
                json.dumps({"type": "session.created", "session": {"id": "sess_zero_chars"}}),
                json.dumps({"type": "session.updated", "session": {"id": "sess_zero_chars"}}),
                json.dumps({"type": "response.audio.delta", "delta": b64_full}),
                json.dumps({"type": "response.done", "response": {"usage": {"characters": 0}}}),
                json.dumps({"type": "session.finished"}),
            ]
        ),
    )
    boundary = ("中" * 4999) + "A"
    with pytest.raises(ValueError, match="5000"):
        await prov_ds.synthesize_qwen_tts_vc(boundary + "尾", "qwen-vc-1")
    res_capped = await prov_ds.synthesize_qwen_tts_vc(boundary, "qwen-vc-1")
    assert res_capped.metadata["usage"]["characters"] == 9999

    # 4. DB + direct_runner integration: legacy list filter, cross-SHA Volcengine stale reap,
    #    migrated voice_clone_id persistence, @角色名 stripping, DeepSeek TTS sanitization,
    #    atomic character card VC binding, explicit ref override, and connected VIDEO node fallback
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ga_dr.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(session_factory)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "ga_store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", lambda *_a, **_kw: _async_val("tok"))
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", lambda *_a, **_kw: _async_val(True))
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", lambda *_a, **_kw: _async_val("1-0"))

    enroll_history: list[tuple[str, str]] = []
    ds_gen_reqs: list[AudioGenerationRequest] = []
    deepseek_gen_reqs: list[AudioGenerationRequest] = []

    async def _fake_enroll_qwen(
        self: DashScopeAudioProvider,
        wav_bytes: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        vid = f"qwen_rt_v_{len(enroll_history) + 1}"
        enroll_history.append((vid, target_model))
        return {"voice_id": vid, "request_id": f"req_{len(enroll_history)}", "target_model": target_model}

    async def _fake_ds_gen(
        self: DashScopeAudioProvider,
        req: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        ds_gen_reqs.append(req)
        return MediaGenerationResult(
            provider="dashscope",
            model_id=req.model_id,
            media_bytes=fake_wav,
            mime_type="audio/wav",
            metadata={"duration": 0.5, "usage": {"characters": len(req.text)}},
        )

    async def _fake_deepseek_gen(
        self: DeepSeekAudioProvider,
        req: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        deepseek_gen_reqs.append(req)
        return MediaGenerationResult(
            provider="deepseek",
            model_id="deepseek-tts",
            media_bytes=fake_wav,
            mime_type="audio/wav",
            metadata={"duration": 0.5},
        )

    async def _fake_volc_enroll(
        self: VolcengineAudioProvider, wav_bytes: bytes, speaker_id: str, **_kw: Any
    ) -> dict[str, Any]:
        return {"speaker_id": speaker_id, "status": 2, "request_id": "req_volc_reap"}

    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", _fake_enroll_qwen)
    monkeypatch.setattr(DashScopeAudioProvider, "generate_audio", _fake_ds_gen)
    monkeypatch.setattr(DeepSeekAudioProvider, "generate_audio", _fake_deepseek_gen)
    monkeypatch.setattr(VolcengineAudioProvider, "enroll_icl_2_0", _fake_volc_enroll)

    sample_wav_a = _make_sine_wav_bytes(4.0, freq_hz=440.0)
    sample_wav_b = _make_sine_wav_bytes(4.0, freq_hz=660.0)

    # Build a small real MP4 container with 4s audio track via ffmpeg for video-node fallback test
    mp4_path = tmp_path / "ref_vid.mp4"
    wav_for_mp4 = tmp_path / "ref_vid_aud.wav"
    wav_for_mp4.write_bytes(_make_sine_wav_bytes(4.0, freq_hz=523.25))
    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=4",
            "-i",
            str(wav_for_mp4),
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(mp4_path),
        ],
        check=True,
        timeout=30,
    )
    mp4_bytes = mp4_path.read_bytes()

    try:
        async with session_factory() as db:
            user = User(id="usr_ga", username="gausr", nickname="GA", password_hash="x")
            db.add(user)
            await db.flush()

            ref_key_a = storage.build_object_key(
                category="canvas/cvs_ga", filename="legacy_src.wav", content_type="audio/wav"
            )
            stored_a = await storage.put_bytes(sample_wav_a, object_key=ref_key_a, content_type="audio/wav")
            ref_key_b = storage.build_object_key(
                category="canvas/cvs_ga", filename="override_src.wav", content_type="audio/wav"
            )
            stored_b = await storage.put_bytes(sample_wav_b, object_key=ref_key_b, content_type="audio/wav")
            vid_key = storage.build_object_key(
                category=f"users/{user.id}/uploads",
                filename="talk_clip.mp4",
                content_type="video/mp4",
            )
            stored_vid = await storage.put_bytes(mp4_bytes, object_key=vid_key, content_type="video/mp4")

            # (a) Legacy Qwen rows: without source_audio_url is filtered out; WITH source_audio_url stays listed
            db.add_all(
                [
                    UserVoiceClone(
                        id="vcl_legacy_no_url",
                        user_id=user.id,
                        provider="dashscope",
                        target_model=LEGACY_QWEN_TTS_VC_MODEL_ID,
                        vendor_voice_id="qwen_old_dead",
                        name="旧无源音色",
                        source_audio_sha256="1" * 64,
                        source_audio_url=None,
                        status="ready",
                    ),
                    UserVoiceClone(
                        id="vcl_legacy_with_url",
                        user_id=user.id,
                        provider="dashscope",
                        target_model=LEGACY_QWEN_TTS_VC_MODEL_ID,
                        vendor_voice_id="qwen_old_migratable",
                        name="旧可迁移音色",
                        source_audio_sha256="2" * 64,
                        source_audio_url=stored_a.public_url,
                        status="ready",
                    ),
                    UserVoiceClone(
                        id="vcl_stale_diff_sha",
                        user_id=user.id,
                        provider="volcengine",
                        target_model=SEED_ICL_2_0_MODEL_ID,
                        vendor_voice_id="S_reap_diff",
                        name="stale_old_sha",
                        source_audio_sha256="9" * 64,
                        status="enrolling",
                        updated_at=datetime.now(UTC) - timedelta(seconds=500),
                    ),
                ]
            )
            await db.commit()

            listed = await list_my_voice_clones(
                provider="dashscope",
                target_model=QWEN_TTS_VC_MODEL_ID,
                include_enrolling=True,
                current_user=user,
                db=db,
            )
            listed_ids = [it["id"] for it in listed["items"]]
            assert "vcl_legacy_with_url" in listed_ids
            assert "vcl_legacy_no_url" not in listed_ids

            # (b) Volcengine stale enrolling row on S_reap_diff is reaped even with a DIFFERENT sha256!
            reg_volc = ModelRegistry(
                Settings(
                    volcengine_speech_api_key="sp1",
                    volcengine_speech_app_id="app1",
                    volcengine_speech_access_token="tok1",
                )
            )
            _, hit_reap = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id=user.id,
                models=reg_volc,
                provider_name="volcengine",
                target_model=SEED_ICL_2_0_MODEL_ID,
                raw_audio_bytes=sample_wav_b,
                speaker_id="S_reap_diff",
            )
            assert hit_reap is False
            reaped_row = await db.get(UserVoiceClone, "vcl_stale_diff_sha")
            assert reaped_row is not None and reaped_row.status == "failed"

            # (c) Setup canvas with two character cards (@旁白 has own ready clone ONLY; @小咕咕 has ref_b)
            db.add(
                UserVoiceClone(
                    id="vcl_narrator_rt",
                    user_id=user.id,
                    provider="dashscope",
                    target_model=QWEN_TTS_VC_MODEL_ID,
                    vendor_voice_id="qwen_rt_narrator_fixed",
                    name="旁白音色",
                    source_audio_sha256="3" * 64,
                    status="ready",
                )
            )
            cvs = Canvas(
                id="cvs_ga",
                user_id=user.id,
                space_type="personal",
                title="GA Canvas",
                settings={
                    "character_cards": sanitize_character_cards(
                        [
                            {
                                "id": "chr_nar",
                                "name": "旁白",
                                "aliases": ["Narrator"],
                                "voice_clone_id": "vcl_narrator_rt",
                                "voice_model_spec": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                            },
                            {
                                "id": "chr_gg",
                                "name": "小咕咕",
                                "aliases": ["咕咕仔"],
                                "voice_reference_audio_url": stored_b.public_url,
                            },
                        ]
                    )
                },
            )
            mig_node = CanvasNode(
                id="nod_ga_mig",
                canvas_id="cvs_ga",
                node_type="audio",
                title="迁移节点",
                status="idle",
                config={
                    "model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    "params": {
                        "voice_clone_id": "vcl_legacy_with_url",
                        "voice_id": "qwen_old_migratable",
                    },
                },
                output={},
            )
            src_node_a = CanvasNode(
                id="nod_ga_src_a",
                canvas_id="cvs_ga",
                node_type="audio",
                title="旧源音频",
                status="done",
                config={},
                output={"url": stored_a.public_url, "object_key": stored_a.object_key},
            )
            atomic_node = CanvasNode(
                id="nod_ga_atomic",
                canvas_id="cvs_ga",
                node_type="audio",
                title="双角色原子绑定",
                status="idle",
                config={"model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}", "params": {}},
                output={},
            )
            ref_override_aud = CanvasNode(
                id="nod_ga_ref_b",
                canvas_id="cvs_ga",
                node_type="audio",
                title="覆盖参考音频",
                status="done",
                config={},
                output={"url": stored_b.public_url, "object_key": stored_b.object_key},
            )
            vid_src_node = CanvasNode(
                id="nod_ga_vid_src",
                canvas_id="cvs_ga",
                node_type="video",
                title="人物实拍视频",
                status="done",
                config={},
                output={"url": stored_vid.public_url, "object_key": stored_vid.object_key},
            )
            vid_vc_node = CanvasNode(
                id="nod_ga_vid_vc",
                canvas_id="cvs_ga",
                node_type="audio",
                title="视频提声复刻",
                status="idle",
                config={"model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}", "params": {}},
                output={},
            )
            deepseek_node = CanvasNode(
                id="nod_ga_deepseek",
                canvas_id="cvs_ga",
                node_type="audio",
                title="DeepSeek配音",
                status="idle",
                config={"model": "deepseek:deepseek-tts", "params": {}},
                output={},
            )
            bgm_reject_node = CanvasNode(
                id="nod_ga_bgm_err",
                canvas_id="cvs_ga",
                node_type="audio",
                title="纯配乐拦截测试",
                status="idle",
                config={"model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}", "params": {}},
                output={},
            )
            db.add_all(
                [
                    cvs,
                    mig_node,
                    src_node_a,
                    atomic_node,
                    ref_override_aud,
                    vid_src_node,
                    vid_vc_node,
                    deepseek_node,
                    bgm_reject_node,
                ]
            )
            db.add(
                CanvasEdge(
                    id="edg_vid_to_vc",
                    canvas_id="cvs_ga",
                    source_node_id="nod_ga_vid_src",
                    target_node_id="nod_ga_vid_vc",
                )
            )
            await db.commit()

            reg_all = ModelRegistry(Settings(dashscope_api_key="sk-ga-ds", deepseek_api_key="sk-ga-dp"))

            # Pure BGM/SFX guard on is_vc_model
            with pytest.raises(ValueError, match="仅支持人声配音"):
                await execute_node_directly(
                    db=db,
                    node=bgm_reject_node,
                    prompt="轻柔钢琴伴奏旋律",
                    models=reg_all,
                    storage=storage,
                    model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                    params={"purpose": "music", "voice_clone_id": "vcl_narrator_rt"},
                    requester_user_id=user.id,
                )

            # Migration run 1: re-enrolls legacy clone onto QWEN_TTS_VC_MODEL_ID & persists new voice_clone_id!
            out_mig1 = await execute_node_directly(
                db=db,
                node=mig_node,
                prompt="@咕咕仔：明天放假一天！",
                models=reg_all,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params=dict(mig_node.config["params"]),
                requester_user_id=user.id,
            )
            assert len(enroll_history) == 1
            new_vcl_id = out_mig1["voice_clone_id"]
            assert new_vcl_id and new_vcl_id != "vcl_legacy_with_url"
            assert ds_gen_reqs[-1].text == "明天放假一天！"

            mig_fresh = await db.get(CanvasNode, "nod_ga_mig")
            assert mig_fresh is not None
            assert mig_fresh.config["params"]["voice_clone_id"] == new_vcl_id
            assert "voice_id" not in mig_fresh.config["params"]

            # Migration run 2 with persisted params: hits owned_clone directly (0 extra enrollments!)
            out_mig2 = await execute_node_directly(
                db=db,
                node=mig_fresh,
                prompt="第二次直接命中新音色",
                models=reg_all,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params=dict(mig_fresh.config["params"]),
                requester_user_id=user.id,
            )
            assert len(enroll_history) == 1
            assert out_mig2["voice_clone_cache_hit"] is True

            # Atomic character card binding: @旁白 appears first -> uses vcl_narrator_rt, does NOT mix @小咕咕's ref_b
            await execute_node_directly(
                db=db,
                node=atomic_node,
                prompt="@旁白：故事开始了，@小咕咕 跑了进来。",
                models=reg_all,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params={},
                requester_user_id=user.id,
            )
            assert ds_gen_reqs[-1].voice_id == "qwen_rt_narrator_fixed"
            assert ds_gen_reqs[-1].text == "故事开始了，@小咕咕 跑了进来。"
            assert len(enroll_history) == 1

            # Explicit connected ref audio overrides implicit @旁白 card clone on DashScope!
            db.add(
                CanvasEdge(
                    id="edg_override_to_atomic",
                    canvas_id="cvs_ga",
                    source_node_id="nod_ga_ref_b",
                    target_node_id="nod_ga_atomic",
                )
            )
            await db.commit()
            atomic_fresh = await db.get(CanvasNode, "nod_ga_atomic")
            assert atomic_fresh is not None
            await execute_node_directly(
                db=db,
                node=atomic_fresh,
                prompt="@旁白 这次用连线参考音频说话！",
                models=reg_all,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params={},
                requester_user_id=user.id,
            )
            assert len(enroll_history) == 2
            assert ds_gen_reqs[-1].voice_id == "qwen_rt_v_2"
            assert ds_gen_reqs[-1].text == "这次用连线参考音频说话！"

            # Connected VIDEO node fallback extracts clean WAV and stores .wav in UserVoiceClone.source_audio_url!
            out_vid_vc = await execute_node_directly(
                db=db,
                node=vid_vc_node,
                prompt="从上游视频节点提取人声复刻",
                models=reg_all,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params={},
                requester_user_id=user.id,
            )
            assert len(enroll_history) == 3
            vid_clone_row = await db.get(UserVoiceClone, out_vid_vc["voice_clone_id"])
            assert vid_clone_row is not None
            assert vid_clone_row.source_audio_url is not None
            assert vid_clone_row.source_audio_url.endswith(".wav")
            assert "canvas/cvs_ga/voice_clones/" in vid_clone_row.source_audio_url

            # DeepSeek TTS sanitizes director prompt cleanly
            await execute_node_directly(
                db=db,
                node=deepseek_node,
                prompt=char_dir_quoted,
                models=reg_all,
                storage=storage,
                model_spec="deepseek:deepseek-tts",
                params={},
                requester_user_id=user.id,
            )
            assert len(deepseek_gen_reqs) == 1
            assert deepseek_gen_reqs[0].text == "今天不许加班！"
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_voice_enrollment_rechecks_after_prep_without_billing_cancelled_requests(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from app.services import voice_clone_prep

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vc_cancel.db'}")
    vendor = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", vendor)
    monkeypatch.setattr(voice_clone_prep, "record_completed_audit", audit)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            db.add(User(id="author", username="author", nickname="Author", password_hash="x"))
            await db.commit()
            check = AsyncMock(side_effect=ValueError("generation cancelled"))
            with pytest.raises(ValueError, match="generation cancelled"):
                await resolve_or_enroll_voice_clone(
                    db=db,
                    requester_user_id="author",
                    models=ModelRegistry(Settings(dashscope_api_key="key")),
                    provider_name="dashscope",
                    target_model=QWEN_TTS_VC_MODEL_ID,
                    raw_audio_bytes=_make_sine_wav_bytes(4.0),
                    before_enroll=check,
                )
            check.assert_awaited_once()
            vendor.assert_not_called()
            audit.assert_not_called()
            assert await db.scalar(select(UserVoiceClone.status)) == "failed"
    finally:
        await engine.dispose()
