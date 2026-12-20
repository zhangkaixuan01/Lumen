"""Comprehensive contract & wire-level regression tests for the 4-vendor 18-spec domestic models expansion.

Covers:
1. All 18 new canonical `<provider>:<model_id>` specs in `NODE_MODEL_CATALOG`, `ModelRegistry`,
   case-insensitive alias normalization, and Frontend (`frontend/src/config/models.ts`) <-> Backend
   (`serializers.py` / `connection_validator.py`) capability table parity.
2. CNY pricing estimation (`estimate_generation_cost_cny`) & exact post-completion billing
   (`calculate_actual_cost_cny`), including `doubao-seed-evolving` audio/cache token tariffs,
   `wan3.0-video-prime` `served_model` downgrade billing, and `HIGH_COST_APPROVAL_THRESHOLD_CNY` (>¥10) guard.
3. Zero-cost read-only connectivity probes & `/api/v1/settings/providers` dual-auth / dual-tier Bailian status:
   - MiniMax `POST /v1/get_voice` (`0` available, `1008` quota_error, `1004` auth_error)
   - Kling `GET /v1/videos/text2video?pageNum=1&pageSize=1` (`0` available, `1100` quota_error, `1002` auth_error)
   - Kling single `API Key` vs `HS256` `AccessKey + SecretKey` JWT auth & raw base64 stripping
4. Wire-level HTTP mocked adapter execution across all 4 vendors:
   - Bailian `DashScopeImageProvider` (`qwen-image-3.0-pro` `"W*H"` asterisk size, `wan2.7-image-pro` group URLs)
   - Bailian `DashScopeVideoProvider` (`wan3.0-video-prime` `served_model`, `wan2.2-s2v` pure `{image_url, audio_url}`)
   - Bailian `DashScopeLLMProvider` (`qwen3.8-omni-flash` `stream=True` chunk aggregation)
   - MiniMax `MiniMaxAudioProvider` (`speech-2.8-hd` hex TTS, `music-3.0` lyrics split + `is_instrumental`)
   - MiniMax `MiniMaxVideoProvider` (V2 `MiniMax-H3` `v2:{id}` vs V1 `MiniMax-Hailuo-2.3` `v1:{id}` + `file_id`)
   - MiniMax `MiniMaxLLMProvider` (`MiniMax-M4` `<think>` stripping & `reasoning_split` 400 fallback)
   - Kling `KlingVideoProvider` (`kling-v3`, `kling-v3-omni`, `kling-4.5-preview` V2->V1 404 fallback & `1302` retry)
   - Volcengine `Seedance 2.6` (`480p -> 720p` clamp, `draft` disabled) & `Doubao Seed Evolving` multi-brain Agent
5. Cross-vendor prompt dialect translation (`direct_runner.py`), TTS paralinguistic tag isolation,
   Kling user concurrency cap (`2`), and public share / cross-user clone private asset scrubbing.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.canvas_agent import build_unified_canvas_agent
from app.agents.context import resolve_compact_spec
from app.agents.ops.connection_validator import (
    _classify_image_model_limits,
    _classify_video_model_limits,
    validate_agent_connection,
)
from app.agents.ops.serializers import (
    NODE_MODEL_CATALOG,
    clamp_video_params_for_model,
    enforce_economy_tier_model_guard,
    normalize_node_model_spec,
    resolve_smart_default_node_model,
)
from app.agents.perception import is_vision_capable_agent_model
from app.agents.turn_intent import downgrade_agent_model_for_chitchat
from app.core.config import Settings
from app.core.database import get_db
from app.core.pricing import (
    HIGH_COST_APPROVAL_THRESHOLD_CNY,
    calculate_actual_cost_cny,
    estimate_generation_cost_cny,
)
from app.core.user_credentials import assert_registry_can_generate
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasNode
from app.orchestration.approvals import requires_high_cost_approval
from app.orchestration.direct_runner import execute_node_directly
from app.orchestration.lease import resolve_user_concurrency_limit
from app.providers.base import (
    AudioGenerationRequest,
    ImageGenerationRequest,
    MediaGenerationResult,
    VideoGenerationRequest,
    VideoGenProvider,
)
from app.providers.dashscope.image import DashScopeImageProvider
from app.providers.dashscope.video import DashScopeVideoProvider
from app.providers.kling import (
    KlingVideoProvider,
    _build_kling_bearer_token,
    _normalize_kling_image_input,
    clamp_kling_aspect_ratio,
    probe_kling_connection,
)
from app.providers.minimax import (
    MiniMaxAudioProvider,
    MiniMaxVideoProvider,
    probe_minimax_connection,
    strip_leading_think_blocks,
)
from app.providers.registry import ALLOWED_AGENT_SPECS, ModelRegistry
from app.services.tts_prompt_sanitizer import sanitize_verbatim_tts_prompt
from app.storage.local import LocalStorageProvider

NEW_18_CANONICAL_SPECS: tuple[tuple[str, str], ...] = (
    # Image (+2)
    ("image", "dashscope:qwen-image-3.0-pro"),
    ("image", "dashscope:wan2.7-image-pro"),
    # Video (+10)
    ("video", "volcengine:doubao-seedance-2-6-261215"),
    ("video", "dashscope:wan3.0-video"),
    ("video", "dashscope:wan3.0-video-prime"),
    ("video", "dashscope:wan2.2-s2v"),
    ("video", "minimax:MiniMax-H3"),
    ("video", "minimax:MiniMax-Hailuo-2.3"),
    ("video", "minimax:MiniMax-Hailuo-2.3-Fast"),
    ("video", "kling:kling-v3"),
    ("video", "kling:kling-v3-omni"),
    ("video", "kling:kling-4.5-preview"),
    # Audio (+3)
    ("audio", "minimax:speech-2.8-hd"),
    ("audio", "minimax:speech-2.8-turbo"),
    ("audio", "minimax:music-3.0"),
    # Text / VLM / Agent Brain (+3)
    ("text", "volcengine:doubao-seed-evolving"),
    ("text", "dashscope:qwen3.8-omni-flash"),
    ("text", "minimax:MiniMax-M4"),
)


def _tiny_png_bytes() -> bytes:
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    )


def test_18_specs_catalog_frontend_backend_parity_and_multibrain_contracts() -> None:
    """Verify all 18 specs exist in both Backend `NODE_MODEL_CATALOG` and Frontend `models.ts` with matching caps."""
    frontend_models_ts = (
        Path(__file__).resolve().parents[2] / "frontend" / "src" / "config" / "models.ts"
    ).read_text(encoding="utf-8")
    frontend_agent_prefs_ts = (
        Path(__file__).resolve().parents[2] / "frontend" / "src" / "config" / "agentPreferences.ts"
    ).read_text(encoding="utf-8")

    full_reg = ModelRegistry(
        Settings(
            deepseek_api_key="sk-ds",
            volcengine_ark_api_key="ark-k",
            volcengine_speech_api_key="sp-k",
            dashscope_api_key="ds-k",
            dashscope_base_url="https://ws-1.cn-beijing.maas.aliyuncs.com",
            minimax_api_key="mm-k",
            kling_api_key="kl-k",
        )
    )

    for modality, spec in NEW_18_CANONICAL_SPECS:
        catalog_ids = [item[0] for item in NODE_MODEL_CATALOG[modality]]
        assert spec in catalog_ids, f"Missing {spec} in backend NODE_MODEL_CATALOG[{modality!r}]"
        assert f"'{spec}'" in frontend_models_ts, f"Missing {spec} in frontend/src/config/models.ts"
        # Case-insensitive normalization restores exact canonical casing (critical for `MiniMax-*`)
        norm_low, err_low = normalize_node_model_spec(modality, spec.lower())
        assert err_low is None
        assert norm_low == spec
        if modality == "image":
            prov, _ = full_reg.resolve_image(spec)
            assert prov is not None
        elif modality == "video":
            prov, _ = full_reg.resolve_video(spec)
            assert prov is not None
        elif modality == "audio":
            prov, _ = full_reg.resolve_audio(spec)
            assert prov is not None
        else:
            prov, _ = full_reg.resolve_llm(spec)
            assert prov is not None

    # Capability parity checklist across Frontend `models.ts` & Backend `connection_validator.py`
    assert _classify_image_model_limits("dashscope:qwen-image-3.0-pro")[1] == 3
    assert _classify_image_model_limits("dashscope:wan2.7-image-pro")[1] == 4
    assert "maxImages: 3" in frontend_models_ts
    assert "maxImages: 4" in frontend_models_ts

    expected_video_caps = {
        "dashscope:wan2.2-s2v": (1, 0, 1, 2),
        "dashscope:wan3.0-video": (10, 5, 5, 20),
        "dashscope:wan3.0-video-prime": (10, 5, 5, 20),
        "minimax:MiniMax-H3": (4, 1, 1, 6),
        "minimax:MiniMax-Hailuo-2.3": (1, 0, 0, 1),
        "minimax:MiniMax-Hailuo-2.3-Fast": (1, 0, 0, 1),
        "kling:kling-v3": (2, 0, 0, 2),
        "kling:kling-v3-omni": (7, 1, 0, 8),
        "kling:kling-4.5-preview": (2, 0, 0, 2),
        "volcengine:doubao-seedance-2-6-261215": (30, 10, 10, 50),
    }
    for v_spec, expected_tuple in expected_video_caps.items():
        _, _, m_img, m_vid, m_aud, m_tot = _classify_video_model_limits(v_spec)
        assert (m_img, m_vid, m_aud, m_tot) == expected_tuple, f"Mismatch for {v_spec}"

    # Multi-brain `volcengine:doubao-seed-evolving` contracts
    assert "volcengine:doubao-seed-evolving" in ALLOWED_AGENT_SPECS
    assert "'volcengine:doubao-seed-evolving'" in frontend_agent_prefs_ts
    assert is_vision_capable_agent_model("volcengine", "doubao-seed-evolving") is True
    assert resolve_compact_spec("volcengine:doubao-seed-evolving")["context_window"] == 1_048_576
    assert resolve_compact_spec("minimax:MiniMax-M4")["context_window"] == 1_048_576
    # Chitchat downgrade must NEVER hijack Volcengine Seed Evolving to DeepSeek Flash!
    assert (
        downgrade_agent_model_for_chitchat("volcengine:doubao-seed-evolving")
        == "volcengine:doubao-seed-evolving"
    )
    assert downgrade_agent_model_for_chitchat("deepseek:deepseek-v4-pro") in (
        "deepseek-flash",
        "deepseek:deepseek-flash",
    )

    # `build_unified_canvas_agent` builds `volcengine:doubao-seed-evolving` with Ark-safe profile & effort
    ag_off = build_unified_canvas_agent(
        full_reg,
        model_spec="volcengine:doubao-seed-evolving",
        thinking_effort="none",
    )
    assert ag_off.model_settings is not None
    assert ag_off.model_settings["extra_body"]["thinking"]["type"] == "disabled"  # type: ignore[index]
    ag_max = build_unified_canvas_agent(
        full_reg,
        model_spec="volcengine:doubao-seed-evolving",
        thinking_effort="max",
    )
    assert ag_max.model_settings is not None
    assert ag_max.model_settings["extra_body"]["reasoning_effort"] == "max"  # type: ignore[index]

    # Kling concurrency limit = 2; same-vendor economy guard never cross-hijacks vendors
    assert resolve_user_concurrency_limit("video", "kling") == 2
    assert enforce_economy_tier_model_guard(
        "video",
        "minimax:MiniMax-Hailuo-2.3",
        media_tier="economy",
        user_text="生成一段微表情视频",
    ) == ("minimax:MiniMax-Hailuo-2.3-Fast", True)
    assert enforce_economy_tier_model_guard(
        "image",
        "dashscope:qwen-image-3.0-pro",
        media_tier="economy",
        user_text="生成一张海报",
    ) == ("dashscope:qwen-image-3.0-pro", False)

    # Parameter clamping in `clamp_video_params_for_model`
    hl_params = clamp_video_params_for_model(
        "minimax:MiniMax-Hailuo-2.3",
        {"resolution": "1080p", "duration": 10},
    )
    assert hl_params["duration"] == 6
    sd26_params = clamp_video_params_for_model(
        "volcengine:doubao-seedance-2-6-261215",
        {"resolution": "480p", "duration": 5},
    )
    assert sd26_params["resolution"] == "720p"
    kl_params = clamp_video_params_for_model(
        "kling:kling-v3",
        {"ratio": "21:9", "mode": "pro", "duration": 5},
    )
    assert kl_params["ratio"] == "16:9"
    assert kl_params["kling_mode"] == "pro"


def test_pricing_tariffs_downgrade_billing_and_high_cost_guard() -> None:
    """Verify estimation, actual usage billing (`doubao-seed-evolving` audio/cache, `served_model`), and >¥10 guard."""
    assert HIGH_COST_APPROVAL_THRESHOLD_CNY == 10.0

    # Kling 4.5 45s 1080p = 45 * 0.57 = ¥25.65 (> ¥10 -> triggers high-cost approval!)
    kling_45_cost, _ = estimate_generation_cost_cny(
        "video",
        "kling:kling-4.5-preview",
        {"duration": 45, "resolution": "1080p"},
    )
    assert kling_45_cost == pytest.approx(25.65, rel=1e-3)
    assert requires_high_cost_approval(kling_45_cost) is True

    # Kling 4.5 5s 480p draft = 5 * 0.11 = ¥0.55 (< ¥10)
    kling_45_draft, _ = estimate_generation_cost_cny(
        "video",
        "kling:kling-4.5-preview",
        {"duration": 5, "resolution": "480p"},
    )
    assert kling_45_draft == pytest.approx(0.55, rel=1e-3)
    assert requires_high_cost_approval(kling_45_draft) is False

    # Hailuo 2.3 Fast 6s 768p = ¥1.40; 1080p clamps to 6s = ¥2.40
    assert estimate_generation_cost_cny(
        "video",
        "minimax:MiniMax-Hailuo-2.3-Fast",
        {"duration": 6, "resolution": "768p"},
    )[0] == pytest.approx(1.4, rel=1e-3)
    assert estimate_generation_cost_cny(
        "video",
        "minimax:MiniMax-Hailuo-2.3-Fast",
        {"duration": 10, "resolution": "1080p"},
    )[0] == pytest.approx(2.4, rel=1e-3)

    # MiniMax Speech 2.8 HD (¥0.70 / 1k chars) & Music 3.0 (¥0.80 / song) & Bailian Image (¥0.50 / img)
    assert estimate_generation_cost_cny("audio", "minimax:music-3.0", {})[0] == pytest.approx(
        0.8, rel=1e-3
    )
    assert estimate_generation_cost_cny(
        "audio",
        "minimax:speech-2.8-hd",
        {"prompt": "你好" * 500},  # 1000 chars -> ¥0.70
    )[0] == pytest.approx(0.7, rel=1e-3)
    assert estimate_generation_cost_cny("image", "dashscope:qwen-image-3.0-pro", {})[
        0
    ] == pytest.approx(0.5, rel=1e-3)

    # `doubao-seed-evolving`: text input ¥3/M, audio input ¥45/M, cache hit ¥0.15/M, output ¥15/M
    ev_breakdown = calculate_actual_cost_cny(
        category="agent_chat",
        provider="volcengine",
        model_id="doubao-seed-evolving",
        usage={
            "input_tokens": 1_000_000,
            "output_tokens": 100_000,
            "cache_read_tokens": 200_000,
            "input_tokens_details": {"audio_tokens": 100_000},
        },
    )
    assert ev_breakdown.cost_basis == "exact_usage"
    # 700k regular text (0.7 * 3.0 = 2.1) + 100k audio (0.1 * 45.0 = 4.5) + 200k cache (0.2 * 0.15 = 0.03)
    # + 100k output (0.1 * 15.0 = 1.5) = ¥8.13
    assert ev_breakdown.cost_cny == pytest.approx(8.13, rel=1e-3)

    # `wan3.0-video-prime` automatically settles at standard `wan3.0-video` rate when `served_model` downgraded!
    prime_bd = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="wan3.0-video-prime",
        duration_sec=10.0,
        usage={"resolution": "720p", "served_model": "wan3.0-video-prime"},
    )
    downgraded_bd = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="wan3.0-video-prime",
        duration_sec=10.0,
        usage={"resolution": "720p", "served_model": "wan3.0-video"},
    )
    assert downgraded_bd.cost_cny < prime_bd.cost_cny
    assert downgraded_bd.cost_cny == pytest.approx(6.0, rel=1e-3)


def test_connection_validator_slots_and_tts_paralinguistic_isolation() -> None:
    """Verify `wan2.2-s2v` slots, Bailian image ref limits, `MiniMax-M4` VLM auto-upgrade, and TTS tags."""
    img_src = CanvasNode(id="n_img", canvas_id="c", node_type="image", title="人像")
    aud_src = CanvasNode(id="n_aud", canvas_id="c", node_type="audio", title="干声")
    vid_src = CanvasNode(id="n_vid", canvas_id="c", node_type="video", title="参考视频")

    # 1) `wan2.2-s2v`: accepts 1 image + 1 audio_drive, rejects video_ref and last_frame
    s2v_target = CanvasNode(
        id="n_s2v",
        canvas_id="c",
        node_type="video",
        title="口型镜头",
        config={"model": "dashscope:wan2.2-s2v", "params": {}},
    )
    nodes = [img_src, aud_src, vid_src, s2v_target]
    r_img = validate_agent_connection(source=img_src, target=s2v_target, all_nodes=nodes, all_edges=[])
    assert r_img.ok is True
    r_aud = validate_agent_connection(
        source=aud_src,
        target=s2v_target,
        all_nodes=nodes,
        all_edges=[],
        requested_slot="audio_drive",
    )
    assert r_aud.ok is True
    r_vid = validate_agent_connection(source=vid_src, target=s2v_target, all_nodes=nodes, all_edges=[])
    assert r_vid.ok is False
    r_lf = validate_agent_connection(
        source=img_src,
        target=s2v_target,
        all_nodes=nodes,
        all_edges=[],
        requested_slot="last_frame",
    )
    assert r_lf.ok is False

    # 2) `MiniMax-M4` pure-text node receiving an image auto-upgrades to `dashscope:qwen3.8-omni-flash`
    #    when `ark_enabled=False` and `dashscope_key_enabled=True`!
    m4_target = CanvasNode(
        id="n_m4",
        canvas_id="c",
        node_type="text",
        title="文案推理",
        config={"model": "minimax:MiniMax-M4", "params": {}},
    )
    r_m4 = validate_agent_connection(
        source=img_src,
        target=m4_target,
        all_nodes=[img_src, m4_target],
        all_edges=[],
        ark_enabled=False,
        dashscope_key_enabled=True,
    )
    assert r_m4.ok is True
    assert r_m4.upgrade_target_model == "dashscope:qwen3.8-omni-flash"

    # 3) TTS paralinguistic tags `(laughs)` / `<#0.5#>` preserved ONLY on MiniMax Speech 2.8
    raw_tts = '以开心的语气说：“太好啦 (laughs) <#0.5#> 明天放假咯！” 无配乐'
    mm_clean = sanitize_verbatim_tts_prompt(raw_tts, preserve_paralinguistic_tags=True)
    assert "(laughs)" in mm_clean and "<#0.5#>" in mm_clean
    assert "无配乐" not in mm_clean

    cv_clean = sanitize_verbatim_tts_prompt(mm_clean, preserve_paralinguistic_tags=False)
    assert "(laughs)" not in cv_clean and "<#0.5#>" not in cv_clean
    assert "明天放假咯" in cv_clean


@pytest.mark.asyncio
async def test_four_vendor_wire_contracts_and_zero_cost_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mocked HTTP wire-contract tests across Bailian, MiniMax, and Kling providers & zero-cost probes."""
    png_bytes = _tiny_png_bytes()
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    mp3_bytes = b"ID3\x04\x00\x00\x00\x00\x00\x02\x00\x00"
    mp3_hex = mp3_bytes.hex()

    # 1) Kling dual auth (`api_key` vs `HS256` JWT) & raw base64 prefix stripper + ratio clamp
    tok_direct, mode_direct = _build_kling_bearer_token(api_key="Bearer kling-direct-secret")
    assert tok_direct == "kling-direct-secret" and mode_direct == "api_key"

    tok_jwt, mode_jwt = _build_kling_bearer_token(
        access_key="ak_kling_123",
        secret_key="sk_kling_very_secret_key_for_hs256_test",
    )
    assert mode_jwt == "jwt_ak_sk"
    decoded_jwt = jwt.decode(
        tok_jwt,
        "sk_kling_very_secret_key_for_hs256_test",
        algorithms=["HS256"],
        options={"verify_iat": False, "verify_nbf": False},
    )
    assert decoded_jwt["iss"] == "ak_kling_123"
    assert _normalize_kling_image_input("data:image/png;base64,QUJDRA==") == "QUJDRA=="
    assert clamp_kling_aspect_ratio("21:9") == "16:9"
    assert clamp_kling_aspect_ratio("3:4") == "9:16"

    # 2) MiniMax `<think>` block stripper
    clean_m4, thought_m4 = strip_leading_think_blocks("<think>先分析镜头节奏</think>\n第一镜：晨雾江面。")
    assert clean_m4 == "第一镜：晨雾江面。"
    assert thought_m4 == "先分析镜头节奏"

    # 3) Wire-level HTTP mock transport covering probes, Bailian Image/S2V, MiniMax TTS/Music/V1/V2, Kling V1/V2
    captured_requests: list[tuple[str, str, Any]] = []
    kling_v3_attempts = 0

    class _WireMockAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            self.is_closed = False

        async def __aenter__(self) -> _WireMockAsyncClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def aclose(self) -> None:
            self.is_closed = True

        async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
            if method.upper() == "GET":
                return await self.get(url, **kwargs)
            return await self.post(url, **kwargs)

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            headers = kwargs.get("headers") or {}
            params = kwargs.get("params") or {}
            captured_requests.append(("GET", url, params))
            auth = headers.get("Authorization", "")

            # Media binary downloads
            if url.endswith(".png"):
                return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
            if url.endswith(".mp4"):
                return httpx.Response(200, content=mp4_bytes, headers={"content-type": "video/mp4"})

            # Kling zero-cost probe
            if "api-beijing.klingai.com/v1/videos/text2video" in url and (
                "pageNum=1" in url or params.get("pageNum") == 1
            ):
                if "zero-balance" in auth:
                    return httpx.Response(200, json={"code": 1102, "message": "Account resource pack exhausted"})
                if "bad-kling" in auth:
                    return httpx.Response(401, json={"code": 1002, "message": "Invalid authorization"})
                return httpx.Response(200, json={"code": 0, "message": "SUCCEED", "data": []})

            # Bailian async task poll
            if "/api/v1/tasks/tsk_s2v_1" in url:
                return httpx.Response(
                    200,
                    json={
                        "output": {
                            "task_id": "tsk_s2v_1",
                            "task_status": "SUCCEEDED",
                            "results": {"video_url": "https://cdn.example.com/s2v_out.mp4"},
                        },
                        "usage": {"video_duration": 6},
                    },
                )

            # MiniMax V2 poll
            if "/v2/query/video_generation/mm_v2_99" in url:
                return httpx.Response(
                    200,
                    json={
                        "task_id": "mm_v2_99",
                        "status": "Success",
                        "content": {"url": "https://cdn.example.com/mm_h3.mp4"},
                        "base_resp": {"status_code": 0, "status_msg": "success"},
                    },
                )

            # MiniMax V1 poll & file retrieve
            if "/v1/query/video_generation" in url:
                return httpx.Response(
                    200,
                    json={
                        "task_id": "mm_v1_77",
                        "status": "Success",
                        "file_id": "file_mm_77",
                        "base_resp": {"status_code": 0, "status_msg": "success"},
                    },
                )
            if "/v1/files/retrieve" in url:
                return httpx.Response(
                    200,
                    json={
                        "file": {"download_url": "https://cdn.example.com/hailuo23.mp4"},
                        "base_resp": {"status_code": 0, "status_msg": "success"},
                    },
                )

            # Kling V1 task poll (`omni-video`, `text2video`, `image2video`)
            if "api-beijing.klingai.com/v1/videos/" in url:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "task_id": "kl_tsk_1",
                            "task_status": "succeed",
                            "task_result": {
                                "videos": [{"url": "https://cdn.example.com/kling_out.mp4", "duration": "5"}]
                            },
                        },
                    },
                )
            raise AssertionError(f"Unexpected GET {url}")

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal kling_v3_attempts
            headers = kwargs.get("headers") or {}
            body = kwargs.get("json")
            captured_requests.append(("POST", url, body))
            auth = headers.get("Authorization", "")

            # MiniMax zero-cost probe
            if url.endswith("/v1/get_voice"):
                if "mm-no-money" in auth:
                    return httpx.Response(
                        200,
                        json={"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}},
                    )
                if "mm-bad" in auth:
                    return httpx.Response(
                        200,
                        json={"base_resp": {"status_code": 1004, "status_msg": "invalid api key"}},
                    )
                return httpx.Response(
                    200,
                    json={"system_voice": [], "base_resp": {"status_code": 0, "status_msg": "success"}},
                )

            # MiniMax Speech 2.8 TTS
            if url.endswith("/v1/t2a_v2"):
                return httpx.Response(
                    200,
                    json={
                        "data": {"audio": mp3_hex, "status": 2},
                        "extra_info": {"audio_length": 2400, "usage_characters": 18},
                        "base_resp": {"status_code": 0, "status_msg": "success"},
                    },
                )

            # MiniMax Music 3.0
            if url.endswith("/v1/music_generation"):
                return httpx.Response(
                    200,
                    json={
                        "data": {"audio": mp3_hex, "status": 2},
                        "extra_info": {"music_duration": 15000},
                        "base_resp": {"status_code": 0, "status_msg": "success"},
                    },
                )

            # MiniMax V2 (`MiniMax-H3`) & V1 (`MiniMax-Hailuo-2.3`)
            if url.endswith("/v2/video_generation"):
                return httpx.Response(
                    200,
                    json={"task_id": "mm_v2_99", "base_resp": {"status_code": 0, "status_msg": "success"}},
                )
            if url.endswith("/v1/video_generation"):
                return httpx.Response(
                    200,
                    json={"task_id": "mm_v1_77", "base_resp": {"status_code": 0, "status_msg": "success"}},
                )

            # Bailian Multimodal Image (`qwen-image-3.0-pro` & `wan2.7-image-pro` group output)
            if url.endswith("/api/v1/services/aigc/multimodal-generation/generation"):
                assert "*" in body["parameters"]["size"], "Bailian image size must use asterisk W*H!"
                content_items = [{"image": "https://cdn.example.com/bailian_1.png"}]
                if body["model"] == "wan2.7-image-pro":
                    content_items.append({"image": "https://cdn.example.com/bailian_2.png"})
                return httpx.Response(
                    200,
                    json={
                        "request_id": "req_ds_img_1",
                        "output": {"choices": [{"message": {"content": content_items}}]},
                        "usage": {"image_count": len(content_items)},
                    },
                )

            # Bailian `wan2.2-s2v` pure audio-driven lip-sync (MUST NOT include prompt!)
            if url.endswith("/api/v1/services/aigc/image2video/video-synthesis"):
                assert "prompt" not in body.get("input", {}), "wan2.2-s2v input must not pass prompt!"
                assert body["input"]["image_url"] and body["input"]["audio_url"]
                return httpx.Response(
                    200,
                    json={"request_id": "req_s2v_1", "output": {"task_id": "tsk_s2v_1"}},
                )

            # Kling 4.5 V2 -> simulate 404 so V1 fallback is also exercised!
            if "/text-to-video/kling-4.5-preview" in url:
                return httpx.Response(404, json={"code": 404, "message": "V2 route not enabled"})

            # Kling V1 submit (with 1st-attempt `1302` concurrency queue backoff retry!)
            if "api-beijing.klingai.com/v1/videos/" in url:
                kling_v3_attempts += 1
                if kling_v3_attempts == 1:
                    return httpx.Response(200, json={"code": 1302, "message": "parallel task limit reached"})
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"task_id": "kl_tsk_1", "task_status": "submitted"}},
                )
            raise AssertionError(f"Unexpected POST {url}")

    async def _fast_sleep(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(httpx, "AsyncClient", _WireMockAsyncClient)
    monkeypatch.setattr("app.providers.kling.video._sleep_with_cancel", _fast_sleep)
    monkeypatch.setattr("app.providers.minimax.video._sleep_with_cancel", _fast_sleep)
    monkeypatch.setattr("app.providers.dashscope.video._sleep_with_cancel", _fast_sleep)

    # Zero-cost probes (including MiniMax balance vs Kling 0-balance quota_error!)
    p_mm_ok = await probe_minimax_connection(api_key="mm-good-key")
    assert p_mm_ok["ok"] is True and p_mm_ok["status"] == "available"
    p_mm_quota = await probe_minimax_connection(api_key="mm-no-money")
    assert p_mm_quota["status"] == "quota_error"
    p_mm_bad = await probe_minimax_connection(api_key="mm-bad")
    assert p_mm_bad["ok"] is False and p_mm_bad["status"] == "auth_error"

    p_kl_ok = await probe_kling_connection(api_key="good-kling")
    assert p_kl_ok["ok"] is True and p_kl_ok["status"] == "available"
    p_kl_zero = await probe_kling_connection(api_key="zero-balance")
    assert p_kl_zero["status"] == "quota_error"
    p_kl_bad = await probe_kling_connection(api_key="bad-kling")
    assert p_kl_bad["ok"] is False and p_kl_bad["status"] == "auth_error"

    # Bailian Image (`qwen-image-3.0-pro` & `wan2.7-image-pro` group images)
    ds_settings = Settings(dashscope_api_key="sk-ds", dashscope_base_url="")
    ds_img = DashScopeImageProvider(ds_settings)
    res_qwen_img = await ds_img.generate_image(
        ImageGenerationRequest(
            prompt="电影海报「山海经」",
            model_id="qwen-image-3.0-pro",
            ratio="9:16",
            size="2K",
        )
    )
    assert res_qwen_img.media_url == "https://cdn.example.com/bailian_1.png"

    res_wan_group = await ds_img.generate_image(
        ImageGenerationRequest(
            prompt="四季组图",
            model_id="wan2.7-image-pro",
            ratio="16:9",
            size="4K",
            params={"enable_sequential": True, "n": 2},
        )
    )
    assert res_wan_group.media_url == "https://cdn.example.com/bailian_1.png"
    assert len(res_wan_group.extra_media_urls or []) == 1

    # Bailian `wan2.2-s2v` pure audio-driven lip-sync
    ds_vid = DashScopeVideoProvider(ds_settings)
    res_s2v = await ds_vid.generate_video(
        VideoGenerationRequest(
            prompt="会被自动忽略的提示词",
            model_id="wan2.2-s2v",
            resolution="720p",
            first_frame_url="https://cdn.example.com/portrait.png",
            reference_audio_urls=["https://cdn.example.com/speech.wav"],
        )
    )
    assert res_s2v.media_url == "https://cdn.example.com/s2v_out.mp4"

    # MiniMax Speech 2.8 HD + Music 3.0 + V2 H3 + V1 Hailuo 2.3
    mm_settings = Settings(minimax_api_key="mm-good-key")
    mm_aud = MiniMaxAudioProvider(mm_settings)
    res_tts = await mm_aud.generate_audio(
        AudioGenerationRequest(
            text="明天取消上班 (laughs) <#0.4#> 谁赞成谁反对！",
            model_id="speech-2.8-hd",
            voice_id="Chinese (Mandarin)_Warm_Bestie",
            params={"emotion": "happy"},
        )
    )
    assert res_tts.media_bytes == mp3_bytes

    res_music = await mm_aud.generate_audio(
        AudioGenerationRequest(
            text="温暖独立民谣，木吉他与大提琴",
            model_id="music-3.0",
            params={"lyrics": "[Verse]\n晚风吹过海岸线\n[Chorus]\n灯塔在远方闪烁"},
        )
    )
    assert res_music.media_bytes == mp3_bytes

    mm_vid = MiniMaxVideoProvider(mm_settings)
    res_h3 = await mm_vid.generate_video(
        VideoGenerationRequest(
            prompt="雨夜霓虹街头追逐",
            model_id="MiniMax-H3",
            resolution="768p",
            duration_seconds=6,
        )
    )
    assert res_h3.media_url == "https://cdn.example.com/mm_h3.mp4"
    assert str(res_h3.vendor_task_id or res_h3.metadata.get("vendor_task_id", "")).startswith("v2:")

    res_hl23 = await mm_vid.generate_video(
        VideoGenerationRequest(
            prompt="特写眼神微表情变化",
            model_id="MiniMax-Hailuo-2.3-Fast",
            resolution="1080p",
            duration_seconds=10,
        )
    )
    assert res_hl23.media_url == "https://cdn.example.com/hailuo23.mp4"
    assert str(res_hl23.vendor_task_id or res_hl23.metadata.get("vendor_task_id", "")).startswith("v1:")

    # Kling 4.5 Preview (V2 404 -> V1 fallback + `1302` queue backoff retry!)
    kl_settings = Settings(
        kling_access_key="ak_kling_123",
        kling_secret_key="sk_kling_very_secret_key_for_hs256_test",
    )
    kl_vid = KlingVideoProvider(kl_settings)
    res_kl = await kl_vid.generate_video(
        VideoGenerationRequest(
            prompt="武侠竹林长镜头打斗",
            model_id="kling-4.5-preview",
            ratio="21:9",
            duration_seconds=10,
            resolution="1080p",
        )
    )
    assert res_kl.media_url == "https://cdn.example.com/kling_out.mp4"
    assert kling_v3_attempts >= 2


@pytest.mark.asyncio
async def test_cross_vendor_prompt_dialect_compiler_and_share_clone_scrubbing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `direct_runner` cross-vendor `@角色`/`<<<image_1>>>`/`图1`/I2V promotion & share/clone scrubbing."""
    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "tok_dom"

    async def _fake_unlock(*_a: Any, **_kw: Any) -> bool:
        return True

    async def _fake_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _fake_pub)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    hero_stored = await storage.put_bytes(
        _tiny_png_bytes(),
        object_key="canvas/cvs_dom/hero.png",
        content_type="image/png",
    )

    captured_kling_reqs: list[VideoGenerationRequest] = []

    class _CaptureKlingProvider(VideoGenProvider):
        provider_name = "kling"

        async def generate_video(
            self,
            request: VideoGenerationRequest,
            on_progress: Any = None,
        ) -> MediaGenerationResult:
            captured_kling_reqs.append(request)
            return MediaGenerationResult(
                provider="kling",
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                model_id=request.model_id,
                metadata={"duration": 5.0},
            )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dom_exp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            r_alice = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "Alice", "username": "alicedom01", "password": "password123"},
            )
            assert r_alice.status_code == 201
            alice_h = {"Authorization": f"Bearer {r_alice.json()['access_token']}"}
            alice_id = r_alice.json()["user"]["id"]

            r_bob = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "Bob", "username": "bobdom01", "password": "password123"},
            )
            assert r_bob.status_code == 201
            bob_h = {"Authorization": f"Bearer {r_bob.json()['access_token']}"}

            # Save MiniMax + Bailian key-only (without workspace endpoint) + Kling AK/SK
            r_put = await client.put(
                "/api/v1/settings/providers",
                json={
                    "dashscope_api_key": "sk-bailian-key-only-123456",
                    "minimax_api_key": "mm-alice-secret-key-123456",
                    "kling_access_key": "ak-alice-123456",
                    "kling_secret_key": "sk-alice-1234567890",
                },
                headers=alice_h,
            )
            assert r_put.status_code == 200
            p_body = r_put.json()
            assert p_body["dashscope_key_enabled"] is True
            assert p_body["dashscope_workspace_enabled"] is False
            assert p_body["minimax_enabled"] is True
            assert p_body["kling_enabled"] is True
            assert "mm-alice-secret-key-123456" not in p_body["fields"]["minimax_api_key"]["value"]
            assert "sk-alice-1234567890" not in p_body["fields"]["kling_secret_key"]["value"]

            # Partial-BYOK smart default cascades to MiniMax / Kling when Ark is absent!
            assert (
                resolve_smart_default_node_model(
                    "video",
                    ark_enabled=False,
                    dashscope_enabled=False,
                    kling_enabled=True,
                    minimax_enabled=True,
                )
                in ("kling:kling-v3", "minimax:MiniMax-H3", "minimax:MiniMax-Hailuo-2.3")
            )
            # Credential preflight allows `volcengine:doubao-seed-evolving` Agent brain without DeepSeek key!
            ark_only_reg = ModelRegistry(
                Settings(deepseek_api_key="", volcengine_ark_api_key="ark-only-key")
            )
            assert_registry_can_generate(
                ark_only_reg,
                requires_agent=True,
                model_spec="volcengine:doubao-seed-evolving",
            )

            async with maker() as db:
                cvs = Canvas(
                    id="cvs_dom",
                    user_id=alice_id,
                    title="跨厂方言与分享脱敏画布",
                    settings={
                        "shared_public": True,
                        "character_cards": [
                            {
                                "id": "chr_hero",
                                "name": "阿星",
                                "description": "穿深蓝冲锋衣的少年",
                                "reference_image_urls": [hero_stored.public_url],
                                "ark_asset_id": "asset://ark_private_secret_999",
                                "voice_clone_id": "vcl_alice_private_888",
                            }
                        ],
                    },
                )
                n_omni = CanvasNode(
                    id="nod_kl_omni",
                    canvas_id="cvs_dom",
                    node_type="video",
                    title="可灵Omni镜头",
                    status="idle",
                    config={"model": "kling:kling-v3-omni", "params": {"duration": 5}},
                )
                n_i2v = CanvasNode(
                    id="nod_kl_i2v",
                    canvas_id="cvs_dom",
                    node_type="video",
                    title="可灵单图I2V镜头",
                    status="idle",
                    config={
                        "model": "kling:kling-v3",
                        "params": {
                            "duration": 5,
                            "voice_clone_id": "vcl_private_should_strip",
                            "draft_task_id": "cgt_private_should_strip",
                        },
                    },
                )
                db.add_all([cvs, n_omni, n_i2v])
                await db.commit()

                reg = ModelRegistry(Settings(kling_api_key="kl-test"))
                reg.register_video("kling", _CaptureKlingProvider())

                # A) `kling-v3-omni`: `@阿星` & `@图片1` compile to `<<<image_1>>>` and NEVER leak `asset://`!
                await execute_node_directly(
                    db=db,
                    node=n_omni,
                    prompt="@阿星 在雨巷奔跑，参考 @图片1 的服饰细节",
                    models=reg,
                    storage=storage,
                    model_spec="kling:kling-v3-omni",
                    params={"duration": 5, "resolution": "720p"},
                )
                omni_req = captured_kling_reqs[-1]
                assert "<<<image_1>>>" in omni_req.prompt
                assert "asset://" not in omni_req.prompt
                assert all(not u.startswith("asset://") for u in (omni_req.reference_image_urls or []))

                # B) Non-omni `kling-v3`: `@阿星` promotes hero image into `first_frame_url` & strips Seedance brackets!
                await execute_node_directly(
                    db=db,
                    node=n_i2v,
                    prompt="请注意这不是视频编辑。@阿星 抬头微笑【生成目标】电影特写",
                    models=reg,
                    storage=storage,
                    model_spec="kling:kling-v3",
                    params={"duration": 5, "resolution": "720p"},
                )
                i2v_req = captured_kling_reqs[-1]
                assert i2v_req.first_frame_url is not None
                assert "请注意这不是视频编辑" not in i2v_req.prompt
                assert "【生成目标】" not in i2v_req.prompt

            # C) Public `/shared` and cross-user `/clone` MUST scrub `ark_asset_id` and `voice_clone_id`!
            r_shared = await client.get("/api/v1/canvases/cvs_dom/shared")
            assert r_shared.status_code == 200
            shared_card = r_shared.json()["settings"]["character_cards"][0]
            assert "ark_asset_id" not in shared_card
            assert "voice_clone_id" not in shared_card

            r_clone = await client.post("/api/v1/canvases/cvs_dom/clone", headers=bob_h)
            assert r_clone.status_code == 201
            cloned_body = r_clone.json()
            cloned_card = cloned_body["settings"]["character_cards"][0]
            assert not cloned_card.get("ark_asset_id")
            assert not cloned_card.get("voice_clone_id")
            for c_nd in cloned_body["nodes"]:
                c_params = (c_nd.get("config") or {}).get("params") or {}
                assert "voice_clone_id" not in c_params
                assert "draft_task_id" not in c_params
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def test_round2_full_code_review_26_fixes_regressions() -> None:
    """Lock in key P0/P1/P2 fixes from the 26-item full-stack code review."""
    from types import SimpleNamespace

    from app.agents.character_cards import (
        scrub_cross_user_character_cards,
        scrub_cross_user_private_bindings,
    )
    from app.agents.ops.connection_validator import validate_agent_connection
    from app.agents.ops.serializers import (
        VERSIONED_MEDIA_OUTPUT_KEYS,
        can_downgrade_audio_model,
        can_downgrade_video_model,
        enforce_economy_tier_model_guard,
        resolve_smart_default_node_model,
    )
    from app.api.v1.library import _sanitize_template_graph_data
    from app.core.user_credentials import apply_user_credentials_patch, read_user_credentials
    from app.models.user import User
    from app.orchestration.direct_runner import _image_model_max_refs
    from app.providers.base import VideoGenerationRequest
    from app.providers.dashscope.llm import _infer_dashscope_audio_format
    from app.providers.kling.video import KlingVideoProvider, _normalize_kling_image_input
    from app.providers.minimax.video import MiniMaxVideoProvider

    # 1. [P0-3] Multimodal cache overlap & PydanticAI `RequestUsage` field names (`input_audio_tokens`, etc.)
    qwen_bd = calculate_actual_cost_cny(
        category="text_gen",
        provider="dashscope",
        model_id="qwen3.8-omni-flash",
        usage={
            "input_tokens": 100_000,
            "cache_read_tokens": 90_000,
            "output_tokens": 10_000,
            "details": {"video_tokens": 80_000},
        },
    )
    # Must NEVER double-bill 90K cache + 80K video (= 170K); only 10K uncached multimodal + 90K cache!
    assert (
        qwen_bd.pricing_detail["cache_read_tokens"]
        + qwen_bd.pricing_detail["uncached_input_tokens"]
        + qwen_bd.pricing_detail["multimodal_input_tokens"]
        == 100_000
    )

    ev_pigeonhole_bd = calculate_actual_cost_cny(
        category="agent_chat",
        provider="volcengine",
        model_id="doubao-seed-evolving",
        usage={
            "input_tokens": 100_000,
            "input_audio_tokens": 80_000,
            "cache_read_tokens": 90_000,
            "output_tokens": 10_000,
            "output_reasoning_tokens": 4_000,
        },
    )
    # At least 70K of the 90K cache MUST be credited as cached audio (¥2.25/M instead of ¥45/M)
    assert ev_pigeonhole_bd.pricing_detail["audio_cache_read_tokens"] == 70_000
    assert ev_pigeonhole_bd.reasoning_tokens == 4_000

    # Bailian `output_video_duration` takes priority over combined/input duration
    wan_dur_bd = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="wan3.0-video",
        usage={"output_video_duration": 8, "input_video_duration": 12, "resolution": "720p"},
    )
    assert wan_dur_bd.pricing_detail["duration_sec"] == pytest.approx(8.0)

    # 2. [P0-4] Bailian standard API Key (`dashscope_key_enabled=True, dashscope_enabled=False`) routes to `Wan 3.0`
    assert (
        resolve_smart_default_node_model(
            "video",
            media_tier="auto",
            ark_enabled=False,
            dashscope_enabled=False,
            dashscope_key_enabled=True,
            params={"duration": 10},
        )
        == "dashscope:wan3.0-video"
    )
    assert (
        resolve_smart_default_node_model(
            "video",
            media_tier="quality",
            ark_enabled=False,
            dashscope_enabled=False,
            dashscope_key_enabled=True,
            params={"duration": 10},
        )
        == "dashscope:wan3.0-video-prime"
    )

    # 3. [P0-5] Kling 4.5 V2 default `720p` maps to `"1080p"` (never `"720p"`!),
    # Omni tags `first_frame`/`end_frame`/`refer_type`, and MIME parameter regex strips cleanly.
    kl_prov = KlingVideoProvider(Settings(kling_api_key="kl-test"))
    _, _, kl45_payload = kl_prov.build_v2_route_and_payload(
        VideoGenerationRequest(
            model_id="kling-4.5-preview",
            prompt="测试 4.5 默认分辨率",
            resolution="720p",
            duration_seconds=5,
        )
    )
    assert kl45_payload["settings"]["resolution"] == "1080p"

    _, omni_payload = kl_prov.build_v1_route_and_payload(
        VideoGenerationRequest(
            model_id="kling-v3-omni",
            prompt="首尾帧过渡",
            first_frame_url="data:image/png;charset=utf-8;base64,QUJD",
            last_frame_url="data:image/png;base64,REVG",
            reference_video_urls=["https://cdn.example.com/ref.mp4"],
            duration_seconds=5,
        )
    )
    assert _normalize_kling_image_input("data:image/png;charset=utf-8;base64,QUJD") == "QUJD"
    assert omni_payload["image_list"][0]["type"] == "first_frame"
    assert omni_payload["image_list"][-1]["type"] == "end_frame"
    assert omni_payload["video_list"][0]["refer_type"] == "feature"

    # 4. [P0-6] `MiniMax-Hailuo-2.3*` single first_frame, pure-T2V economy guard, and `served_model` billing
    assert enforce_economy_tier_model_guard(
        "video",
        "minimax:MiniMax-Hailuo-2.3",
        media_tier="economy",
        user_text="纯文生视频",
        has_image_refs=False,
    ) == ("minimax:MiniMax-Hailuo-2.3", False)
    assert (
        resolve_smart_default_node_model(
            "video",
            media_tier="economy",
            ark_enabled=False,
            minimax_enabled=True,
            upstream_image_ref_count=0,
        )
        == "minimax:MiniMax-Hailuo-2.3"
    )
    assert (
        resolve_smart_default_node_model(
            "video",
            media_tier="quality",
            ark_enabled=False,
            minimax_enabled=True,
            upstream_image_ref_count=0,
        )
        == "minimax:MiniMax-H3"
    )
    mm_prov = MiniMaxVideoProvider(Settings(minimax_api_key="mm-test"))
    with pytest.raises(ValueError):
        mm_prov.build_v1_create_payload(
            VideoGenerationRequest(
                model_id="MiniMax-Hailuo-2.3",
                prompt="双帧报错",
                first_frame_url="https://cdn.example.com/1.png",
                last_frame_url="https://cdn.example.com/2.png",
            )
        )
    mm_promoted_bd = calculate_actual_cost_cny(
        category="video",
        provider="minimax",
        model_id="MiniMax-Hailuo-2.3-Fast",
        duration_sec=6.0,
        usage={"resolution": "768p", "served_model": "MiniMax-Hailuo-2.3"},
    )
    mm_fast_bd = calculate_actual_cost_cny(
        category="video",
        provider="minimax",
        model_id="MiniMax-Hailuo-2.3-Fast",
        duration_sec=6.0,
        usage={"resolution": "768p"},
    )
    assert mm_promoted_bd.cost_cny > mm_fast_bd.cost_cny

    # 5. [P0-8] Deep scrubbing of top-level `params`, `output`, `voice_id` clone tokens & `asset://`
    dirty_gdata = _sanitize_template_graph_data(
        {
            "character_cards": [
                {
                    "id": "c1",
                    "name": "测试角色",
                    "speaker_id": "S_secret_1",
                    "voice_id": "cosyvoice-v3-secret",
                    "reference_image_urls": ["asset://secret_9", "https://cdn.example.com/ok.png"],
                }
            ],
            "nodes": [
                {
                    "id": "n1",
                    "params": {
                        "voice_clone_id": "vcl_top_secret",
                        "speaker_id": "S_top_secret",
                        "voice_id": "S_private_slot",
                        "reference_images": ["asset://ark_1", "https://cdn.example.com/a.png"],
                    },
                    "config": {
                        "params": {
                            "ark_asset_id": "asset://ark_2",
                            "character_refs": [{"id": "c1"}],
                        }
                    },
                    "output": {
                        "voice_clone_id": "vcl_out_secret",
                        "versions": [{"speaker_id": "S_ver_secret", "url": "https://cdn.example.com/a.mp3"}],
                    },
                }
            ],
        }
    )
    clean_card = scrub_cross_user_character_cards(dirty_gdata["character_cards"])[0]
    assert "speaker_id" not in clean_card
    assert clean_card["reference_image_urls"] == ["https://cdn.example.com/ok.png"]
    clean_nd = scrub_cross_user_private_bindings(dirty_gdata["nodes"][0])
    assert "voice_clone_id" not in clean_nd["params"]
    assert clean_nd["params"]["voice_id"] == "auto"
    assert clean_nd["params"]["reference_images"] == ["https://cdn.example.com/a.png"]
    assert "ark_asset_id" not in clean_nd["config"]["params"]
    assert "voice_clone_id" not in clean_nd["output"]
    assert "speaker_id" not in clean_nd["output"]["versions"][0]

    # 6. [P1-1] Kling dual-auth mutual exclusion on credential patch
    u_kl = User(id="u_kl", username="kl_user", password_hash="x", provider_credentials={})
    apply_user_credentials_patch(u_kl, {"kling_api_key": "kl-single-key"})
    assert read_user_credentials(u_kl).get("kling_api_key") == "kl-single-key"
    apply_user_credentials_patch(
        u_kl, {"kling_access_key": "kl-ak-1", "kling_secret_key": "kl-sk-1"}
    )
    creds_after_aksk = read_user_credentials(u_kl)
    assert "kling_api_key" not in creds_after_aksk
    assert creds_after_aksk.get("kling_access_key") == "kl-ak-1"

    # 7. [P1-2], [P1-3], [P1-4], [P1-8], [P2-1]
    assert _infer_dashscope_audio_format("data:audio/ogg;base64,AAAA") == "ogg"
    assert _image_model_max_refs("dashscope:qwen-image-3.0-pro", has_mask=True) == 2
    assert _image_model_max_refs("dashscope:wan2.7-image-pro", has_mask=True) == 3
    assert "extra_image_urls" in VERSIONED_MEDIA_OUTPUT_KEYS
    assert estimate_generation_cost_cny(
        "image", "dashscope:wan2.7-image-pro", {"enable_sequential": True}
    )[0] == pytest.approx(2.0)
    assert can_downgrade_video_model(
        "dashscope:wan2.2-s2v",
        params={"resolution": "1080p", "duration": 6},
        ref_image_count=1,
        ref_video_count=0,
        ref_audio_count=1,
    )[0] is True
    assert can_downgrade_audio_model(
        "dashscope:cosyvoice-v3-flash",
        params={"purpose": "voice"},
        ref_image_count=0,
        ref_video_count=0,
        ref_audio_count=0,
    )[0] is False
    res_ds_only_up = validate_agent_connection(
        source=SimpleNamespace(id="s_i", node_type="image", title="图", config={}),
        target=SimpleNamespace(
            id="t_t", node_type="text", title="文", config={"model": "deepseek:deepseek-v4-pro"}
        ),
        all_nodes=[],
        all_edges=[],
        ark_enabled=False,
        dashscope_key_enabled=False,
        deepseek_enabled=True,
    )
    assert res_ds_only_up.ok is True
    assert res_ds_only_up.upgrade_target_model == "deepseek:deepseek-flash"


def test_round3_final_post_fix_review_20_items_regressions() -> None:
    """Regression suite for the 20 verified items in `domestic_models_final_round_review.md`."""
    from types import SimpleNamespace

    from app.agents.character_cards import (
        scrub_cross_user_character_cards,
        strip_dangling_voice_clone_model_spec,
    )
    from app.agents.ops.serializers import (
        can_downgrade_audio_model,
        resolve_audio_smart_default_with_cards,
    )
    from app.orchestration.direct_runner import (
        _CANONICAL_IMAGE_RATIO_SET,
        _closest_canonical_image_ratio,
    )

    # 1. [P0-2] Kling 4.5 omitted resolution defaults to 1080p (¥0.57/s -> 20s = ¥11.40 > ¥10 guard!)
    k45_default_p = clamp_video_params_for_model("kling:kling-4.5-preview", {})
    assert k45_default_p["resolution"] == "1080p"
    k45_draft_p = clamp_video_params_for_model("kling:kling-4.5-preview", {"is_draft": True})
    assert k45_draft_p["resolution"] == "480p"
    est_20s_k45, _ = estimate_generation_cost_cny(
        "video", "kling:kling-4.5-preview", {"duration": 20}
    )
    assert est_20s_k45 == pytest.approx(11.40)
    assert requires_high_cost_approval(est_20s_k45) is True
    est_std_v1_k45, _ = estimate_generation_cost_cny(
        "video", "kling:kling-4.5-preview", {"duration": 10, "kling_mode": "std"}
    )
    assert est_std_v1_k45 == pytest.approx(3.50)

    # 2. [P0-3] Keyframe-only video models normalize stale `video_mode="reference"` to `"first_last"`
    kv3_norm_p = clamp_video_params_for_model(
        "kling:kling-v3",
        {"video_mode": "reference", "omni_reference_task_type": "reference"},
    )
    assert kv3_norm_p["video_mode"] == "first_last"
    assert "omni_reference_task_type" not in kv3_norm_p

    # 3. [P1-1] & [P1-2] Dangling `voice_model_spec` scrubbing & Volcengine ICL 2.0 `vcl_*` routing
    scrubbed_cards = scrub_cross_user_character_cards(
        [
            {
                "id": "chr_vc_leak",
                "name": "咕咕",
                "voice_clone_id": "vcl_secret_owner",
                "voice_model_spec": "dashscope:cosyvoice-v3-flash",
            }
        ]
    )
    assert "voice_clone_id" not in scrubbed_cards[0]
    assert "voice_model_spec" not in scrubbed_cards[0]
    dangling_card = strip_dangling_voice_clone_model_spec(
        {"id": "chr_d", "name": "阿星", "voice_model_spec": "volcengine:seed-icl-2.0"}
    )
    assert "voice_model_spec" not in dangling_card

    # Dangling `voice_model_spec` alone never routes `@阿星` to a 0-ref clone model
    routed_no_ref = resolve_audio_smart_default_with_cards(
        media_tier="auto",
        user_text="让阿星说一句话",
        title="阿星台词",
        prompt="@阿星 明天不上班",
        params={"purpose": "voice"},
        dashscope_key_enabled=True,
        minimax_enabled=True,
        character_cards=[{"id": "chr_d", "name": "阿星", "voice_model_spec": "dashscope:cosyvoice-v3-flash"}],
    )
    assert not routed_no_ref.startswith("dashscope:cosyvoice")

    # Valid Volcengine ICL 2.0 card with `vcl_*` routes cleanly when `speech_enabled=True`
    routed_icl_vcl = resolve_audio_smart_default_with_cards(
        media_tier="auto",
        user_text="让阿星说一句话",
        title="阿星台词",
        prompt="@阿星 明天不上班",
        params={"purpose": "voice"},
        speech_enabled=True,
        volcengine_icl_enabled=False,
        character_cards=[
            {
                "id": "chr_icl",
                "name": "阿星",
                "voice_clone_id": "vcl_icl_ready",
                "voice_model_spec": "volcengine:seed-icl-2.0",
            }
        ],
    )
    assert routed_icl_vcl == "volcengine:seed-icl-2.0"
    assert can_downgrade_audio_model(
        "volcengine:seed-icl-2.0",
        params={"voice_clone_id": "vcl_icl_ready"},
    )[0] is True
    assert can_downgrade_audio_model(
        "volcengine:seed-icl-2.0",
        params={"_has_default_volc_icl_slot": True},
    )[0] is True
    assert can_downgrade_audio_model(
        "dashscope:cosyvoice-v3-flash",
        params={"voice_clone_id": "vcl_volc_slot_only", "_vcl_db_compatible": False},
    )[0] is False

    # 4. [P1-4] Video -> first_frame -> Video shot chaining on keyframe-only models & >20s S2V guard
    vid_src = SimpleNamespace(id="v_up", node_type="video", title="上一镜", config={}, status="done")
    kv3_dst = SimpleNamespace(
        id="v_kv3",
        node_type="video",
        title="下一镜",
        config={"model": "kling:kling-v3", "params": {"video_mode": "first_last"}},
        status="idle",
    )
    hl_dst = SimpleNamespace(
        id="v_hl",
        node_type="video",
        title="海螺下一镜",
        config={"model": "minimax:MiniMax-Hailuo-2.3", "params": {"video_mode": "first_last"}},
        status="idle",
    )
    assert (
        validate_agent_connection(
            source=vid_src,
            target=kv3_dst,
            requested_slot="first_frame",
            all_nodes=[vid_src, kv3_dst],
            all_edges=[],
        ).ok
        is True
    )
    assert (
        validate_agent_connection(
            source=vid_src,
            target=hl_dst,
            requested_slot="first_frame",
            all_nodes=[vid_src, hl_dst],
            all_edges=[],
        ).ok
        is True
    )
    hl_lf_locked = validate_agent_connection(
        source=vid_src,
        target=hl_dst,
        requested_slot="last_frame",
        all_nodes=[vid_src, hl_dst],
        all_edges=[],
        minimax_enabled=True,
    )
    assert hl_lf_locked.ok is False
    hl_dst_auto = SimpleNamespace(
        id="v_hl_auto",
        node_type="video",
        title="海螺自动镜",
        config={
            "model": "minimax:MiniMax-Hailuo-2.3",
            "model_source": "auto",
            "params": {"video_mode": "first_last"},
        },
        status="idle",
    )
    hl_lf_up = validate_agent_connection(
        source=vid_src,
        target=hl_dst_auto,
        requested_slot="last_frame",
        all_nodes=[vid_src, hl_dst_auto],
        all_edges=[],
        minimax_enabled=True,
    )
    assert hl_lf_up.ok is True
    assert hl_lf_up.upgrade_target_model == "minimax:MiniMax-H3"

    # >20s `auto` Wan 3.0 node must NOT auto-downgrade to `wan2.2-s2v` on 1 image + 1 audio
    img_s = SimpleNamespace(id="i_s", node_type="image", title="人像", config={}, status="done")
    aud_s = SimpleNamespace(id="a_s", node_type="audio", title="长配音", config={}, status="done")
    wan30_long = SimpleNamespace(
        id="v_w30",
        node_type="video",
        title="28秒长镜",
        config={
            "model": "dashscope:wan3.0-video",
            "model_source": "auto",
            "params": {"duration": 28, "video_mode": "first_last"},
        },
        status="idle",
    )
    ff_edge = SimpleNamespace(
        id="e_ff",
        source_node_id="i_s",
        target_node_id="v_w30",
        edge_meta={"slot": "first_frame"},
    )
    res_long_w30 = validate_agent_connection(
        source=aud_s,
        target=wan30_long,
        all_nodes=[img_s, aud_s, wan30_long],
        all_edges=[ff_edge],
        ark_enabled=False,
        dashscope_key_enabled=True,
    )
    assert res_long_w30.upgrade_target_model != "dashscope:wan2.2-s2v"

    # 5. [P1-7] `"4:5"` canonical image ratio bucket
    assert "4:5" in _CANONICAL_IMAGE_RATIO_SET
    assert _closest_canonical_image_ratio(1080, 1350) == "4:5"

    # 6. [P2-1] Per-model positive duration clamping while preserving `-1` adaptive duration
    assert clamp_video_params_for_model("kling:kling-v3", {"duration": 35})["duration"] == 15
    assert clamp_video_params_for_model("kling:kling-4.5-preview", {"duration": 60})["duration"] == 45
    assert clamp_video_params_for_model("minimax:MiniMax-H3", {"duration": 25})["duration"] == 15
    assert clamp_video_params_for_model("dashscope:wan3.0-video", {"duration": 40})["duration"] == 30
    assert clamp_video_params_for_model("dashscope:wan2.2-s2v", {"duration": 28})["duration"] == 20
    assert (
        clamp_video_params_for_model("volcengine:doubao-seedance-2-0-260128", {"duration": 25})[
            "duration"
        ]
        == 15
    )
    assert (
        clamp_video_params_for_model("volcengine:doubao-seedance-2-5-260628", {"duration": -1})[
            "duration"
        ]
        == -1
    )

    # 7. [P2-2] & [P2-5] Volcengine `web_search` companion token billing & Kling 3.0 default sound=on
    ark_ws_bd = calculate_actual_cost_cny(
        category="web_search",
        provider="volcengine",
        model_id="doubao-seed-evolving",
        media_count=1,
        usage={"search_calls": 1, "input_tokens": 100_000, "output_tokens": 10_000},
    )
    # 1 search call (¥0.03) + 100k input (¥0.30) + 10k output (¥0.15) = ¥0.48
    assert ark_ws_bd.cost_cny == pytest.approx(0.48, rel=1e-3)
    assert ark_ws_bd.input_tokens == 100_000
    assert ark_ws_bd.output_tokens == 10_000

    # Kling 3.0 defaults to sound="on" (std 720p: ¥0.60/s * 5s = ¥3.00; silent: ¥0.48/s * 5s = ¥2.40)
    assert estimate_generation_cost_cny(
        "video", "kling:kling-v3", {"duration": 5, "resolution": "720p"}
    )[0] == pytest.approx(3.0)
    assert estimate_generation_cost_cny(
        "video", "kling:kling-v3", {"duration": 5, "resolution": "720p", "generate_audio": False}
    )[0] == pytest.approx(2.4)


@pytest.mark.asyncio
async def test_round4_uncommitted_diff_review_28_items_regressions() -> None:
    """End-to-end regression assertions for the 28-item uncommitted diff review fixes & optimizations."""
    from types import SimpleNamespace

    from app.agents.character_cards import (
        is_personal_voice_clone_storage_url,
        scrub_cross_user_character_cards,
    )
    from app.agents.ops.connection_validator import validate_agent_connection
    from app.agents.ops.serializers import (
        clamp_video_params_for_model,
        normalize_node_model_spec,
        resolve_smart_default_node_model,
        vcl_row_matches_target_audio_model,
    )
    from app.api.v1.admin_evals import _model_has_credentials
    from app.api.v1.runs import _resolve_effective_user_agent_model
    from app.core.config import Settings
    from app.core.user_credentials import apply_user_credentials_patch
    from app.evals.settings_service import normalize_eval_llm_model_spec
    from app.models.user import User
    from app.orchestration.direct_runner import _filter_voice_id_for_audio_provider
    from app.orchestration.node_status_utils import reset_cancelled_node_status
    from app.orchestration.session_runner import _classify_llm_error, _is_retryable_llm_error
    from app.providers.base import VideoGenerationRequest
    from app.providers.dashscope.image import _resolve_sequential_count
    from app.providers.kling.video import KlingVideoProvider
    from app.providers.minimax.video import MiniMaxVideoProvider
    from app.providers.volcengine.client import build_volcengine_openai_client
    from app.schemas.execution import ReceptionPromptRequest

    # 1. [P0-1] Pure-Volcengine user auto-switches unconfigured `deepseek:deepseek-flash` to `doubao-seed-evolving`
    ark_only_user = User(
        id="usr_ark_only",
        username="arkonly",
        nickname="ArkOnly",
        password_hash="x",
    )
    apply_user_credentials_patch(ark_only_user, {"volcengine_ark_api_key": "ark-key-only"})
    assert (
        _resolve_effective_user_agent_model(ark_only_user, "deepseek:deepseek-flash")
        == "volcengine:doubao-seed-evolving"
    )
    assert (
        _resolve_effective_user_agent_model(ark_only_user, None)
        == "volcengine:doubao-seed-evolving"
    )

    # 2. [P1-2] Pure-DashScope audio smart default & legacy Seedance 2.5 260128 alias (`P2-5`)
    assert (
        resolve_smart_default_node_model(
            "audio",
            ark_enabled=False,
            speech_enabled=False,
            deepseek_enabled=False,
            dashscope_key_enabled=True,
            minimax_enabled=False,
        )
        == "dashscope:cosyvoice-v3-flash"
    )
    norm_s25, err_s25 = normalize_node_model_spec("video", "volcengine:doubao-seedance-2-5-260128")
    assert err_s25 is None
    assert norm_s25 == "volcengine:doubao-seedance-2-5-260628"
    norm_auto, err_auto = normalize_node_model_spec("image", "auto")
    assert norm_auto is None and err_auto is None

    # 3. [P1-3] Credential-aware multimodal `media -> text` upgrade without breaking `ark_enabled=None`
    img_n = SimpleNamespace(
        id="n_img",
        node_type="image",
        title="海报",
        config={},
        output={"url": "https://cdn.example.com/a.png"},
    )
    aud_n = SimpleNamespace(
        id="n_aud",
        node_type="audio",
        title="录音",
        config={},
        output={"url": "https://cdn.example.com/a.mp3"},
    )
    txt_v32 = SimpleNamespace(
        id="n_txt_v32",
        node_type="text",
        title="解读",
        config={"model": "deepseek:deepseek-v3-2"},
        output={},
    )
    txt_flash = SimpleNamespace(
        id="n_txt_fl",
        node_type="text",
        title="闪读",
        config={"model": "deepseek:deepseek-flash"},
        output={},
    )
    # Offline default (`ark_enabled=None`) preserves `volcengine:doubao-seed-2-1-pro-260915`
    res_offline = validate_agent_connection(
        source=img_n, target=txt_v32, all_nodes=[img_n, txt_v32], all_edges=[]
    )
    assert res_offline.upgrade_target_model == "volcengine:doubao-seed-2-1-pro-260915"
    # Pure DeepSeek (`ark_enabled=False, dashscope_key_enabled=False, deepseek_enabled=True`) -> `deepseek-flash`
    res_ds_only = validate_agent_connection(
        source=img_n,
        target=txt_v32,
        all_nodes=[img_n, txt_v32],
        all_edges=[],
        ark_enabled=False,
        dashscope_key_enabled=False,
        deepseek_enabled=True,
    )
    assert res_ds_only.upgrade_target_model == "deepseek:deepseek-flash"
    # Self-upgrade suppressed when target is already `deepseek:deepseek-flash`
    res_ds_self = validate_agent_connection(
        source=img_n,
        target=txt_flash,
        all_nodes=[img_n, txt_flash],
        all_edges=[],
        ark_enabled=False,
        dashscope_key_enabled=False,
        deepseek_enabled=True,
    )
    assert res_ds_self.upgrade_target_model is None
    # Audio -> Text on pure DeepSeek yields no multimodal upgrade (`deepseek-flash` lacks audio input)
    res_aud_ds = validate_agent_connection(
        source=aud_n,
        target=txt_v32,
        all_nodes=[aud_n, txt_v32],
        all_edges=[],
        ark_enabled=False,
        dashscope_key_enabled=False,
        deepseek_enabled=True,
    )
    assert res_aud_ds.upgrade_target_model is None

    # 4. [P1-5] Evals multi-provider LLM normalization & non-LLM media rejection (`happywan` -> False)
    assert normalize_eval_llm_model_spec("qwen3.8-omni-flash") == "dashscope:qwen3.8-omni-flash"
    assert normalize_eval_llm_model_spec("minimax-m4") == "minimax:MiniMax-M4"
    with pytest.raises(ValueError, match="不支持非文本媒体生成模型"):
        normalize_eval_llm_model_spec("dashscope:happywan")
    fake_resolved = SimpleNamespace(
        secrets={
            "eval_dashscope_api_key": "sk-ds-test",
            "eval_minimax_api_key": "mm-test",
        }
    )
    assert _model_has_credentials("dashscope:qwen3.8-omni-flash", fake_resolved) is True
    assert _model_has_credentials("minimax:MiniMax-M4", fake_resolved) is True
    assert _model_has_credentials("dashscope:happywan", fake_resolved) is False
    assert _model_has_credentials("bailian:happywan", fake_resolved) is False

    # 5. [P1-6] Kling lone `last_frame_url` rejection on V1 non-Omni & V2, plus V2 `extra_imgs` dedup
    kling_prov = KlingVideoProvider(Settings(kling_api_key="kl-test"))
    with pytest.raises(ValueError, match="必须同时绑定首帧"):
        kling_prov.build_v1_route_and_payload(
            VideoGenerationRequest(
                prompt="尾帧测试",
                model_id="kling-v3",
                last_frame_url="https://cdn.example.com/tail.png",
            )
        )
    with pytest.raises(ValueError, match="必须同时绑定首帧"):
        kling_prov.build_v2_route_and_payload(
            VideoGenerationRequest(
                prompt="尾帧测试",
                model_id="kling-4.5-preview",
                last_frame_url="https://cdn.example.com/tail.png",
            )
        )
    _, _, v2_payload = kling_prov.build_v2_route_and_payload(
        VideoGenerationRequest(
            prompt="首尾帧去重测试",
            model_id="kling-4.5-preview",
            first_frame_url="https://cdn.example.com/head.png",
            last_frame_url="https://cdn.example.com/tail.png",
            reference_image_urls=[
                "https://cdn.example.com/head.png",
                "https://cdn.example.com/tail.png",
                "https://cdn.example.com/ref1.png",
            ],
        )
    )
    v2_ref_urls = [c["url"] for c in v2_payload["contents"] if c.get("type") == "reference_image"]
    assert v2_ref_urls == ["https://cdn.example.com/ref1.png"]

    # 6. [P1-7] Volcengine non-retryable 429 quota/limit tokens, `max_retries=0`, and error classification
    ark_cli = build_volcengine_openai_client(Settings(volcengine_ark_api_key="ark-test"))
    assert ark_cli.max_retries == 0
    await ark_cli.close()
    err_limit = RuntimeError("Error code: 429 - {'error': {'code': 'SetLimitExceeded'}}")
    err_trial = RuntimeError("HTTP 429 FreeTrialQuotaExceeded: free trial quota exhausted")
    err_qps = RuntimeError("HTTP 429 TooManyRequests: RequestBurstTooFast")
    assert _is_retryable_llm_error(err_limit) is False
    assert _is_retryable_llm_error(err_trial) is False
    assert _is_retryable_llm_error(err_qps) is True
    code_limit, msg_limit = _classify_llm_error(
        err_limit, turn_provider="volcengine", turn_model_id="doubao-seed-evolving"
    )
    assert code_limit == "insufficient_balance"
    assert "推理限额" in msg_limit or "火山方舟" in msg_limit

    # 7. [P1-8] Personal `users/<uid>/voice_clones/...` storage URL scrubbed on team templates
    assert is_personal_voice_clone_storage_url("/static/storage/users/usr_1/voice_clones/a.wav")
    assert not is_personal_voice_clone_storage_url("https://cdn.example.com/assets/team_voice.wav")
    team_scrubbed = scrub_cross_user_character_cards(
        [
            {
                "id": "chr_1",
                "name": "小新",
                "voice_clone_id": "vcl_abc",
                "voice_reference_audio_url": "/static/storage/users/usr_1/voice_clones/a.wav",
                "voice_model_spec": "dashscope:cosyvoice-v3-flash",
            },
            {
                "id": "chr_2",
                "name": "共享配音员",
                "voice_reference_audio_url": "https://cdn.example.com/assets/team_voice.wav",
                "voice_model_spec": "dashscope:cosyvoice-v3-flash",
            },
        ],
        strip_personal_voice_clone_urls=True,
    )
    assert "voice_reference_audio_url" not in team_scrubbed[0]
    assert "voice_model_spec" not in team_scrubbed[0]
    assert (
        team_scrubbed[1]["voice_reference_audio_url"]
        == "https://cdn.example.com/assets/team_voice.wav"
    )
    assert team_scrubbed[1]["voice_model_spec"] == "dashscope:cosyvoice-v3-flash"

    # 8. [P2-2, P2-6, P2-8, P2-10, P2-11, OPT-6] Schema, draft clamp, sequential count, voice filter & node status
    req_min = ReceptionPromptRequest(message="测试极简思考", thinking_effort="minimal")
    req_xh = ReceptionPromptRequest(message="测试超高思考", thinking_effort="xhigh")
    assert req_min.thinking_effort == "minimal" and req_xh.thinking_effort == "xhigh"

    clamped_k45 = clamp_video_params_for_model(
        "kling:kling-4.5-preview", {"resolution": "720p", "is_draft": True, "draft": True}
    )
    assert clamped_k45["resolution"] == "480p"
    assert "is_draft" not in clamped_k45 and "draft" not in clamped_k45

    assert _resolve_sequential_count({"image_count": 3}) == (False, 3)
    assert _resolve_sequential_count({"enable_sequential": True, "image_count": 6}) == (True, 6)

    # `vcl_*` MUST stay valid on Bailian (`dashscope`) and Volcengine VC, but stripped on MiniMax / Seed Audio 1.5
    assert (
        _filter_voice_id_for_audio_provider("vcl_abc", "dashscope", is_voice_clone_model=True)
        == "vcl_abc"
    )
    assert (
        _filter_voice_id_for_audio_provider("vcl_abc", "volcengine", is_voice_clone_model=True)
        == "vcl_abc"
    )
    assert (
        _filter_voice_id_for_audio_provider("vcl_abc", "volcengine", is_voice_clone_model=False)
        is None
    )
    assert (
        _filter_voice_id_for_audio_provider("vcl_abc", "minimax", is_voice_clone_model=False)
        is None
    )
    assert (
        _filter_voice_id_for_audio_provider("file://ark_1", "dashscope", is_voice_clone_model=True)
        is None
    )

    cosy_row = SimpleNamespace(
        provider="dashscope",
        target_model="cosyvoice-v3-flash",
        vendor_voice_id="cosyvoice-v3-flash-1",
        source_audio_url="",
    )
    cosy_row_with_src = SimpleNamespace(
        provider="dashscope",
        target_model="cosyvoice-v3-flash",
        vendor_voice_id="cosyvoice-v3-flash-1",
        source_audio_url="https://cdn.example.com/ref.wav",
    )
    qwen_vc_row = SimpleNamespace(
        provider="dashscope",
        target_model="qwen3-tts-vc-realtime-2026-01-15",
        vendor_voice_id="qwen-tts-vc-1",
        source_audio_url="",
    )
    assert vcl_row_matches_target_audio_model(cosy_row, "dashscope:cosyvoice-v3-flash") is True
    assert vcl_row_matches_target_audio_model(cosy_row, "dashscope:cosyvoice-v3-plus") is False
    assert (
        vcl_row_matches_target_audio_model(
            cosy_row, "dashscope:qwen3-tts-vc-realtime-2026-01-15"
        )
        is False
    )
    assert (
        vcl_row_matches_target_audio_model(
            cosy_row_with_src, "dashscope:qwen3-tts-vc-realtime-2026-01-15"
        )
        is True
    )
    assert (
        vcl_row_matches_target_audio_model(
            qwen_vc_row, "dashscope:qwen3-tts-vc-realtime-2026-01-15"
        )
        is True
    )

    mm_vid = MiniMaxVideoProvider(Settings(minimax_api_key="mm-test"))
    with pytest.raises(ValueError, match="无效的 MiniMax 视频恢复任务 ID"):
        await mm_vid.generate_video(
            VideoGenerationRequest(prompt="hi", model_id="MiniMax-H3"),
            resume_task_id="v2:",
        )
    await mm_vid.aclose()

    assert reset_cancelled_node_status(SimpleNamespace(output={})) == "idle"
    assert (
        reset_cancelled_node_status(
            SimpleNamespace(output={"versions": [{"url": "https://cdn.example.com/v1.png"}]})
        )
        == "done"
    )

