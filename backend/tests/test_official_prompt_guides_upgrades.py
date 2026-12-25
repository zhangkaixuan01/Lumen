"""Comprehensive regression tests for Plan v2 Official Prompt Guides Upgrades & P0/P1 Fixes."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry
from app.agents.character_cards import (
    match_character_cards_in_prompt,
    normalize_ark_asset_id,
    render_character_cards_blackboard,
)
from app.agents.context import build_canvas_blackboard_and_diff
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.ops.connection_validator import (
    SEED_AUDIO_1_5_UPGRADE_MODEL,
    validate_agent_connection,
)
from app.agents.ops.serializers import (
    can_downgrade_video_model,
    enforce_economy_tier_model_guard,
    resolve_smart_default_node_model,
)
from app.agents.perception import _detect_mime_type
from app.agents.tools.generation_tools import generate
from app.core.config import Settings
from app.core.database import get_db
from app.core.pricing import estimate_generation_cost_cny
from app.core.security import create_access_token, hash_password
from app.core.user_credentials import apply_user_credentials_patch
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.user import User
from app.orchestration.direct_runner import (
    _build_subtitle_markdown,
    _collect_slotted_upstream_context,
    _enforce_inline_payload_budget,
    _InlinePayloadBudget,
    _substitute_at_tokens_in_place,
    compute_node_input_ref_mapping,
    execute_node_directly,
)
from app.providers.base import (
    AudioGenerationRequest,
    MediaGenerationResult,
    TextGenerationRequest,
    TextGenerationResult,
    VideoGenerationRequest,
)
from app.providers.registry import ModelRegistry
from app.providers.volcengine.audio import SEED_AUDIO_1_5_MODEL_ID, VolcengineAudioProvider
from app.providers.volcengine.client import translate_volcengine_error
from app.providers.volcengine.video import VolcengineVideoProvider
from app.schemas.canvas import EdgeRead
from app.storage.local import LocalStorageProvider

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _dummy_ctx(deps: AgentDeps) -> Any:
    return SimpleNamespace(deps=deps)


def _make_storage(tmp_path: Path) -> LocalStorageProvider:
    return LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://localhost:8000/static/uploads",
        )
    )


def _make_node(
    nid: str,
    node_type: str,
    title: str,
    *,
    canvas_id: str = "cvs_t",
    model: str | None = None,
    prompt: str = "",
    params: dict[str, Any] | None = None,
    output: dict[str, Any] | None = None,
    summary: str = "",
    status: str = "done",
) -> CanvasNode:
    cfg: dict[str, Any] = {"prompt": prompt, "params": dict(params or {})}
    if model:
        cfg["model"] = model
    return CanvasNode(
        id=nid,
        canvas_id=canvas_id,
        node_type=node_type,
        title=title,
        status=status,
        config=cfg,
        output=dict(output or {}),
        summary=summary,
    )


def _make_edge(
    eid: str,
    src_id: str,
    dst_id: str,
    *,
    canvas_id: str = "cvs_t",
    slot: str | None = None,
    created_at: datetime | None = None,
) -> CanvasEdge:
    e = CanvasEdge(
        id=eid,
        canvas_id=canvas_id,
        source_node_id=src_id,
        target_node_id=dst_id,
        edge_meta={"slot": slot} if slot else {},
    )
    if created_at is not None:
        e.created_at = created_at
    return e


# ---------------------------------------------------------------------------
# 1. VolcengineVideoProvider: wire IDs, isolation, draft, web_search, poll err
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_volcengine_video_provider_protocol_isolation_draft_web_search_and_poll_errors() -> None:
    prov = VolcengineVideoProvider(Settings(volcengine_ark_api_key="ark-test-key"))

    # 1a. Canonical wire model IDs
    kw_flash = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-flash",
            prompt="航拍城市夜景",
            resolution="4k",  # Flash must clamp 1080p/4k -> 720p
            draft=False,
        )
    )
    assert kw_flash["model"] == "doubao-seedance-2-5-flash-261115"
    assert kw_flash["resolution"] == "720p"
    assert "draft" not in kw_flash

    kw_flash_draft = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-flash",
            prompt="草稿测试",
            resolution="1080p",
            draft=True,
        )
    )
    assert kw_flash_draft["resolution"] == "480p"
    assert "draft" not in kw_flash_draft

    # 1b. Seedance 2.0 isolation
    kw_20 = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-0",
            prompt="镜头1 街景推镜，镜头2 特写微笑",
            first_frame_url="https://cdn.example.com/ff.png",
            ratio="16:9",  # Must NOT be forced to "adaptive" on 2.0
            duration_seconds=25,  # Clamped to 15s on 2.0
            output_format="mov",  # Must NOT emit output_format on 2.0
            omni_reference_task_type="edit",  # Must NOT emit omni_reference_task_type on 2.0
            draft=True,  # Must NOT emit draft on 2.0
            params={
                "camera_fixed": True,
                "seed": 123,
                "frames": 121,
                "prompt_extend": True,
                "service_tier": "flex",
                "extra_body": {
                    "camera_fixed": True,
                    "omni_reference_task_type": "edit",
                    "output_format": "mov",
                    "draft": True,
                },
            },
        )
    )
    assert kw_20["model"] == "doubao-seedance-2-0-260128"
    assert kw_20["ratio"] == "16:9"
    assert kw_20["duration"] == 15
    assert "draft" not in kw_20
    assert "extra_body" not in kw_20
    for forbidden in ("camera_fixed", "seed", "frames", "prompt_extend", "service_tier"):
        assert forbidden not in kw_20

    # Seedance 2.0 pure-audio without visual ref rejected
    with pytest.raises(ValueError, match="纯音频"):
        prov.build_create_kwargs(
            VideoGenerationRequest(
                model_id="doubao-seedance-2-0",
                prompt="按节奏生成画面",
                reference_audio_urls=["https://cdn.example.com/beat.wav"],
            )
        )

    # 1c. Step 1 draft=True on Flagship: forces 480p, sets draft=True, omits output_format="mov"
    kw_step1 = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="雨夜赛博街景",
            resolution="1080p",
            output_format="mov",
            draft=True,
            params={"extra_body": {"output_format": "mov"}},
        )
    )
    assert kw_step1["draft"] is True
    assert kw_step1["resolution"] == "480p"
    assert "output_format" not in kw_step1.get("extra_body", {})

    # 1d. Step 2 draft_task_id upscale: strictly omits generation params, promotes resolution, rejects Flash/2.0
    kw_step2 = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="",
            draft_task_id="cgt-2026-draft-001",
            resolution="720p",  # Promoted to 1080p
            output_format="mov",
            duration_seconds=10,
            ratio="16:9",
            generate_audio=True,
            omni_reference_task_type="reference",
            draft=True,
            web_search=True,
            params={
                "service_tier": "default",
                "camera_fixed": True,
                "extra_body": {"duration": 10, "omni_reference_task_type": "reference"},
            },
        )
    )
    assert kw_step2["content"] == [{"type": "draft_task", "draft_task": {"id": "cgt-2026-draft-001"}}]
    assert kw_step2["resolution"] == "1080p"
    assert kw_step2["service_tier"] == "default"
    assert kw_step2["extra_body"] == {"output_format": "mov"}
    for omitted in (
        "duration",
        "ratio",
        "generate_audio",
        "omni_reference_task_type",
        "draft",
        "tools",
        "camera_fixed",
    ):
        assert omitted not in kw_step2

    for bad_mid in ("doubao-seedance-2-5-flash", "doubao-seedance-2-0"):
        with pytest.raises(ValueError, match="仅支持 Seedance 2.5 旗舰版"):
            prov.build_create_kwargs(
                VideoGenerationRequest(
                    model_id=bad_mid,
                    prompt="",
                    draft_task_id="cgt-draft-bad",
                    resolution="1080p",
                )
            )

    # 1e. Pure T2V web_search tool emitted ONLY when no refs/frames exist
    kw_ws_t2v = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="2026最新高铁外观航拍",
            web_search=True,
            params={"service_tier": "default", "camera_fixed": False, "seed": 42, "frames": 120, "prompt_extend": True},
        )
    )
    assert kw_ws_t2v["tools"] == [{"type": "web_search"}]
    assert kw_ws_t2v["service_tier"] == "default"
    assert "camera_fixed" not in kw_ws_t2v
    assert "seed" not in kw_ws_t2v
    assert "frames" not in kw_ws_t2v
    assert "prompt_extend" not in kw_ws_t2v

    kw_ws_with_ref = prov.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="带参考图视频",
            reference_image_urls=["https://cdn.example.com/r.png"],
            web_search=True,
        )
    )
    assert "tools" not in kw_ws_with_ref

    # 1f. Async poll failure error translation + Step 1 draft mime is video/mp4
    class _FakeTasksAPI:
        def __init__(self, status: str, err: Any = None, content: Any = None) -> None:
            self._status = status
            self._err = err
            self._content = content

        async def create(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(id="cgt-poll-test")

        async def get(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                id="cgt-poll-test",
                status=self._status,
                error=self._err,
                content=self._content,
                model_dump=lambda: {"id": "cgt-poll-test", "usage": {"video_duration": 8}},
            )

    prov._ark = SimpleNamespace(
        content_generation=SimpleNamespace(
            tasks=_FakeTasksAPI(
                status="failed",
                err={
                    "code": "InputImageSensitiveContentDetected.PrivacyInformation",
                    "message": "may contain real person",
                },
            )
        )
    )
    with pytest.raises(RuntimeError, match="真人肖像合规拒审"):
        await prov.generate_video(
            VideoGenerationRequest(model_id="doubao-seedance-2-5-260628", prompt="测试"),
            poll_interval_seconds=0.001,
        )

    prov._ark = SimpleNamespace(
        content_generation=SimpleNamespace(
            tasks=_FakeTasksAPI(
                status="succeeded",
                content=SimpleNamespace(video_url="https://cdn.example.com/draft.mp4", last_frame_url=None),
            )
        )
    )
    draft_res = await prov.generate_video(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="样片",
            output_format="mov",
            draft=True,
        ),
        poll_interval_seconds=0.001,
    )
    assert draft_res.mime_type == "video/mp4"


# ---------------------------------------------------------------------------
# 2. translate_volcengine_error catalog & 401 ordering
# ---------------------------------------------------------------------------


def test_translate_volcengine_error_catalog_and_401_ordering() -> None:
    cases: list[tuple[str, str]] = [
        ("InputImageSensitiveContentDetected.PrivacyInformation: may contain real person", "真人肖像"),
        ("InvalidParameter.TaskTypeConstraint: edit requires adaptive", "TaskTypeConstraint"),
        ("InvalidParameter.TaskTypeMismatch: missing trigger verb", "TaskTypeMismatch"),
        ("SpeechContentNotSpecifiedByPrompt: speech content to be synthesized is not fully specified", "台词"),
        ("OutputImageSensitiveContentDetected.DeepFake: counterfeit documents or credentials", "DeepFake"),
        ("InputImageSensitiveContentDetected.PolicyViolation: copyrighted IP", "输入图片触发火山方舟版权/IP"),
        ("OutputVideoSensitiveContentDetected.PolicyViolation: brand", "生成视频触发火山方舟版权/IP"),
        ("InvalidParameter.UnsupportedParameter: service_tier=flex not supported", "service_tier=flex"),
        ("InvalidParameter.UnsupportedParameter: unknown key", "UnsupportedParameter"),
        ("InvalidParameter.TosURLInvalid: tos uri invalid", "TosURLInvalid"),
        ("OperationDenied.ArkAccessRoleNotFound: role missing", "ArkAccessRoleNotFound"),
        ("429 ModelAccountConcurrentRequestsLimitExceeded on 4k", "并发请求数"),
        ("heic: decode failed on input image", "heic: decode failed"),
    ]
    for raw_err, expected_sub in cases:
        tr = translate_volcengine_error(raw_err, model_id="doubao-seedance-2-5-260628")
        assert tr is not None, f"Expected translation for {raw_err}"
        assert expected_sub in str(tr), f"{expected_sub!r} not in {str(tr)!r}"

    # P1-5: `-401-` inside a request ID MUST NOT shadow QuotaExceeded / SetLimitExceeded / DoubaoSearchFreeQuotaExceeded
    q_err = translate_volcengine_error("Error QuotaExceeded request_id=req-401-abc")
    assert q_err is not None and "余额或免费额度不足" in str(q_err)

    s_err = translate_volcengine_error("429 SetLimitExceeded req-401-xyz")
    assert s_err is not None and "SetLimitExceeded" in str(s_err)

    ws_err = translate_volcengine_error("DoubaoSearchFreeQuotaExceeded req-401-search")
    assert ws_err is not None and "web_search" in str(ws_err)

    # Unrelated error with `-401-` request ID must return None (not false 401)
    assert translate_volcengine_error("BadRequest req-401-abc invalid field") is None

    # Genuine 401 errors still translate to auth error
    for auth_raw in (
        "HTTP 401 Unauthorized",
        "Error code: 401 - AuthenticationError",
        "status_code=401 InvalidApiKey",
    ):
        a_err = translate_volcengine_error(auth_raw)
        assert a_err is not None and "401" in str(a_err)


# ---------------------------------------------------------------------------
# 3. VolcengineAudioProvider URI scheme & TOS allowlist/blocklist
# ---------------------------------------------------------------------------


def test_volcengine_audio_provider_uri_schemes_and_tos_rules() -> None:
    prov = VolcengineAudioProvider(Settings(volcengine_ark_api_key="ark-test-key"))

    # tos:// ACCEPTED on video_url (TV2A & dubbing) and custom_subtitle.url
    p_tv2a = prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="旁白：“出发吧！”",
            reference_video_url="tos://my-bucket/clips/scene01.mp4",
            reference_audio_urls=["file://file-v-1001", "speaker://zh_female_vv_uranus_bigtts"],
            voice_id="zh_male_chunhou_mars_bigtts",
        )
    )
    roles_and_urls = [
        (c.get("role"), (c.get("video_url") or c.get("audio_url") or {}).get("url")) for c in p_tv2a["content"][1:]
    ]
    assert roles_and_urls == [
        ("reference_video", "tos://my-bucket/clips/scene01.mp4"),
        ("reference_audio", "file://file-v-1001"),
        ("reference_audio", "speaker://zh_female_vv_uranus_bigtts"),
        ("reference_audio", "speaker://zh_male_chunhou_mars_bigtts"),
    ]

    p_dub = prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="",
            audio_task_type="dubbing",
            reference_video_url="tos://my-bucket/clips/source.mp4",
            dubbing_config={
                "target_language": "en",
                "custom_subtitle": {"format": "srt", "url": "tos://my-bucket/subs/en.srt"},
            },
        )
    )
    assert p_dub["content"][0]["video_url"]["url"] == "tos://my-bucket/clips/source.mp4"
    assert p_dub["dubbing_config"]["custom_subtitle"]["url"] == "tos://my-bucket/subs/en.srt"

    # tos:// REJECTED on audio_url, voice_id, and image_url
    with pytest.raises(ValueError, match="tos://"):
        prov.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="“台词”",
                reference_audio_urls=["tos://my-bucket/ref.wav"],
            )
        )
    with pytest.raises(ValueError, match="tos://"):
        prov.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="“台词”",
                voice_id="tos://my-bucket/voice.wav",
            )
        )
    with pytest.raises(ValueError, match="tos://"):
        prov.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="“台词”",
                reference_image_url="tos://my-bucket/frame.png",
            )
        )


# ---------------------------------------------------------------------------
# 4. Pricing: 4s..30s / -1 / "auto" / "adaptive", Flagship/Flash/2.0, draft_task_id
# ---------------------------------------------------------------------------


def test_pricing_seedance_durations_resolutions_draft_and_auto_adaptive() -> None:
    flag = "volcengine:doubao-seedance-2-5-260628"
    flash = "volcengine:doubao-seedance-2-5-flash"
    s20 = "volcengine:doubao-seedance-2-0"

    # Exact baseline preservation: 5s 720p = 2.5 (Flagship) / 1.5 (Flash)
    assert estimate_generation_cost_cny("video", flag, {"duration": 5, "resolution": "720p"}) == (2.5, False)
    assert estimate_generation_cost_cny("video", flash, {"duration": 5, "resolution": "720p"}) == (1.5, False)

    # Linear duration ladder
    assert estimate_generation_cost_cny("video", flag, {"duration": 4, "resolution": "720p"}) == (2.0, False)
    assert estimate_generation_cost_cny("video", flag, {"duration": 8, "resolution": "720p"}) == (3.84, False)
    assert estimate_generation_cost_cny("video", flag, {"duration": 10, "resolution": "720p"}) == (4.8, False)
    assert estimate_generation_cost_cny("video", flag, {"duration": 15, "resolution": "720p"}) == (7.2, False)
    assert estimate_generation_cost_cny("video", flag, {"duration": 30, "resolution": "720p"}) == (14.4, False)

    # Seedance 2.0 caps duration at 15s
    assert estimate_generation_cost_cny("video", s20, {"duration": 30, "resolution": "720p"}) == (7.2, False)

    # Adaptive durations: -1, "auto", "adaptive" (case-insensitive) -> 10s
    for auto_tok in (-1, "-1", "auto", "AUTO", "adaptive", "Adaptive"):
        assert estimate_generation_cost_cny("video", flag, {"duration": auto_tok, "resolution": "720p"}) == (4.8, False)
        assert estimate_generation_cost_cny("video", flash, {"duration": auto_tok, "resolution": "720p"}) == (
            3.0,
            False,
        )

    # Resolutions: 480p / 1080p / 4k
    assert estimate_generation_cost_cny("video", flag, {"duration": 5, "resolution": "480p"}) == (1.0, False)
    assert estimate_generation_cost_cny("video", flag, {"duration": 5, "resolution": "1080p"}) == (3.125, False)
    assert estimate_generation_cost_cny("video", flag, {"duration": 5, "resolution": "4k"}) == (5.0, False)
    # Flash does not apply 1080p/4k multipliers (max 720p)
    assert estimate_generation_cost_cny("video", flash, {"duration": 5, "resolution": "4k"}) == (1.5, False)

    # draft_task_id upscale overrides is_draft=True and 480p/720p -> 1080p
    assert estimate_generation_cost_cny(
        "video", flag, {"duration": 5, "resolution": "480p", "is_draft": True, "draft_task_id": "cgt-draft-1"}
    ) == (3.125, False)
    assert estimate_generation_cost_cny(
        "video", flag, {"duration": 5, "resolution": "4k", "draft_task_id": "cgt-draft-1"}
    ) == (5.0, False)


# ---------------------------------------------------------------------------
# 5. connection_validator, serializers, /approve API, generation_tools P0-4
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_validator_serializers_approve_api_and_generation_tools_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 5a. Seedance 2.0 omni-reference limits (9/3/3, no pure-audio without visual ref)
    v20 = _make_node("v20", "video", "视频2.0", model="volcengine:doubao-seedance-2-0")
    aud1 = _make_node("a1", "audio", "音频1")
    res_pure_aud = validate_agent_connection(source=aud1, target=v20, all_nodes=[v20, aud1], all_edges=[])
    assert not res_pure_aud.ok and "纯音频" in (res_pure_aud.reason or "")

    imgs9 = [_make_node(f"i{k}", "image", f"图{k}") for k in range(10)]
    edges9 = [_make_edge(f"e{k}", f"i{k}", "v20", slot="reference") for k in range(9)]
    res_10th_20 = validate_agent_connection(
        source=imgs9[9], target=v20, all_nodes=[v20, *imgs9], all_edges=edges9, requested_slot="reference"
    )
    assert not res_10th_20.ok and "9" in (res_10th_20.reason or "")

    # Seedance 2.5 Flash allows 10 images, blocks 11th
    vflash = _make_node("vf", "video", "Flash视频", model="volcengine:doubao-seedance-2-5-flash")
    imgs11 = [_make_node(f"fi{k}", "image", f"图{k}") for k in range(11)]
    edges10_f = [_make_edge(f"fe{k}", f"fi{k}", "vf", slot="reference") for k in range(10)]
    assert not validate_agent_connection(
        source=imgs11[10], target=vflash, all_nodes=[vflash, *imgs11], all_edges=edges10_f, requested_slot="reference"
    ).ok

    # Seedance 2.5 Flagship allows 11th image (up to 30)
    v25 = _make_node("v25", "video", "旗舰视频", model="volcengine:doubao-seedance-2-5-260628")
    edges10_25 = [_make_edge(f"p25e{k}", f"fi{k}", "v25", slot="reference") for k in range(10)]
    assert validate_agent_connection(
        source=imgs11[10], target=v25, all_nodes=[v25, *imgs11], all_edges=edges10_25, requested_slot="reference"
    ).ok

    # video -> audio 1.0 returns upgrade + target_params_patch={"purpose": "voice", "audio_task_type": "generate"}
    aud10 = _make_node("a10", "audio", "音乐", model="volcengine:seed-audio-1.0", params={"purpose": "music"})
    res_v2a = validate_agent_connection(source=v25, target=aud10, all_nodes=[v25, aud10], all_edges=[])
    assert res_v2a.ok
    assert res_v2a.upgrade_target_model == SEED_AUDIO_1_5_UPGRADE_MODEL
    assert res_v2a.target_params_patch == {"purpose": "voice", "audio_task_type": "generate"}

    # 5b. can_downgrade_video_model & enforce_economy_tier_model_guard
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", ref_image_count=11)[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", ref_video_count=6)[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", ref_audio_count=6)[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", params={"resolution": "1080p"})[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", params={"resolution": "4k"})[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", params={"is_draft": True})[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", params={"draft_task_id": "cgt-1"})[0]
    assert can_downgrade_video_model(
        "volcengine:doubao-seedance-2-5-flash", ref_image_count=10, params={"resolution": "720p"}
    )[0]
    assert enforce_economy_tier_model_guard(
        "video",
        "volcengine:doubao-seedance-2-5-260628",
        media_tier="economy",
        ref_video_count=6,
    ) == ("volcengine:doubao-seedance-2-5-260628", False)
    assert enforce_economy_tier_model_guard(
        "video",
        "volcengine:doubao-seedance-2-5-260628",
        media_tier="economy",
        ref_audio_count=6,
    ) == ("volcengine:doubao-seedance-2-5-260628", False)

    # Explicit Seed Audio 1.5 is respected even for pure BGM (1.5 now supports pure instrumental BGM/SFX);
    # when user does NOT name 1.5 and both keys are enabled, <=120s pure BGM still defaults to 1.0 for cost saving!
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="用 Seed Audio 1.5 做旁白配音，再配一段纯背景音乐",
            title="深夜咖啡馆背景音乐",
            prompt="温暖慵懒的爵士钢琴纯音乐氛围配乐",
            params={"purpose": "music"},
            ark_enabled=True,
            speech_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="做旁白配音，再配一段纯背景音乐",
            title="深夜咖啡馆背景音乐",
            prompt="温暖慵懒的爵士钢琴纯音乐氛围配乐",
            params={"purpose": "music"},
            ark_enabled=True,
            speech_enabled=True,
        )
        == "volcengine:seed-audio-1.0"
    )

    # 5c. HTTP /approve API + generation_tools P0-4 ref-count & stale draft_task_id guard
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approve_p04.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _noop_persist(*_a: Any, **_kw: Any) -> None:
        return None

    class _FakeArq:
        async def enqueue_job(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(job_id="job-1")

    async def _fake_arq_pool() -> _FakeArq:
        return _FakeArq()

    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _noop_pub)
    monkeypatch.setattr("app.agents.tools.common._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _fake_arq_pool)
    monkeypatch.setattr("app.orchestration.lease._persist_run_state", _noop_persist)
    app.dependency_overrides[get_db] = _override_get_db

    try:
        storage = _make_storage(tmp_path)
        reg_models = ModelRegistry(Settings(deepseek_api_key="sk-ds-test", volcengine_ark_api_key="ark-key-test"))
        async with maker() as db:
            user = User(
                id="usr_p04",
                email="p04@lumen.test",
                username="p04_user",
                nickname="P04用户",
                password_hash=hash_password("Pass12345!"),
            )
            apply_user_credentials_patch(
                user,
                {"deepseek_api_key": "sk-ds-test", "volcengine_ark_api_key": "ark-key-test"},
            )
            cvs = Canvas(id="cvs_p04", user_id="usr_p04", title="P0-4测试")
            run = AgentRun(
                id="run_p04",
                canvas_id="cvs_p04",
                goal="多图参考视频",
                status="running",
                state={"run_config": {"requester_user_id": "usr_p04"}},
            )
            db.add_all([user, cvs, run])
            # 11 reference images connected to v_many -> economy guard MUST NOT downgrade to Flash!
            img_nodes = [
                CanvasNode(
                    id=f"img_p04_{k}",
                    canvas_id="cvs_p04",
                    node_type="image",
                    title=f"参考图{k}",
                    status="done",
                    output={"url": f"https://cdn.example.com/i{k}.png"},
                )
                for k in range(11)
            ]
            # Seed stale draft_task_id in node.config["params"] to test P0-3 stripping in generation_tools!
            v_many = CanvasNode(
                id="vid_p04_many",
                canvas_id="cvs_p04",
                node_type="video",
                title="11图旗舰视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "prompt": "多主体转场",
                    "params": {"resolution": "720p", "draft_task_id": "cgt-stale-should-strip"},
                },
            )
            v_ok = CanvasNode(
                id="vid_p04_ok",
                canvas_id="cvs_p04",
                node_type="video",
                title="普通视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "prompt": "普通镜头",
                    "params": {"resolution": "720p"},
                },
            )
            db.add_all([*img_nodes, v_many, v_ok])
            for k in range(11):
                db.add(
                    CanvasEdge(
                        id=f"edg_p04_{k}",
                        canvas_id="cvs_p04",
                        source_node_id=f"img_p04_{k}",
                        target_node_id="vid_p04_many",
                        edge_meta={"slot": "reference"},
                    )
                )
            await db.commit()

            aliases = AliasRegistry([*img_nodes, v_many, v_ok])
            deps = AgentDeps(
                canvas_id="cvs_p04",
                db=db,
                models=reg_models,
                storage=storage,
                run_id="run_p04",
                requester_user_id="usr_p04",
                generation_mode="smart",
                media_tier="economy",
                aliases=aliases,
                cost=RunCostTracker(budget_cny=50.0),
            )
            gen_msg = await generate(
                _dummy_ctx(deps),
                items=[
                    {"target": aliases.alias_of("vid_p04_many"), "prompt": "11图参考视频"},
                    {"target": aliases.alias_of("vid_p04_ok"), "prompt": "普通镜头"},
                ],
            )
            assert "等待用户审批" in gen_msg
            t_many_id, t_ok_id = deps.waiting_approval_task_ids[0], deps.waiting_approval_task_ids[1]
            v_many_refreshed = await db.get(CanvasNode, "vid_p04_many")
            v_ok_refreshed = await db.get(CanvasNode, "vid_p04_ok")
            t_many_row = await db.get(TaskItem, t_many_id)
            assert v_many_refreshed is not None and v_ok_refreshed is not None and t_many_row is not None
            # P0-4: 11 connected reference images kept Flagship even under economy tier!
            assert v_many_refreshed.config["model"] == "volcengine:doubao-seedance-2-5-260628"
            # While v_ok (0 refs) was downshifted to Flash under economy tier!
            assert v_ok_refreshed.config["model"] == "volcengine:doubao-seedance-2-5-flash"
            # P0-3: stale draft_task_id was stripped from both task payload & DB node config!
            assert "draft_task_id" not in (t_many_row.result_payload.get("params") or {})
            assert "draft_task_id" not in (v_many_refreshed.config.get("params") or {})

            run.status = "waiting_approval"
            run.state = {
                "run_config": {"requester_user_id": "usr_p04"},
                "waiting_approval_task_ids": [t_many_id, t_ok_id],
                "cost": deps.cost.to_dict(),
            }
            flag_modified(run, "state")
            await db.commit()

        token = create_access_token("usr_p04")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Attempting to downgrade the 11-ref video node to Flash via /approve -> HTTP 400!
            bad_resp = await client.post(
                "/api/v1/canvases/cvs_p04/runs/run_p04/approve",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "approved_task_ids": [t_many_id, t_ok_id],
                    "task_models": {t_many_id: "volcengine:doubao-seedance-2-5-flash"},
                },
            )
            assert bad_resp.status_code == 400
            assert "10 图" in bad_resp.json()["detail"]

            # Keeping Flagship on t_many and Flash on t_ok -> HTTP 200!
            ok_resp = await client.post(
                "/api/v1/canvases/cvs_p04/runs/run_p04/approve",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "approved_task_ids": [t_many_id, t_ok_id],
                    "task_models": {t_ok_id: "volcengine:doubao-seedance-2-5-flash"},
                },
            )
            assert ok_resp.status_code == 200
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. character_cards, compute_node_input_ref_mapping, context.py, Canvas.edges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_character_cards_ref_mapping_context_blackboard_and_edge_ordering(
    tmp_path: Path,
) -> None:
    # 6a. ark_asset_id normalization & blackboard hiding
    assert normalize_ark_asset_id("asset-20260601-abc") == "asset://asset-20260601-abc"
    assert normalize_ark_asset_id("asset://asset-20260601-abc") == "asset://asset-20260601-abc"
    assert normalize_ark_asset_id("https://example.com/not-asset.png") is None

    bb_cards = render_character_cards_blackboard(
        [
            {
                "id": "chr_1",
                "name": "林小鱼",
                "role_tag": "主角",
                "description": "短发少女，测试勿泄露 asset://asset-999999 和 asset-20260101-xyz",
                "ark_asset_id": "asset-20260101-xyz",
                "reference_image_urls": ["https://cdn.example.com/lin.png"],
                "voice_id": "zh_female_warm",
            }
        ]
    )
    assert "[已绑方舟AssetID]" in bb_cards
    assert "asset://asset-999999" not in bb_cards
    assert "asset-20260101-xyz" not in bb_cards

    # 6b. order_by_appearance=True
    cards_pair = [
        {"id": "c_a", "name": "角色1", "reference_image_urls": ["https://cdn.example.com/c1.png"]},
        {"id": "c_b", "name": "角色10", "reference_image_urls": ["https://cdn.example.com/c10.png"]},
    ]
    matched_ord = match_character_cards_in_prompt(
        "@角色10 先出场，接着 @角色1 回头微笑", cards_pair, order_by_appearance=True
    )
    assert [c["name"] for c in matched_ord] == ["角色10", "角色1"]

    # 6c. Deterministic in-place @ substitution safety (@角色1 vs @角色10)
    subbed = _substitute_at_tokens_in_place(
        "@角色10 与 @角色1 对话",
        {"角色1": "@图片1", "角色10": "@图片2"},
        preserve_tokens=["角色1", "角色10"],
    )
    assert subbed == "@图片2 与 @图片1 对话"

    # 6d. P1-1 compute_node_input_ref_mapping parity (video & audio)
    e_img = _make_node("n_eimg", "image", "场景图", output={"url": "https://cdn.example.com/edge1.png"})
    e_vid = _make_node("n_evid", "video", "原视频", output={"url": "https://cdn.example.com/v1.mp4"})
    e_aud = _make_node("n_eaud", "audio", "边音频", output={"url": "https://cdn.example.com/ea1.wav"})

    v_25 = _make_node(
        "n_v25",
        "video",
        "2.5视频",
        model="volcengine:doubao-seedance-2-5-260628",
        params={
            "reference_images": ["https://cdn.example.com/param_img.png"],
            "reference_videos": ["https://cdn.example.com/param_vid.mp4"],
            "reference_audios": ["https://cdn.example.com/param_aud.wav"],
        },
    )
    card_multi = {
        "name": "林小鱼",
        "reference_image_urls": [
            "https://cdn.example.com/edge1.png",  # duplicates e_img -> deduped!
            "https://cdn.example.com/lin_side.png",  # second ref URL MUST be emitted!
        ],
    }
    card_ark_and_url = {
        "name": "沈墨",
        "ark_asset_id": "asset://asset-20260101-shen",
        "reference_image_urls": ["https://cdn.example.com/edge1.png"],  # Seedance uses ark_asset_id, NOT edge1.png!
    }
    card_ark_only = {
        "name": "虚拟锚点",
        "ark_asset_id": "asset://asset-20260101-virt",
        "reference_image_urls": [],
    }
    map_25 = compute_node_input_ref_mapping(
        v_25,
        [
            _make_edge("e1", "n_eimg", "n_v25", slot="reference"),
            _make_edge("e2", "n_evid", "n_v25", slot="video_ref"),
            _make_edge("e3", "n_eaud", "n_v25", slot="audio_drive"),
        ],
        {"n_eimg": e_img, "n_evid": e_vid, "n_eaud": e_aud},
        matched_cards=[card_multi, card_ark_and_url, card_ark_only],
    )
    # Explicit params prepended BEFORE edge refs; non-ark card emits 2nd URL (dedups 1st); ark cards use ark_id!
    assert map_25["images"] == [
        "param_img.png",
        "场景图",
        "林小鱼(角色卡)",
        "沈墨(角色卡)",
        "虚拟锚点(角色卡)",
    ]
    assert map_25["videos"] == ["param_vid.mp4", "原视频"]
    assert map_25["audios"] == ["param_aud.wav", "边音频"]
    assert all("asset://" not in s for s in map_25["images"])

    # HappyWan filters out ark_asset_id-only card and uses live URLs for mixed card
    v_hw = _make_node("n_vhw", "video", "百炼视频", model="dashscope:happywan")
    map_hw = compute_node_input_ref_mapping(
        v_hw,
        [_make_edge("ehw1", "n_eimg", "n_vhw", slot="reference")],
        {"n_eimg": e_img},
        matched_cards=[card_ark_and_url, card_ark_only],
    )
    # card_ark_and_url's live URL duplicates e_img -> deduped; card_ark_only has no live URL -> filtered!
    assert map_hw["images"] == ["场景图"]

    # Seedance 2.0 edit/extend preserves @视频N in mapping (P0-B1: only "参考 @视频1" is forbidden)
    v_20_edit = _make_node(
        "n_v20e",
        "video",
        "2.0编辑",
        model="volcengine:doubao-seedance-2-0",
        params={"video_mode": "edit"},
    )
    map_20_edit = compute_node_input_ref_mapping(
        v_20_edit,
        [_make_edge("e20", "n_evid", "n_v20e", slot="video_ref")],
        {"n_evid": e_vid},
    )
    assert map_20_edit["videos"] == ["原视频"]

    # Audio 1.5 order parity: params.reference_audios -> edges -> non-voice_id cards -> params.voice_id LAST!
    a_15 = _make_node(
        "n_a15",
        "audio",
        "1.5配音",
        model="volcengine:doubao-seed-audio-1-5-261128",
        params={
            "reference_audios": ["https://cdn.example.com/pa.wav"],
            "voice_id": "zh_male_narration",
        },
    )
    map_a15 = compute_node_input_ref_mapping(
        a_15,
        [_make_edge("ea1", "n_eaud", "n_a15")],
        {"n_eaud": e_aud},
        matched_cards=[
            {"name": "女主", "voice_id": "zh_female_warm"},
            {"name": "男主", "voice_id": "zh_male_narration"},
        ],
    )
    assert map_a15["audios"] == ["pa.wav", "边音频", "女主(音色)", "男主(音色)"]

    # 6e. context.py renders 输入映射 when refs come from character cards or params.reference_* (no media edges!)
    # AND Canvas.edges deterministic order_by + EdgeRead.created_at!
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ctx_edges.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            cvs = Canvas(
                id="cvs_ctx",
                title="黑板测试",
                settings={
                    "character_cards": [
                        {
                            "id": "chr_lin",
                            "name": "林小鱼",
                            "reference_image_urls": ["https://cdn.example.com/lin.png"],
                        }
                    ]
                },
            )
            n_vid_card = CanvasNode(
                id="nod_vc",
                canvas_id="cvs_ctx",
                node_type="video",
                title="纯角色卡视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "prompt": "@林小鱼 在霓虹雨夜慢走",
                    "params": {"reference_images": ["https://cdn.example.com/bg.png"]},
                },
            )
            n_src_a = CanvasNode(id="nod_sa", canvas_id="cvs_ctx", node_type="image", title="图A")
            n_src_b = CanvasNode(id="nod_sb", canvas_id="cvs_ctx", node_type="image", title="图B")
            n_dst = CanvasNode(id="nod_dst", canvas_id="cvs_ctx", node_type="video", title="目标")
            t0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
            t1 = t0 + timedelta(seconds=10)
            # Insert later edge first, earlier edge second -> Canvas.edges relationship must order by (created_at, id)!
            e_late = CanvasEdge(
                id="edg_a_late",
                canvas_id="cvs_ctx",
                source_node_id="nod_sb",
                target_node_id="nod_dst",
                created_at=t1,
                updated_at=t1,
            )
            e_early = CanvasEdge(
                id="edg_z_early",
                canvas_id="cvs_ctx",
                source_node_id="nod_sa",
                target_node_id="nod_dst",
                created_at=t0,
                updated_at=t0,
            )
            db.add_all([cvs, n_vid_card, n_src_a, n_src_b, n_dst, e_late, e_early])
            await db.commit()

            loaded_cvs = await db.scalar(
                select(Canvas).where(Canvas.id == "cvs_ctx").options(selectinload(Canvas.edges))
            )
            assert loaded_cvs is not None
            assert [e.id for e in loaded_cvs.edges] == ["edg_z_early", "edg_a_late"]
            e_schema = EdgeRead.model_validate(loaded_cvs.edges[0])
            assert e_schema.created_at is not None

            bb_txt, _, _ = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=loaded_cvs,
                canvas_id="cvs_ctx",
                thread_id=None,
                selected_node_ids=["nod_vc"],
                focus_text="",
                character_cards=list((loaded_cvs.settings or {}).get("character_cards") or []),
            )
            assert "输入映射: @图片1=bg.png, @图片2=林小鱼(角色卡)" in bb_txt
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 7. direct_runner: ark isolation, @ sub, upstream_text isolation, budgets,
#    draft_task_id cleanup, Flash/2.0 metadata, P1-3 frame fallback, TI2A, SRT, stems
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_runner_ark_isolation_substitution_budgets_draft_and_audio_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "lock-tok"

    async def _fake_release(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_release)

    # 7a. Local Base64 cumulative payload budget (distinct URIs accumulate; duplicates dedup)
    big_b64_a = "data:image/png;base64," + base64.b64encode(b"a" * 1024).decode("ascii")
    big_b64_b = "data:image/png;base64," + base64.b64encode(b"b" * 1024).decode("ascii")
    budget = _InlinePayloadBudget(limit_bytes=1500)
    budget.consume_data_uri(big_b64_a)
    budget.consume_data_uri(big_b64_a)  # duplicate URI is deduped
    with pytest.raises(RuntimeError, match="体积"):
        budget.consume_data_uri(big_b64_b)
    with pytest.raises(RuntimeError, match="体积"):
        _enforce_inline_payload_budget([big_b64_a, big_b64_b], limit_bytes=1500)

    # 7b. Seed Audio 1.5 SRT quoted-dialogue fallback
    srt_md = _build_subtitle_markdown(
        "[整体要求] 温柔叙述。[0.0s:2.0s] 旁白低声说道：“夜幕降临了。” [2.0s:4.0s] 女主回应：“我们出发吧！”",
        total_duration=4.0,
        strip_stage_directions=True,
    )
    assert "夜幕降临了" in srt_md
    assert "我们出发吧" in srt_md
    assert "[整体要求]" not in srt_md
    assert "旁白低声说道" not in srt_md

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dr_upgrades.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = _make_storage(tmp_path)

    captured_video_reqs: list[VideoGenerationRequest] = []
    captured_audio_reqs: list[AudioGenerationRequest] = []
    captured_text_reqs: list[TextGenerationRequest] = []

    class _FakeVideoProv:
        def __init__(self, name: str, meta: dict[str, Any] | None = None) -> None:
            self.provider_name = name
            self._meta = dict(meta or {})

        async def generate_video(
            self, req: VideoGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            captured_video_reqs.append(req)
            return MediaGenerationResult(
                provider=self.provider_name,
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                vendor_task_id="cgt-mock-vid",
                metadata=dict(self._meta),
            )

    class _FakeAudioProv:
        def __init__(self, extra_audios: list[dict[str, Any]] | None = None) -> None:
            self.provider_name = "volcengine"
            self._extra_audios = list(extra_audios or [])

        async def generate_audio(
            self, req: AudioGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            captured_audio_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
                b"\x44\xac\x00\x00\x88X\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00",
                mime_type="audio/wav",
                metadata={"duration": 3.0, "extra_audios": list(self._extra_audios)},
            )

    class _FakeTextProv:
        provider_name = "volcengine"

        async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
            captured_text_reqs.append(req)
            return TextGenerationResult(provider="volcengine", model_id=req.model_id, text="ok")

    try:
        async with maker() as db:
            user = User(
                id="usr_dr",
                email="dr@lumen.test",
                username="dr_user",
                nickname="DR用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(
                id="cvs_dr",
                user_id="usr_dr",
                title="DirectRunner回归",
                settings={
                    "character_cards": [
                        {
                            "id": "chr_hero",
                            "name": "沈墨",
                            "ark_asset_id": "asset://asset-20260101-hero",
                            "reference_image_urls": ["https://cdn.example.com/hero_live.png"],
                            "voice_id": "zh_male_narration",
                            "description": "黑衣剑客",
                        },
                        {
                            "id": "chr_girl",
                            "name": "林小鱼",
                            "reference_image_urls": ["https://cdn.example.com/girl_live.png"],
                            "voice_id": "zh_female_warm",
                            "description": "蓝衣少女",
                        },
                    ]
                },
            )
            # Upstream image with media_caption + summary (must NOT leak into video prompt, MUST enter text prompt!)
            up_img = CanvasNode(
                id="up_img",
                canvas_id="cvs_dr",
                node_type="image",
                title="参考场景",
                status="done",
                output={
                    "url": "https://cdn.example.com/scene.png",
                    "media_caption": "SECRET_IMG_CAPTION_ONLY_FOR_TEXT",
                    "media_caption_url": "https://cdn.example.com/scene.png",
                },
                summary="SECRET_IMG_SUMMARY",
            )
            up_txt = CanvasNode(
                id="up_txt",
                canvas_id="cvs_dr",
                node_type="text",
                title="剧本",
                status="done",
                output={"text": "REAL_SCRIPT_TEXT_CONTEXT"},
            )
            up_vid_pub = CanvasNode(
                id="up_vid_pub",
                canvas_id="cvs_dr",
                node_type="video",
                title="原视频",
                status="done",
                output={
                    "url": "https://cdn.example.com/source_clip.mp4",
                    # Processed TOS thumbnail only -> P1-3 must NOT fall through to upstream_videos!
                    "thumbnail_url": "https://cdn.example.com/source_clip.mp4?x-tos-process=video/snapshot,t_1000",
                },
            )
            stored_local_vid = await storage.put_bytes(
                b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                object_key="users/usr_dr/local_clip.mp4",
                content_type="video/mp4",
            )
            up_vid_local = CanvasNode(
                id="up_vid_local",
                canvas_id="cvs_dr",
                node_type="video",
                title="本地视频",
                status="done",
                output={
                    "url": stored_local_vid.public_url,
                    "object_key": stored_local_vid.object_key,
                },
            )
            up_aud = CanvasNode(
                id="up_aud",
                canvas_id="cvs_dr",
                node_type="audio",
                title="参考原声",
                status="done",
                output={"url": "https://cdn.example.com/voice_ref.wav"},
            )
            db.add_all([user, cvs, up_img, up_txt, up_vid_pub, up_vid_local, up_aud])
            await db.commit()

            # P1-3: video -> video edge with slot="first_frame" and no clean last_frame_url
            v_p13 = CanvasNode(id="v_p13", canvas_id="cvs_dr", node_type="video", title="首帧衔接")
            db.add_all(
                [
                    v_p13,
                    CanvasEdge(
                        id="edg_p13",
                        canvas_id="cvs_dr",
                        source_node_id="up_vid_pub",
                        target_node_id="v_p13",
                        edge_meta={"slot": "first_frame"},
                    ),
                ]
            )
            await db.commit()
            sctx = await _collect_slotted_upstream_context(
                db,
                "cvs_dr",
                "v_p13",
                storage=storage,
                requester_user_id="usr_dr",
                allow_video_base64=False,
            )
            assert sctx.upstream_videos == []
            assert sctx.raw_upstream_video_urls == []
            assert len(sctx.dropped_media_refs) == 1
            assert "last_frame_url" in sctx.dropped_media_refs[0][0]

            # Build fake registry with Ark & DashScope keys enabled
            settings_all = Settings(
                volcengine_ark_api_key="ark-k",
                volcengine_speech_api_key="sp-k",
                dashscope_api_key="ds-k",
                dashscope_base_url="https://dashscope.aliyuncs.com/api/v1",
            )
            models = ModelRegistry(settings_all)
            volc_vid_prov = _FakeVideoProv("volcengine", meta={"usage": {"video_duration": 12}})
            hw_vid_prov = _FakeVideoProv("dashscope")
            fake_text_prov = _FakeTextProv()
            monkeypatch.setattr(
                models,
                "resolve_video",
                lambda spec=None: (
                    (hw_vid_prov, (spec or "happywan").split(":")[-1])
                    if (spec or "").startswith("dashscope:")
                    else (volc_vid_prov, (spec or "doubao-seedance-2-5-260628").split(":")[-1])
                ),
            )
            monkeypatch.setattr(models, "resolve_llm", lambda spec=None: (fake_text_prov, "doubao-seed-2-1-pro"))

            # 7c. Seedance 2.5 gets ark_asset_id, substitutes @沈墨/@参考场景/@原视频, isolates upstream_text!
            v_s25 = CanvasNode(id="v_s25", canvas_id="cvs_dr", node_type="video", title="2.5生成")
            db.add_all(
                [
                    v_s25,
                    CanvasEdge(
                        id="es25_1",
                        canvas_id="cvs_dr",
                        source_node_id="up_img",
                        target_node_id="v_s25",
                        edge_meta={"slot": "reference"},
                    ),
                    CanvasEdge(id="es25_2", canvas_id="cvs_dr", source_node_id="up_txt", target_node_id="v_s25"),
                    CanvasEdge(
                        id="es25_3",
                        canvas_id="cvs_dr",
                        source_node_id="up_vid_pub",
                        target_node_id="v_s25",
                        edge_meta={"slot": "video_ref"},
                    ),
                ]
            )
            await db.commit()
            await execute_node_directly(
                db=db,
                node=v_s25,
                prompt="@沈墨 在 @参考场景 中复刻 @原视频 的运镜",
                models=models,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                requester_user_id="usr_dr",
            )
            req_s25 = captured_video_reqs[-1]
            assert "asset://asset-20260101-hero" in req_s25.reference_image_urls
            assert "https://cdn.example.com/hero_live.png" not in req_s25.reference_image_urls
            assert "沈墨（@图片2） 在 @图片1 中复刻 @视频1 的运镜" in req_s25.prompt
            assert "角色设定锚点 · 沈墨，见@图片2：黑衣剑客" in req_s25.prompt
            assert "REAL_SCRIPT_TEXT_CONTEXT" in req_s25.prompt
            assert "SECRET_IMG_CAPTION_ONLY_FOR_TEXT" not in req_s25.prompt
            assert "SECRET_IMG_SUMMARY" not in req_s25.prompt

            # Text node DOES receive upstream media_caption!
            t_nd = CanvasNode(id="t_cap", canvas_id="cvs_dr", node_type="text", title="解说")
            db.add_all(
                [t_nd, CanvasEdge(id="et1", canvas_id="cvs_dr", source_node_id="up_img", target_node_id="t_cap")]
            )
            await db.commit()
            await execute_node_directly(
                db=db,
                node=t_nd,
                prompt="总结画面",
                models=models,
                storage=storage,
                model_spec="volcengine:doubao-seed-2-1-pro",
                requester_user_id="usr_dr",
            )
            assert "SECRET_IMG_CAPTION_ONLY_FOR_TEXT" in captured_text_reqs[-1].prompt

            # HappyWan NEVER gets ark_asset_id (gets live URL instead)
            v_hw = CanvasNode(id="v_hw_iso", canvas_id="cvs_dr", node_type="video", title="百炼隔离")
            db.add(v_hw)
            await db.commit()
            await execute_node_directly(
                db=db,
                node=v_hw,
                prompt="@沈墨 走过雨巷",
                models=models,
                storage=storage,
                model_spec="dashscope:happywan",
                requester_user_id="usr_dr",
            )
            req_hw = captured_video_reqs[-1]
            assert req_hw.reference_image_urls == ["https://cdn.example.com/hero_live.png"]
            assert all(not u.startswith("asset://") for u in req_hw.reference_image_urls)

            # Seedance 2.0 edit substitutes @原视频 -> @视频1 AND persists is_draft=False (P0-B1)!
            v_20 = CanvasNode(id="v_20_ed", canvas_id="cvs_dr", node_type="video", title="2.0编辑")
            db.add_all(
                [
                    v_20,
                    CanvasEdge(
                        id="e20_ed",
                        canvas_id="cvs_dr",
                        source_node_id="up_vid_pub",
                        target_node_id="v_20_ed",
                        edge_meta={"slot": "video_ref"},
                    ),
                ]
            )
            await db.commit()
            out_20 = await execute_node_directly(
                db=db,
                node=v_20,
                prompt="严格编辑 @原视频 的背景灯光",
                models=models,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-0",
                params={"video_mode": "edit", "is_draft": True},
                requester_user_id="usr_dr",
            )
            assert "@视频1" in captured_video_reqs[-1].prompt
            assert "@原视频" not in captured_video_reqs[-1].prompt
            assert out_20["is_draft"] is False

            # Seedance 2.5 Flash clamps persisted resolution 1080p -> 720p and is_draft=False!
            v_fl = CanvasNode(id="v_fl_meta", canvas_id="cvs_dr", node_type="video", title="Flash元数据")
            db.add(v_fl)
            await db.commit()
            out_fl = await execute_node_directly(
                db=db,
                node=v_fl,
                prompt="海边日出",
                models=models,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-flash",
                params={"resolution": "1080p"},
                requester_user_id="usr_dr",
            )
            assert out_fl["resolution"] == "720p"
            assert out_fl["is_draft"] is False

            # Seedance video allow_base64=False rejects local video cleanly!
            v_loc = CanvasNode(id="v_loc_rej", canvas_id="cvs_dr", node_type="video", title="本地视频拒审")
            db.add_all(
                [
                    v_loc,
                    CanvasEdge(
                        id="eloc",
                        canvas_id="cvs_dr",
                        source_node_id="up_vid_local",
                        target_node_id="v_loc_rej",
                        edge_meta={"slot": "video_ref"},
                    ),
                ]
            )
            await db.commit()
            with pytest.raises(ValueError, match="公网"):
                await execute_node_directly(
                    db=db,
                    node=v_loc,
                    prompt="参考本地视频",
                    models=models,
                    storage=storage,
                    model_spec="volcengine:doubao-seedance-2-5-260628",
                    requester_user_id="usr_dr",
                )

            # P0-3 & P1-2: draft_task_id one-shot stripped from DB config, HappyWan raises ValueError,
            # Flagship reads actual usage.video_duration (12s) and promotes 720p -> 1080p!
            v_up = CanvasNode(id="v_upscale", canvas_id="cvs_dr", node_type="video", title="样片升清")
            db.add(v_up)
            await db.commit()
            with pytest.raises(ValueError, match="HappyWan 不支持"):
                await execute_node_directly(
                    db=db,
                    node=v_up,
                    prompt="",
                    models=models,
                    storage=storage,
                    model_spec="dashscope:happywan",
                    params={"draft_task_id": "cgt-draft-hw", "resolution": "1080p"},
                    requester_user_id="usr_dr",
                )

            out_up = await execute_node_directly(
                db=db,
                node=v_up,
                prompt="",
                models=models,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={"draft_task_id": "cgt-draft-ok", "resolution": "720p"},
                requester_user_id="usr_dr",
            )
            assert out_up["duration"] == 12
            assert out_up["resolution"] == "1080p"
            assert out_up["is_draft"] is False
            assert "draft_task_id" not in (v_up.config.get("params") or {})

            # 7d. Audio: 1.5 @ sub mirrors audio.py order, 1.0 untouched, TI2A image protection, derived stem prompt=""
            stem_data_uri = "data:audio/wav;base64," + base64.b64encode(
                b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
                b"\x44\xac\x00\x00\x88X\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
            ).decode("ascii")
            fake_aud_prov = _FakeAudioProv(
                extra_audios=[{"url": stem_data_uri, "type": "bgm", "description": "纯伴奏轨"}]
            )
            monkeypatch.setattr(
                models,
                "resolve_audio",
                lambda spec=None: (fake_aud_prov, (spec or SEED_AUDIO_1_5_MODEL_ID).split(":")[-1]),
            )

            # Seed Audio 1.5 with upstream audio + card + voice_id
            a_15_sub = CanvasNode(id="a_15_sub", canvas_id="cvs_dr", node_type="audio", title="1.5替换")
            db.add_all(
                [
                    a_15_sub,
                    CanvasEdge(id="ea15_1", canvas_id="cvs_dr", source_node_id="up_aud", target_node_id="a_15_sub"),
                ]
            )
            await db.commit()
            await execute_node_directly(
                db=db,
                node=a_15_sub,
                prompt="@参考原声 开场，@林小鱼 说道：“你好”，@沈墨 回应：“出发”",
                models=models,
                storage=storage,
                model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                params={"voice_id": "zh_male_narration"},
                requester_user_id="usr_dr",
            )
            # Slot 1 = up_aud (@参考原声), Slot 2 = 林小鱼 (non-voice_id card), Slot 3 = 沈墨 (matches voice_id, LAST!)
            # P0-B4: character cards format as `角色（@音频N）` preserving official speaker syntax!
            assert (
                captured_audio_reqs[-1].text
                == "@音频1 开场，林小鱼（@音频2） 说道：“你好”，沈墨（@音频3） 回应：“出发”"
            )

            # Seed Audio 1.0 untouched!
            a_10_nd = CanvasNode(id="a_10_nd", canvas_id="cvs_dr", node_type="audio", title="1.0原样")
            db.add_all(
                [
                    a_10_nd,
                    CanvasEdge(id="ea10_1", canvas_id="cvs_dr", source_node_id="up_aud", target_node_id="a_10_nd"),
                ]
            )
            await db.commit()
            await execute_node_directly(
                db=db,
                node=a_10_nd,
                prompt="@参考原声 今天天气真好",
                models=models,
                storage=storage,
                model_spec="volcengine:seed-audio-1.0",
                params={"purpose": "voice"},
                requester_user_id="usr_dr",
            )
            assert captured_audio_reqs[-1].text == "@参考原声 今天天气真好"

            # TI2A image protection: image connected without explicit voice_id must NOT be clobbered by @沈墨
            # card voice!
            a_ti2a = CanvasNode(id="a_ti2a", canvas_id="cvs_dr", node_type="audio", title="看图配音")
            db.add_all(
                [a_ti2a, CanvasEdge(id="eti2a", canvas_id="cvs_dr", source_node_id="up_img", target_node_id="a_ti2a")]
            )
            await db.commit()
            await execute_node_directly(
                db=db,
                node=a_ti2a,
                prompt="画面里的 @沈墨 轻声说：“好安静的夜晚。”",
                models=models,
                storage=storage,
                model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                requester_user_id="usr_dr",
            )
            assert captured_audio_reqs[-1].reference_image_url == "https://cdn.example.com/scene.png"
            assert captured_audio_reqs[-1].voice_id is None
            assert captured_audio_reqs[-1].reference_audio_urls == []

            # Derived stem node has cleared config.prompt == ""!
            a_sep = CanvasNode(id="a_sep", canvas_id="cvs_dr", node_type="audio", title="分轨源")
            db.add_all(
                [a_sep, CanvasEdge(id="esep", canvas_id="cvs_dr", source_node_id="up_aud", target_node_id="a_sep")]
            )
            await db.commit()
            sep_out = await execute_node_directly(
                db=db,
                node=a_sep,
                prompt="分离人声轨与背景音乐轨",
                models=models,
                storage=storage,
                model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                params={"audio_task_type": "separate"},
                requester_user_id="usr_dr",
            )
            derived_ids = sep_out.get("spawned_audio_derived_node_ids") or []
            assert len(derived_ids) == 1
            stem_nd = await db.get(CanvasNode, derived_ids[0])
            assert stem_nd is not None
            assert stem_nd.config["prompt"] == ""
            assert stem_nd.config["params"]["audio_task_type"] == "generate"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 8. batch_executor: extend_video(mode="native"), target_params_patch, update_node P0-4
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_executor_extend_video_native_target_params_patch_and_update_node_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _noop_pub)
    monkeypatch.setattr("app.agents.tools.common._safe_publish", _noop_pub)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch_ext.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = _make_storage(tmp_path)
    models = ModelRegistry(Settings(volcengine_ark_api_key="ark-k", volcengine_speech_api_key="sp-k"))

    try:
        async with maker() as db:
            cvs = Canvas(id="cvs_be", title="BatchExec测试")
            src_vid = CanvasNode(
                id="vid_be_src",
                canvas_id="cvs_be",
                node_type="video",
                title="源视频",
                status="done",
                config={"model": "volcengine:doubao-seedance-2-5-260628", "params": {"resolution": "720p"}},
                output={"url": "https://cdn.example.com/src.mp4", "ratio": "16:9"},
            )
            aud_10 = CanvasNode(
                id="aud_be_10",
                canvas_id="cvs_be",
                node_type="audio",
                title="音频1.0",
                status="idle",
                config={"model": "volcengine:seed-audio-1.0", "params": {"purpose": "music"}},
            )
            # Video node with 11 connected reference images to test update_node P0-4 economy guard!
            v_upd = CanvasNode(
                id="vid_be_upd",
                canvas_id="cvs_be",
                node_type="video",
                title="11图更新节点",
                status="idle",
                config={"model": "volcengine:doubao-seedance-2-5-260628", "params": {"resolution": "720p"}},
            )
            ref_imgs = [
                CanvasNode(id=f"img_be_{k}", canvas_id="cvs_be", node_type="image", title=f"图{k}") for k in range(11)
            ]
            db.add_all([cvs, src_vid, aud_10, v_upd, *ref_imgs])
            for k in range(11):
                db.add(
                    CanvasEdge(
                        id=f"edg_be_{k}",
                        canvas_id="cvs_be",
                        source_node_id=f"img_be_{k}",
                        target_node_id="vid_be_upd",
                        edge_meta={"slot": "reference"},
                    )
                )
            await db.commit()

            aliases = AliasRegistry([src_vid, aud_10, v_upd, *ref_imgs])
            deps = AgentDeps(
                canvas_id="cvs_be",
                db=db,
                models=models,
                storage=storage,
                media_tier="economy",
                aliases=aliases,
                cost=RunCostTracker(budget_cny=50.0),
            )

            out_msg = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "extend_video",
                        "target": aliases.alias_of("vid_be_src"),
                        "mode": "native",
                        "direction": "forward",
                        "duration": "8s",
                        "ref": "ext_fwd",
                    },
                    {
                        "op": "extend_video",
                        "target": aliases.alias_of("vid_be_src"),
                        "mode": "native",
                        "direction": "backward",
                        "duration": "-1",
                        "ref": "ext_bwd",
                    },
                    {
                        "op": "connect",
                        "source": aliases.alias_of("vid_be_src"),
                        "target": aliases.alias_of("aud_be_10"),
                    },
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("vid_be_upd"),
                        "model": "volcengine:doubao-seedance-2-5-260628",
                    },
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("vid_be_upd"),
                        "model": "auto",
                    },
                ],
            )
            assert out_msg["ok"] is True
            assert out_msg["succeeded_count"] == 5
            assert out_msg["failed_count"] == 0
            assert "原生视频延长" in str(out_msg.get("summary") or "")
            assert "原生视频延长链路" in str(out_msg)

            fwd_id = aliases.resolve("ext_fwd")
            bwd_id = aliases.resolve("ext_bwd")
            assert fwd_id and bwd_id
            fwd_nd = await db.get(CanvasNode, fwd_id)
            bwd_nd = await db.get(CanvasNode, bwd_id)
            assert fwd_nd is not None and bwd_nd is not None
            assert fwd_nd.config["params"]["duration"] == 8
            assert fwd_nd.config["params"]["omni_reference_task_type"] == "extend"
            assert fwd_nd.config["params"]["ratio"] == "adaptive"
            assert "向后延长" in fwd_nd.config["prompt"]
            assert bwd_nd.config["params"]["duration"] == -1
            assert "向前延长" in bwd_nd.config["prompt"]

            # connect_edge video -> audio 1.0 upgraded model AND merged target_params_patch={"purpose": "voice"}
            aud_after = await db.get(CanvasNode, "aud_be_10")
            assert aud_after is not None
            assert aud_after.config["model"] == SEED_AUDIO_1_5_UPGRADE_MODEL
            assert aud_after.config["params"]["purpose"] == "voice"

            # update_node P0-4: 11 connected reference images kept Flagship under economy tier!
            v_upd_after = await db.get(CanvasNode, "vid_be_upd")
            assert v_upd_after is not None
            assert v_upd_after.config["model"] == "volcengine:doubao-seedance-2-5-260628"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 9. nodes.py (polish-prompt P0-2 & P1-4), perception.py (.mov magic), session_runner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_polish_prompt_audio_1_0_protection_stale_purpose_override_and_mov_magic_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 9a. perception.py .mov `ftypqt  ` magic-byte sniffing & session_runner portrait vs NSFW check
    assert _detect_mime_type(b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  ") == "video/quicktime"
    sr_src = Path(__file__).resolve().parents[1] / "app" / "orchestration" / "session_runner.py"
    sr_text = sr_src.read_text(encoding="utf-8")
    p_start = sr_text.index("is_input_portrait_privacy = any(")
    p_end = sr_text.index("is_output_safety =", p_start)
    portrait_block = sr_text[p_start:p_end]
    assert '"inputimagesensitivecontentdetected"' not in portrait_block
    assert '"inputvideosensitivecontentdetected"' not in portrait_block
    assert '"privacyinformation"' in portrait_block
    assert '"may contain real person"' in portrait_block

    # 9b. polish-prompt endpoint tests
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'polish_p02.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    seen_polish_calls: list[TextGenerationRequest] = []

    class _MockPolishLLM:
        provider_name = "deepseek"

        async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
            seen_polish_calls.append(req)
            if "Seed Audio 1.5" in (req.system_prompt or ""):
                return TextGenerationResult(
                    provider="deepseek",
                    model_id="deepseek-flash",
                    text="“欢迎回到雨夜酒馆。”",
                )
            return TextGenerationResult(
                provider="deepseek",
                model_id="deepseek-flash",
                text="“欢迎回到雨夜酒馆。”",
            )

    fake_llm = _MockPolishLLM()
    fake_reg = ModelRegistry(Settings(deepseek_api_key="sk-ds-polish"))
    monkeypatch.setattr(fake_reg, "resolve_agent_llm", lambda _spec=None: (fake_llm, "deepseek-flash"))

    async def _fake_resolve_reg(_db: Any, _uid: str) -> ModelRegistry:
        return fake_reg

    monkeypatch.setattr("app.api.v1.nodes.resolve_user_registry", _fake_resolve_reg)
    app.dependency_overrides[get_db] = _override_get_db

    try:
        async with maker() as db:
            user = User(
                id="usr_pol",
                email="pol@lumen.test",
                username="pol_user",
                nickname="Polish用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(id="cvs_pol", user_id="usr_pol", title="Polish测试")
            up_aud = CanvasNode(
                id="pol_up_aud",
                canvas_id="cvs_pol",
                node_type="audio",
                title="声音样本",
                status="done",
                output={"url": "https://cdn.example.com/v.wav"},
            )
            up_img = CanvasNode(
                id="pol_up_img",
                canvas_id="cvs_pol",
                node_type="image",
                title="森林插画",
                status="done",
                output={
                    "url": "https://cdn.example.com/forest.png",
                    "media_caption": "晨雾中的绿色森林",
                    "media_caption_url": "https://cdn.example.com/forest.png",
                },
            )
            # Node 1: Seed Audio 1.0 voice cloning with upstream audio edge
            n_a10_vc = CanvasNode(
                id="pol_a10_vc",
                canvas_id="cvs_pol",
                node_type="audio",
                title="1.0克隆配音",
                config={"model": "volcengine:seed-audio-1.0", "params": {"purpose": "voice"}},
            )
            # Node 2: Seed Audio 1.0 image-to-music with upstream image edge
            n_a10_i2m = CanvasNode(
                id="pol_a10_i2m",
                canvas_id="cvs_pol",
                node_type="audio",
                title="1.0看图配乐",
                config={"model": "volcengine:seed-audio-1.0", "params": {"purpose": "music"}},
            )
            # Node 3: Seed Audio 1.5 with STALE DB purpose="dubbing"
            n_a15_stale_dub = CanvasNode(
                id="pol_a15_dub",
                canvas_id="cvs_pol",
                node_type="audio",
                title="1.5切回生成",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "dubbing", "audio_task_type": "dubbing"},
                },
            )
            # Node 4: Seed Audio 1.5 with STALE DB purpose="separate"
            n_a15_stale_sep = CanvasNode(
                id="pol_a15_sep",
                canvas_id="cvs_pol",
                node_type="audio",
                title="1.5分轨切生成",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "separate", "audio_task_type": "separate"},
                },
            )
            db.add_all(
                [
                    user,
                    cvs,
                    up_aud,
                    up_img,
                    n_a10_vc,
                    n_a10_i2m,
                    n_a15_stale_dub,
                    n_a15_stale_sep,
                    CanvasEdge(id="ep1", canvas_id="cvs_pol", source_node_id="pol_up_aud", target_node_id="pol_a10_vc"),
                    CanvasEdge(
                        id="ep2", canvas_id="cvs_pol", source_node_id="pol_up_img", target_node_id="pol_a10_i2m"
                    ),
                ]
            )
            await db.commit()

        token = create_access_token("usr_pol")
        headers = {"Authorization": f"Bearer {token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # P0-2a: Seed Audio 1.0 voice cloning MUST NOT be misclassified as Seed Audio 1.5!
            r_vc = await client.post(
                "/api/v1/nodes/pol_a10_vc/polish-prompt",
                headers=headers,
                json={"prompt": "欢迎回来", "model": "volcengine:seed-audio-1.0"},
            )
            assert r_vc.status_code == 200
            sys_vc = seen_polish_calls[-1].system_prompt or ""
            assert "Seed Audio 1.5" not in sys_vc
            assert "配音台词润色师" in sys_vc
            # Seed Audio 1.0 strips outer quotes
            assert r_vc.json()["polished_prompt"] == "欢迎回到雨夜酒馆。"

            # P0-2b: Seed Audio 1.0 image-to-music MUST NOT be misclassified as Seed Audio 1.5!
            r_i2m = await client.post(
                "/api/v1/nodes/pol_a10_i2m/polish-prompt",
                headers=headers,
                json={"prompt": "森林清晨舒缓钢琴", "model": "volcengine:seed-audio-1.0"},
            )
            assert r_i2m.status_code == 200
            sys_i2m = seen_polish_calls[-1].system_prompt or ""
            assert "Seed Audio 1.5" not in sys_i2m
            assert "看图配乐模式" in seen_polish_calls[-1].prompt

            # P1-4a: Caller audio_task_type="generate" overrides stale DB purpose="dubbing" (no 400!)
            # AND Seed Audio 1.5 preserves quoted dialogue & uses `[0.0s:5.0s]` timeline hint!
            r_dub = await client.post(
                "/api/v1/nodes/pol_a15_dub/polish-prompt",
                headers=headers,
                json={
                    "prompt": "温柔开场白：欢迎回来",
                    "audio_task_type": "generate",
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                },
            )
            assert r_dub.status_code == 200
            sys_15 = seen_polish_calls[-1].system_prompt or ""
            assert "Seed Audio 1.5" in sys_15
            assert "[0.0s:5.0s]" in sys_15
            assert "[开始s-结束s]" not in sys_15
            # Preserves dialogue quotes on Seed Audio 1.5!
            assert r_dub.json()["polished_prompt"] == "“欢迎回到雨夜酒馆。”"

            # P1-4b: Caller audio_task_type="generate" overrides stale DB purpose="separate" (NOT separation polish!)
            r_sep = await client.post(
                "/api/v1/nodes/pol_a15_sep/polish-prompt",
                headers=headers,
                json={
                    "prompt": "欢快开场白：开始冒险吧",
                    "audio_task_type": "generate",
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                },
            )
            assert r_sep.status_code == 200
            sys_15_gen = seen_polish_calls[-1].system_prompt or ""
            assert "separate_audio" not in sys_15_gen
            assert "[0.0s:5.0s]" in sys_15_gen
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 10. Adversarial Code Review Regressions (P1-1..P1-7 & P2-8..P2-16)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_video_url_never_used_as_image_url_and_p2_9_bare_ark_asset_token(
    tmp_path: Path,
) -> None:
    from app.agents.character_cards import (
        _is_video_url_or_same_as_video,
        resolve_character_card_live_urls,
    )
    from app.orchestration.direct_runner import _resolve_ref_tokens_with_labels

    # Helper unit checks
    assert _is_video_url_or_same_as_video("https://cdn.example.com/a.mp4?sig=1", "")
    assert _is_video_url_or_same_as_video("https://cdn.example.com/a.MOV#t=2", "")
    assert _is_video_url_or_same_as_video("data:video/mp4;base64,AAAA", "")
    assert _is_video_url_or_same_as_video(
        "https://cdn.example.com/raw_stream",
        "https://cdn.example.com/raw_stream",
    )
    assert not _is_video_url_or_same_as_video(
        "https://cdn.example.com/frame.png?sig=1",
        "https://cdn.example.com/clip.mp4",
    )

    storage = _make_storage(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p1_1_p2_9.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="usr_p11",
                email="p11@lumen.test",
                username="p11_user",
                nickname="P11用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(id="cvs_p11", user_id="usr_p11", title="P1-1测试")
            vid_mp4_thumb = CanvasNode(
                id="vid_mp4_thumb",
                canvas_id="cvs_p11",
                node_type="video",
                title="无尾帧视频",
                status="done",
                output={
                    "url": "https://cdn.example.com/video_only.mp4",
                    "thumbnail_url": "https://cdn.example.com/video_only.mp4?v=1",
                    "last_frame_url": "https://cdn.example.com/clip_copy.mov",
                },
            )
            vid_same_url_thumb = CanvasNode(
                id="vid_same_url_thumb",
                canvas_id="cvs_p11",
                node_type="video",
                title="同址视频",
                status="done",
                output={
                    "url": "https://cdn.example.com/opaque_stream_id",
                    "thumbnail_url": "https://cdn.example.com/opaque_stream_id",
                },
            )
            vid_target = CanvasNode(
                id="vid_target_p11",
                canvas_id="cvs_p11",
                node_type="video",
                title="下游续接",
                status="idle",
            )
            db.add_all(
                [
                    user,
                    cvs,
                    vid_mp4_thumb,
                    vid_same_url_thumb,
                    vid_target,
                    CanvasEdge(
                        id="edg_p11_ff",
                        canvas_id="cvs_p11",
                        source_node_id="vid_mp4_thumb",
                        target_node_id="vid_target_p11",
                        edge_meta={"slot": "first_frame"},
                    ),
                ]
            )
            await db.commit()

            # P1-1a: _collect_slotted_upstream_context rejects .mp4/.mov thumbnail/last_frame
            sctx = await _collect_slotted_upstream_context(
                db,
                "cvs_p11",
                "vid_target_p11",
                storage=storage,
                requester_user_id="usr_p11",
                allow_video_base64=False,
            )
            assert sctx.slot_first_frame is None
            assert sctx.all_edge_images == []
            assert len(sctx.dropped_media_refs) == 1
            hint_msg = sctx.dropped_media_refs[0][0]
            assert "last_frame_url" in hint_msg
            assert "extract_video_frame" in hint_msg
            assert 'extend_video(mode="native")' in hint_msg

            # P1-1b: character_cards.resolve_character_card_live_urls rejects .mp4/.mov and same-as-video URLs
            live_urls = await resolve_character_card_live_urls(
                db,
                "cvs_p11",
                {
                    "name": "测试角色",
                    "reference_image_urls": [],
                    "source_node_ids": ["vid_mp4_thumb", "vid_same_url_thumb"],
                },
            )
            assert live_urls == []

            # P2-9: bare `asset-...` token normalized via normalize_ark_asset_id when allow_ark_asset=True
            resolved_allow = await _resolve_ref_tokens_with_labels(
                ["asset-20260401-abc123", "asset://asset-20260401-abc123"],
                db=db,
                canvas_id="cvs_p11",
                context_node=vid_target,
                storage=storage,
                requester_user_id="usr_p11",
                allow_ark_asset=True,
            )
            assert resolved_allow == [("asset://asset-20260401-abc123", None)]

            resolved_disallow = await _resolve_ref_tokens_with_labels(
                ["asset-20260401-abc123"],
                db=db,
                canvas_id="cvs_p11",
                context_node=vid_target,
                storage=storage,
                requester_user_id="usr_p11",
                allow_base64=False,
                allow_ark_asset=False,
                disallowed_base64_error="SHOULD_NOT_RAISE",
            )
            assert resolved_disallow == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_2_seed_audio_1_5_separate_inline_budget_and_p1_3_subtitle_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.orchestration.direct_runner import (
        _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES,
        MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5,
        MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE,
        _extract_dialogue_for_subtitle_fallback,
    )

    # P1-2a: budget constant supports 90MB raw (~120MB base64) safely under Ark 128MB HTTP limit
    assert MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5 == 60 * 1024 * 1024
    assert MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE == int(_SEED_AUDIO_1_5_SEPARATE_MAX_BYTES * 4 / 3) + 4096
    assert 120 * 1024 * 1024 <= MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE < 128 * 1024 * 1024

    # P1-2b: end-to-end execute_node_directly allows >60MB-budget local audio in separate mode
    # while multi-ref generate mode keeps the smaller 60MB budget (scaled down for fast test).
    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "lock-sep"

    async def _fake_release(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_release)
    monkeypatch.setattr("app.orchestration.direct_runner.MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5", 1024)
    monkeypatch.setattr("app.orchestration.direct_runner.MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE", 4096)

    storage = _make_storage(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p1_2_sep.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    captured_reqs: list[AudioGenerationRequest] = []

    class _FakeAudioProv:
        provider_name = "volcengine"

        async def generate_audio(
            self, req: AudioGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            captured_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
                mime_type="audio/wav",
                metadata={"duration": 3.0},
            )

    fake_reg = ModelRegistry(Settings(volcengine_ark_api_key="ark-key-sep"))
    monkeypatch.setattr(
        fake_reg,
        "resolve_audio",
        lambda _spec=None: (_FakeAudioProv(), SEED_AUDIO_1_5_MODEL_ID),
    )

    try:
        async with maker() as db:
            user = User(
                id="usr_p12",
                email="p12@lumen.test",
                username="p12_user",
                nickname="P12用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(id="cvs_p12", user_id="usr_p12", title="P1-2测试")
            # 1200 raw bytes -> ~1620 bytes data URI (> 1024 generate cap, < 4096 separate cap)
            stored_aud = await storage.put_bytes(
                b"\x00" * 1200,
                object_key="users/usr_p12/mix_70mb_sim.wav",
                content_type="audio/wav",
            )
            src_aud = CanvasNode(
                id="src_aud_p12",
                canvas_id="cvs_p12",
                node_type="audio",
                title="待分轨音频",
                status="done",
                output={"url": stored_aud.public_url, "object_key": stored_aud.object_key},
            )
            sep_node = CanvasNode(
                id="sep_node_p12",
                canvas_id="cvs_p12",
                node_type="audio",
                title="音频分轨",
                status="idle",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "separate", "audio_task_type": "separate"},
                },
            )
            gen_node = CanvasNode(
                id="gen_node_p12",
                canvas_id="cvs_p12",
                node_type="audio",
                title="多参考生成",
                status="idle",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "voice", "audio_task_type": "generate"},
                },
            )
            db.add_all(
                [
                    user,
                    cvs,
                    src_aud,
                    sep_node,
                    gen_node,
                    CanvasEdge(
                        id="edg_p12_sep",
                        canvas_id="cvs_p12",
                        source_node_id="src_aud_p12",
                        target_node_id="sep_node_p12",
                    ),
                    CanvasEdge(
                        id="edg_p12_gen",
                        canvas_id="cvs_p12",
                        source_node_id="src_aud_p12",
                        target_node_id="gen_node_p12",
                    ),
                ]
            )
            await db.commit()

            # Separate succeeds under separate budget!
            await execute_node_directly(
                db=db,
                node=sep_node,
                prompt="分离人声和背景音乐",
                models=fake_reg,
                storage=storage,
                model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                params={"purpose": "separate", "audio_task_type": "separate"},
                requester_user_id="usr_p12",
            )
            assert len(captured_reqs) == 1
            assert captured_reqs[0].audio_task_type == "separate"
            assert captured_reqs[0].reference_audio_urls[0].startswith("data:")

            # Generate still enforces stricter 60MB (scaled to 1024) budget!
            with pytest.raises(RuntimeError, match="云端请求体上限"):
                await execute_node_directly(
                    db=db,
                    node=gen_node,
                    prompt="旁白：“你好”",
                    models=fake_reg,
                    storage=storage,
                    model_spec=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    params={"purpose": "voice", "audio_task_type": "generate"},
                    requester_user_id="usr_p12",
                )
    finally:
        await engine.dispose()

    # P1-3: _extract_dialogue_for_subtitle_fallback
    # 3a. Tier-2 untimestamped dialogue after [Background], ignoring meta-instruction lines
    tier2_script = (
        "[整体要求]\n"
        "要求：禁止使用“播音腔”朗读，只朗读引号内台词。\n"
        "[Speakers]\n"
        "说话人A（@音频1）：温润知性女声。\n"
        "[Background]\n"
        "细雨敲打窗棂声，轻柔钢琴垫底。\n"
        "说话人A（微笑）：“今晚的雨真温柔，欢迎回家。”\n"
        "保安（严肃）：“前方禁止通行！”\n"
    )
    out_t2 = _extract_dialogue_for_subtitle_fallback(tier2_script, force_strip=True)
    assert out_t2 == "今晚的雨真温柔，欢迎回家。\n前方禁止通行！"
    assert "播音腔" not in out_t2
    assert "细雨敲打窗棂" not in out_t2

    # 3b. 「...」 and 『...』 corner brackets + <end_of_timestamp> stripping
    corner_script = (
        "[Background]\n"
        "远处钟声。\n"
        "旁白：「夜色渐深，街灯逐一亮起。」<end_of_timestamp>\n"
        "角色B：『黎明终将到来。』<end_of_timestamp>\n"
    )
    out_corner = _extract_dialogue_for_subtitle_fallback(corner_script, force_strip=True)
    assert out_corner == "夜色渐深，街灯逐一亮起。\n黎明终将到来。"
    assert "end_of_timestamp" not in out_corner

    # 3c. Unquoted normal Chinese prose with `：` MUST NOT strip before `：` even with force_strip=True!
    prose = "请记住一件事：无论风雨多大，我都陪着你。<end_of_timestamp>"
    out_prose = _extract_dialogue_for_subtitle_fallback(prose, force_strip=True)
    assert out_prose == "请记住一件事：无论风雨多大，我都陪着你。"
    srt_prose = _build_subtitle_markdown(prose, total_duration=4.0, strip_stage_directions=True)
    assert "请记住一件事：无论风雨多大，我都陪着你" in srt_prose
    assert "end_of_timestamp" not in srt_prose


@pytest.mark.asyncio
async def test_p1_4_video_output_metadata_coercion_happywan_and_p2_11_need_live_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.providers.dashscope.video import DashScopeVideoProvider

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "lock-vid"

    async def _fake_release(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_release)

    # P1-4a: DashScope HappyWan maps "4k" -> "1080P" in build_create_payload
    hw_prov = DashScopeVideoProvider(
        Settings(
            dashscope_api_key="sk-hw-test",
            dashscope_base_url="https://llm-test123.cn-beijing.maas.aliyuncs.com",
        )
    )
    hw_payload_4k = hw_prov.build_create_payload(
        VideoGenerationRequest(
            model_id="happywan",
            prompt="海面日出航拍",
            resolution="4k",
            draft=False,
        )
    )
    assert hw_payload_4k["parameters"]["resolution"] == "1080P"

    # P1-4b & P2-13: pricing.py draft alias on HappyWan + shorthands + Seedance 2.0 is_draft guard
    cost_hw_draft, _ = estimate_generation_cost_cny(
        "video", "bailian:happywan", {"duration": 10, "draft": True, "resolution": "1080p"}
    )
    cost_hw_480, _ = estimate_generation_cost_cny("video", "happy-wan", {"duration": 10, "resolution": "480p"})
    assert cost_hw_draft == cost_hw_480 == 3.0

    cost_s20_draft_ignored, _ = estimate_generation_cost_cny(
        "video", "seedance2.0", {"duration": 5, "is_draft": True, "resolution": "720p"}
    )
    cost_s20_720, _ = estimate_generation_cost_cny("video", "seedance2-0", {"duration": 5, "resolution": "720p"})
    assert cost_s20_draft_ignored == cost_s20_720 == 2.5

    storage = _make_storage(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p1_4_vid.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    seen_vid_reqs: list[VideoGenerationRequest] = []
    next_meta: dict[str, Any] = {}

    class _MockSeedanceProv:
        provider_name = "volcengine"

        async def generate_video(
            self, req: VideoGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            seen_vid_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                vendor_task_id="cgt-mock-1",
                metadata=dict(next_meta),
            )

    class _MockHappyWanProv:
        provider_name = "dashscope"

        async def generate_video(
            self, req: VideoGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            seen_vid_reqs.append(req)
            return MediaGenerationResult(
                provider="dashscope",
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                vendor_task_id="hw-mock-1",
                metadata=dict(next_meta),
            )

    fake_reg = ModelRegistry(
        Settings(
            volcengine_ark_api_key="ark-key",
            dashscope_api_key="sk-hw",
            dashscope_base_url="https://llm-abc.cn-beijing.maas.aliyuncs.com",
        )
    )

    def _resolve_vid(spec: str | None = None) -> tuple[Any, str]:
        s = (spec or "").lower()
        if "happywan" in s or s.startswith("dashscope:"):
            return _MockHappyWanProv(), "happywan"
        return _MockSeedanceProv(), "doubao-seedance-2-5-260628"

    monkeypatch.setattr(fake_reg, "resolve_video", _resolve_vid)

    try:
        async with maker() as db:
            user = User(
                id="usr_p14",
                email="p14@lumen.test",
                username="p14_user",
                nickname="P14用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(
                id="cvs_p14",
                user_id="usr_p14",
                title="P1-4测试",
                settings={
                    "character_cards": [
                        {
                            "id": "char_ark",
                            "name": "阿青",
                            "ark_asset_id": "asset://asset-20260401-aqing",
                            "reference_image_urls": ["https://cdn.example.com/aqing_live.png"],
                            "description": "青衣剑客",
                        }
                    ]
                },
            )
            n_up = CanvasNode(
                id="v_draft_up",
                canvas_id="cvs_p14",
                node_type="video",
                title="样片升清",
                status="done",
                output={"duration": 9, "ratio": "9:16"},
            )
            n_hw = CanvasNode(
                id="v_hw_clamp",
                canvas_id="cvs_p14",
                node_type="video",
                title="HappyWan测试",
                status="idle",
            )
            n_edit = CanvasNode(
                id="v_edit_dur",
                canvas_id="cvs_p14",
                node_type="video",
                title="编辑时长测试",
                status="idle",
            )
            n_img_ff = CanvasNode(
                id="img_ff_p211",
                canvas_id="cvs_p14",
                node_type="image",
                title="已有首帧",
                status="done",
                output={"url": "https://cdn.example.com/existing_ff.png"},
            )
            n_vid_p211 = CanvasNode(
                id="vid_p211",
                canvas_id="cvs_p14",
                node_type="video",
                title="首尾帧带角色",
                status="idle",
            )
            db.add_all(
                [
                    user,
                    cvs,
                    n_up,
                    n_hw,
                    n_edit,
                    n_img_ff,
                    n_vid_p211,
                    CanvasEdge(
                        id="edg_p211_ff",
                        canvas_id="cvs_p14",
                        source_node_id="img_ff_p211",
                        target_node_id="vid_p211",
                        edge_meta={"slot": "first_frame"},
                    ),
                ]
            )
            await db.commit()

            # 1) Step-2 draft_task_id: resolution "720p" -> "1080p", ratio from vid_meta, fallback to
            # prev_output["duration"]
            next_meta.clear()
            next_meta.update({"ratio": "9:16"})
            res_up_prev = await execute_node_directly(
                db=db,
                node=n_up,
                prompt="",
                models=fake_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={
                    "draft_task_id": "cgt-draft-1",
                    "resolution": "720p",
                    "generate_audio": "false",
                },
                requester_user_id="usr_p14",
            )
            assert res_up_prev["resolution"] == "1080p"
            assert res_up_prev["duration"] == 9
            assert res_up_prev["ratio"] == "9:16"
            assert res_up_prev["is_draft"] is False
            assert seen_vid_reqs[-1].generate_audio is False

            # 2) Step-2 draft_task_id with vid_meta duration & resolution="4k" & generate_audio=None (defaults True!)
            next_meta.clear()
            next_meta.update({"usage": {"video_duration": 12}, "ratio": "21:9"})
            res_up_meta = await execute_node_directly(
                db=db,
                node=n_up,
                prompt="",
                models=fake_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={
                    "draft_task_id": "cgt-draft-2",
                    "resolution": "4k",
                    "generate_audio": None,
                },
                requester_user_id="usr_p14",
            )
            assert res_up_meta["resolution"] == "4k"
            assert res_up_meta["duration"] == 12
            assert res_up_meta["ratio"] == "21:9"
            assert seen_vid_reqs[-1].generate_audio is True

            # 3) HappyWan: 4k -> 1080p, draft=True NEVER persists is_draft=True!
            next_meta.clear()
            res_hw_4k = await execute_node_directly(
                db=db,
                node=n_hw,
                prompt="海面日出",
                models=fake_reg,
                storage=storage,
                model_spec="dashscope:happywan",
                params={"resolution": "4k", "generate_audio": "false"},
                requester_user_id="usr_p14",
            )
            assert res_hw_4k["resolution"] == "1080p"
            assert res_hw_4k["is_draft"] is False
            assert seen_vid_reqs[-1].resolution == "1080p"
            assert seen_vid_reqs[-1].generate_audio is False

            res_hw_draft = await execute_node_directly(
                db=db,
                node=n_hw,
                prompt="海面日出样片",
                models=fake_reg,
                storage=storage,
                model_spec="dashscope:happywan",
                params={"draft": True},
                requester_user_id="usr_p14",
            )
            assert res_hw_draft["is_draft"] is False
            assert res_hw_draft["resolution"] == "480p"

            # 4) omni_task_type="edit" prefers positive vid_meta duration over requested 5s
            next_meta.clear()
            next_meta.update({"duration": 14})
            res_edit = await execute_node_directly(
                db=db,
                node=n_edit,
                prompt="把视频1中的汽车改成红色",
                models=fake_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={
                    "omni_reference_task_type": "edit",
                    "duration": 5,
                    "reference_videos": ["https://cdn.example.com/car.mp4"],
                },
                requester_user_id="usr_p14",
            )
            assert res_edit["duration"] == 14

            # 5) P2-11: first_last with existing frame edge + ark_asset_id character card MUST NOT call
            # resolve_character_card_live_urls!
            live_resolve_calls = 0

            async def _spy_resolve_live(*_a: Any, **_kw: Any) -> list[str]:
                nonlocal live_resolve_calls
                live_resolve_calls += 1
                return ["https://cdn.example.com/aqing_live.png"]

            monkeypatch.setattr(
                "app.orchestration.direct_runner.resolve_character_card_live_urls",
                _spy_resolve_live,
            )
            next_meta.clear()
            await execute_node_directly(
                db=db,
                node=n_vid_p211,
                prompt="阿青缓步走过古桥",
                models=fake_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={"video_mode": "first_last"},
                requester_user_id="usr_p14",
            )
            assert live_resolve_calls == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_5_p1_6_p2_12_p2_14_video_mode_sync_approve_union_and_native_extend_clamping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P1-5c: connection_validator reads omni_reference_task_type even when video_mode is absent
    v_stale_omni = _make_node(
        "v_so",
        "video",
        "遗留编辑节点",
        model="volcengine:doubao-seedance-2-5-260628",
        params={"omni_reference_task_type": "edit"},
    )
    img_ff = _make_node("i_so", "image", "首帧图")
    res_block_ff = validate_agent_connection(
        source=img_ff,
        target=v_stale_omni,
        all_nodes=[v_stale_omni, img_ff],
        all_edges=[],
        requested_slot="first_frame",
    )
    assert not res_block_ff.ok and "互斥冲突" in (res_block_ff.reason or "")

    # P1-6a: can_downgrade_video_model HappyWan, Flagship, and Flash duration guards
    assert not can_downgrade_video_model("dashscope:happywan", params={"draft_task_id": "cgt-1"})[0]
    assert not can_downgrade_video_model("dashscope:happywan", params={"is_draft": True})[0]
    assert not can_downgrade_video_model("dashscope:happywan", params={"resolution": "4k"})[0]
    assert not can_downgrade_video_model("dashscope:happywan", params={"output_format": "mov"})[0]
    assert not can_downgrade_video_model("dashscope:happywan", params={"duration": 46})[0]
    assert not can_downgrade_video_model("dashscope:happywan", ref_image_count=51)[0]
    assert not can_downgrade_video_model("dashscope:happywan", ref_video_count=11)[0]
    assert not can_downgrade_video_model("dashscope:happywan", ref_audio_count=11)[0]
    assert not can_downgrade_video_model(
        "dashscope:happywan", ref_image_count=50, ref_video_count=10, ref_audio_count=11
    )[0]
    assert can_downgrade_video_model(
        "dashscope:happywan", ref_image_count=50, params={"duration": 45, "resolution": "1080p"}
    )[0]

    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-flash", params={"duration": 31})[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-260628", params={"duration": 31})[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-260628", ref_image_count=31)[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-260628", ref_video_count=11)[0]
    assert not can_downgrade_video_model("volcengine:doubao-seedance-2-5-260628", ref_audio_count=11)[0]
    assert not can_downgrade_video_model(
        "volcengine:doubao-seedance-2-5-260628", ref_image_count=30, ref_video_count=11, ref_audio_count=10
    )[0]
    assert can_downgrade_video_model(
        "volcengine:doubao-seedance-2-5-260628", ref_image_count=30, params={"duration": 30}
    )[0]

    # DB tests for batch_executor (P1-5, P2-12, P2-14) and /approve union (P1-6b)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p15_p16.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _noop_pub)
    monkeypatch.setattr("app.api.v1.runs.publish_canvas_event", _noop_pub)
    monkeypatch.setattr("app.api.v1.runs.registry_for_user", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.api.v1.runs.require_user_credentials_for_generation", lambda *_a, **_kw: None)

    async def _fake_approve(**_kw: Any) -> list[str]:
        return ["tsk_union_ok"]

    monkeypatch.setattr("app.api.v1.runs.approve_run_pending_generations", _fake_approve)
    app.dependency_overrides[get_db] = _override_get_db

    try:
        async with maker() as db:
            user = User(
                id="usr_p15",
                email="p15@lumen.test",
                username="p15_user",
                nickname="P15用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(id="cvs_p15", user_id="usr_p15", title="P15测试")
            v_sync = CanvasNode(
                id="v_sync_p15",
                canvas_id="cvs_p15",
                node_type="video",
                title="模式切换视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "params": {"video_mode": "edit", "omni_reference_task_type": "edit"},
                },
            )
            v_src_20 = CanvasNode(
                id="v_src_20",
                canvas_id="cvs_p15",
                node_type="video",
                title="源视频20",
                status="done",
                config={"model": "volcengine:doubao-seedance-2-0-260128", "params": {"resolution": "1080p"}},
                output={"url": "https://cdn.example.com/s20.mp4", "duration": 5},
            )
            v_src_hw = CanvasNode(
                id="v_src_hw",
                canvas_id="cvs_p15",
                node_type="video",
                title="源视频HW",
                status="done",
                config={"model": "dashscope:happywan", "params": {"resolution": "1080p"}},
                output={"url": "https://cdn.example.com/hw.mp4", "duration": 10},
            )
            v_src_fl = CanvasNode(
                id="v_src_fl",
                canvas_id="cvs_p15",
                node_type="video",
                title="源视频Flash",
                status="done",
                config={"model": "volcengine:doubao-seedance-2-5-flash-261115", "params": {"resolution": "1080p"}},
                output={"url": "https://cdn.example.com/fl.mp4", "duration": 5},
            )
            aud_10_stale = CanvasNode(
                id="aud_10_stale",
                canvas_id="cvs_p15",
                node_type="audio",
                title="旧音频10",
                status="idle",
                config={
                    "model": "volcengine:seed-audio-1.0",
                    "params": {"purpose": "music", "audio_task_type": "separate"},
                },
            )
            # 6 connected image edges + 5 distinct param images = 11 total (> Flash 10 cap!)
            edge_imgs = [
                CanvasNode(
                    id=f"u_img_{i}",
                    canvas_id="cvs_p15",
                    node_type="image",
                    title=f"连线图{i}",
                    status="done",
                    output={"url": f"https://cdn.example.com/e{i}.png"},
                )
                for i in range(6)
            ]
            vid_union_fail = CanvasNode(
                id="vid_union_fail",
                canvas_id="cvs_p15",
                node_type="video",
                title="联合超限视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "params": {
                        "resolution": "720p",
                        "reference_images": [f"https://cdn.example.com/p{i}.png" for i in range(5)],
                    },
                },
            )
            # 6 connected image edges + 5 overlapping param images (same URLs/IDs) = 6 total (<= Flash 10 cap!)
            vid_union_dedup = CanvasNode(
                id="vid_union_dedup",
                canvas_id="cvs_p15",
                node_type="video",
                title="联合去重视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "params": {
                        "resolution": "720p",
                        "reference_images": [
                            "https://cdn.example.com/e0.png",
                            "u_img_1",
                            "@连线图2",
                            "node://u_img_3",
                            "https://cdn.example.com/e4.png",
                        ],
                    },
                },
            )
            run_u = AgentRun(
                id="run_union",
                canvas_id="cvs_p15",
                goal="测试审批",
                status="waiting_approval",
                state={
                    "run_config": {"requester_user_id": "usr_p15"},
                    "waiting_approval_task_ids": ["tsk_union_fail", "tsk_union_ok"],
                },
            )
            t_fail = TaskItem(
                id="tsk_union_fail",
                run_id="run_union",
                canvas_id="cvs_p15",
                target_node_id="vid_union_fail",
                title="联合超限",
                instruction="生成视频",
                assigned_agent="video_agent",
                status="pending",
                result_payload={"awaiting_approval": True, "modality": "video", "params": {}},
            )
            t_ok = TaskItem(
                id="tsk_union_ok",
                run_id="run_union",
                canvas_id="cvs_p15",
                target_node_id="vid_union_dedup",
                title="联合去重",
                instruction="生成视频",
                assigned_agent="video_agent",
                status="pending",
                result_payload={"awaiting_approval": True, "modality": "video", "params": {}},
            )
            db.add_all(
                [
                    user,
                    cvs,
                    v_sync,
                    v_src_20,
                    v_src_hw,
                    v_src_fl,
                    aud_10_stale,
                    *edge_imgs,
                    vid_union_fail,
                    vid_union_dedup,
                    run_u,
                    t_fail,
                    t_ok,
                    *[
                        CanvasEdge(
                            id=f"eu_f_{i}",
                            canvas_id="cvs_p15",
                            source_node_id=f"u_img_{i}",
                            target_node_id="vid_union_fail",
                            edge_meta={"slot": "reference"},
                        )
                        for i in range(6)
                    ],
                    *[
                        CanvasEdge(
                            id=f"eu_d_{i}",
                            canvas_id="cvs_p15",
                            source_node_id=f"u_img_{i}",
                            target_node_id="vid_union_dedup",
                            edge_meta={"slot": "reference"},
                        )
                        for i in range(6)
                    ],
                ]
            )
            await db.commit()

            all_nd = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == "cvs_p15"))).all())
            aliases = AliasRegistry(all_nd)
            deps = AgentDeps(
                db=db,
                canvas_id="cvs_p15",
                requester_user_id="usr_p15",
                run_id="run_be_p15",
                goal="测试批量操作",
                aliases=aliases,
                models=ModelRegistry(
                    Settings(
                        volcengine_ark_api_key="ark-key",
                        dashscope_api_key="sk-hw",
                        dashscope_base_url="https://llm-abc.cn-beijing.maas.aliyuncs.com",
                    )
                ),
                storage=_make_storage(tmp_path),
                cost=RunCostTracker(budget_cny=100.0),
                media_tier="auto",
            )

            # P1-5a: update_node switching video_mode="first_last" clears stale omni_reference_task_type!
            out1 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("v_sync_p15"),
                        "params": {"video_mode": "first_last"},
                    },
                    # P2-12: extend_video(mode="native") model-aware clamping for 2.0, HappyWan, Flash
                    {
                        "op": "extend_video",
                        "target": aliases.alias_of("v_src_20"),
                        "mode": "native",
                        "duration": 25,
                        "params": {"output_format": "mov"},
                        "ref": "ext_20",
                    },
                    {
                        "op": "extend_video",
                        "target": aliases.alias_of("v_src_hw"),
                        "mode": "native",
                        "duration": 40,
                        "params": {"output_format": "mov", "resolution": "4k"},
                        "ref": "ext_hw",
                    },
                    {
                        "op": "extend_video",
                        "target": aliases.alias_of("v_src_fl"),
                        "mode": "native",
                        "duration": 20,
                        "ref": "ext_fl",
                    },
                    # Connecting video -> audio 1.0 with explicit audio_task_type="separate" must NOT
                    # silently rewrite `separate` to `generate/voice`; it must be refused cleanly.
                    {
                        "op": "connect",
                        "source": aliases.alias_of("v_src_20"),
                        "target": aliases.alias_of("aud_10_stale"),
                    },
                ],
            )
            assert out1["ok"] is True
            assert out1["succeeded_count"] == 4
            assert out1["failed_count"] == 1
            assert "音频分轨模式仅支持接入 1 段音频" in out1["results_text"]

            v_sync_after = await db.get(CanvasNode, "v_sync_p15")
            assert v_sync_after is not None
            assert v_sync_after.config["params"]["video_mode"] == "first_last"
            assert "omni_reference_task_type" not in v_sync_after.config["params"]

            # Switching video_mode="extend" sets omni_reference_task_type="extend"
            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("v_sync_p15"),
                        "params": {"video_mode": "extend"},
                    },
                ],
            )
            v_sync_ext = await db.get(CanvasNode, "v_sync_p15")
            assert v_sync_ext is not None
            assert v_sync_ext.config["params"]["omni_reference_task_type"] == "extend"

            # P2-12 assertions
            ext20 = await db.get(CanvasNode, aliases.resolve("ext_20"))
            exthw = await db.get(CanvasNode, aliases.resolve("ext_hw"))
            extfl = await db.get(CanvasNode, aliases.resolve("ext_fl"))
            assert ext20 is not None and exthw is not None and extfl is not None
            assert ext20.config["params"]["duration"] == 15
            assert "omni_reference_task_type" not in ext20.config["params"]
            assert ext20.config["params"]["output_format"] == "mp4"
            # Native video_mode="extend" on HappyWan source upgrades to Seedance 2.5 (30s cap, supports mov & 4k!)
            assert exthw.config["model"] == "volcengine:doubao-seedance-2-5-260628"
            assert exthw.config["params"]["duration"] == 30
            assert exthw.config["params"]["output_format"] == "mov"
            assert exthw.config["params"]["resolution"] == "4k"
            assert extfl.config["params"]["resolution"] == "720p"
            assert extfl.config["params"]["duration"] == 20

            # Verify `aud_10_stale` kept its explicit `audio_task_type="separate"` (not coerced)
            aud_after = await db.get(CanvasNode, "aud_10_stale")
            assert aud_after is not None
            assert aud_after.config["params"]["audio_task_type"] == "separate"

        # P1-6b: /approve union + dedup tests
        token = create_access_token("usr_p15")
        headers = {"Authorization": f"Bearer {token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 6 edge images + 5 distinct param images = 11 -> rejected on Flash!
            r_fail = await client.post(
                "/api/v1/canvases/cvs_p15/runs/run_union/approve",
                headers=headers,
                json={
                    "approved_task_ids": ["tsk_union_fail"],
                    "task_models": {"tsk_union_fail": "volcengine:doubao-seedance-2-5-flash"},
                },
            )
            assert r_fail.status_code == 400
            assert "11" in r_fail.json()["detail"]

            # 6 edge images + 5 overlapping param refs = 6 -> allowed on Flash!
            r_ok = await client.post(
                "/api/v1/canvases/cvs_p15/runs/run_union/approve",
                headers=headers,
                json={
                    "approved_task_ids": ["tsk_union_ok"],
                    "task_models": {"tsk_union_ok": "volcengine:doubao-seedance-2-5-flash"},
                },
            )
            assert r_ok.status_code == 200
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_7_p2_8_p2_10_p2_15_p2_16_polish_mapping_retry_and_image_item_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.nodes import _clean_polished_output
    from app.orchestration.task_executor import _is_transient_generation_error
    from app.providers.base import ImageGenerationRequest
    from app.providers.volcengine.image import VolcengineImageProvider

    # P2-8: SetLimitExceeded, FileQuotaExceeded, and 用量上限 are non-retryable
    assert not _is_transient_generation_error(RuntimeError("429 SetLimitExceeded: quota cap"))
    assert not _is_transient_generation_error(RuntimeError("OperationDenied.FileQuotaExceeded"))
    assert not _is_transient_generation_error(RuntimeError("当前账号已达到模型设置的用量上限"))

    # P2-16: _clean_polished_output preserves multi-quote paragraphs while still unwrapping single outer pair
    assert _clean_polished_output("“第一句。”\n“第二句。”", "fb") == "“第一句。”\n“第二句。”"
    assert _clean_polished_output('"Line 1."\n"Line 2."', "fb") == '"Line 1."\n"Line 2."'
    assert _clean_polished_output("“单句包裹。”", "fb") == "单句包裹。"

    # P2-15: volcengine/image.py translates per-item HTTP 200 response.data[i].error
    img_prov = VolcengineImageProvider(Settings(volcengine_ark_api_key="ark-img-key"))

    async def _fake_img_gen(**_kw: Any) -> dict[str, Any]:
        return {
            "data": [
                {
                    "error": {
                        "code": "SetLimitExceeded",
                        "message": "model usage limit reached",
                    }
                }
            ]
        }

    img_prov._ark = SimpleNamespace(images=SimpleNamespace(generate=_fake_img_gen))
    with pytest.raises(RuntimeError, match="用量上限"):
        await img_prov.generate_image(ImageGenerationRequest(model_id="doubao-seedream-5-5-261028", prompt="测试图"))

    # P2-10: compute_node_input_ref_mapping mirrors standalone char first_frame, manual_unslotted
    # auto_dependency filter,
    # slot_first_frame + unslotted last_frame fallback, and audio separate/dubbing filtering!
    v_fl = _make_node("v_fl", "video", "首尾帧", params={"video_mode": "first_last"})
    m_char_ff = compute_node_input_ref_mapping(
        v_fl,
        [],
        {},
        matched_cards=[{"name": "阿青", "reference_image_urls": ["https://cdn.example.com/aqing.png"]}],
    )
    assert m_char_ff["use_frame_roles"] is True
    assert m_char_ff["first_frame"] == "阿青(角色卡)"
    assert m_char_ff["last_frame"] is None

    img_a = _make_node("ia", "image", "首图", output={"url": "https://cdn.example.com/a.png"})
    img_auto = _make_node("ib", "image", "自动依赖图", output={"url": "https://cdn.example.com/b.png"})
    img_man = _make_node("ic", "image", "手动尾图", output={"url": "https://cdn.example.com/c.png"})
    e_ff_slot = _make_edge("ea", "ia", "v_fl", slot="first_frame")
    e_auto = CanvasEdge(
        id="eb",
        canvas_id="cvs_t",
        source_node_id="ib",
        target_node_id="v_fl",
        edge_meta={"auto_dependency": True},
    )
    e_man = _make_edge("ec", "ic", "v_fl")
    m_slot_plus_unslotted = compute_node_input_ref_mapping(
        v_fl,
        [e_ff_slot, e_auto, e_man],
        {"ia": img_a, "ib": img_auto, "ic": img_man},
    )
    assert m_slot_plus_unslotted["use_frame_roles"] is True
    assert m_slot_plus_unslotted["first_frame"] == "首图"
    assert m_slot_plus_unslotted["last_frame"] == "手动尾图"

    aud_sep_nd = _make_node(
        "a_sep",
        "audio",
        "分轨",
        model=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
        params={"audio_task_type": "separate"},
    )
    aud_dub_nd = _make_node(
        "a_dub",
        "audio",
        "翻配",
        model=f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
        params={"audio_task_type": "dubbing"},
    )
    s_a1 = _make_node("sa1", "audio", "音频1", output={"url": "https://cdn.example.com/a1.wav"})
    s_a2 = _make_node("sa2", "audio", "音频2", output={"url": "https://cdn.example.com/a2.wav"})
    s_v1 = _make_node("sv1", "video", "视频1", output={"url": "https://cdn.example.com/v1.mp4"})
    m_sep = compute_node_input_ref_mapping(
        aud_sep_nd,
        [_make_edge("es1", "sa1", "a_sep"), _make_edge("es2", "sa2", "a_sep"), _make_edge("es3", "sv1", "a_sep")],
        {"sa1": s_a1, "sa2": s_a2, "sv1": s_v1},
    )
    assert m_sep["audios"] == ["音频1"]
    assert m_sep["videos"] == []
    assert m_sep["images"] == []

    m_dub = compute_node_input_ref_mapping(
        aud_dub_nd,
        [_make_edge("ed1", "sa1", "a_dub"), _make_edge("ed2", "sv1", "a_dub")],
        {"sa1": s_a1, "sv1": s_v1},
    )
    assert m_dub["videos"] == ["视频1"]
    assert m_dub["audios"] == []
    assert m_dub["images"] == []

    # P1-5b & P1-7: polish-prompt endpoint tests
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p17_polish.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    seen_calls: list[TextGenerationRequest] = []

    class _MockPolishLLM:
        provider_name = "deepseek"

        async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
            seen_calls.append(req)
            return TextGenerationResult(
                provider="deepseek",
                model_id="deepseek-flash",
                text="“第一句。”\n“第二句。”",
            )

    fake_reg = ModelRegistry(Settings(deepseek_api_key="sk-ds-p17"))
    monkeypatch.setattr(fake_reg, "resolve_agent_llm", lambda _spec=None: (_MockPolishLLM(), "deepseek-flash"))

    async def _fake_resolve_reg(_db: Any, _uid: str) -> ModelRegistry:
        return fake_reg

    monkeypatch.setattr("app.api.v1.nodes.resolve_user_registry", _fake_resolve_reg)
    app.dependency_overrides[get_db] = _override_get_db

    try:
        async with maker() as db:
            user = User(
                id="usr_p17",
                email="p17@lumen.test",
                username="p17_user",
                nickname="P17用户",
                password_hash=hash_password("Pass12345!"),
            )
            cvs = Canvas(id="cvs_p17", user_id="usr_p17", title="P17测试")
            n_dub_15 = CanvasNode(
                id="n_dub_15",
                canvas_id="cvs_p17",
                node_type="audio",
                title="翻配切10",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "dubbing", "audio_task_type": "dubbing"},
                },
            )
            n_inferred_15 = CanvasNode(
                id="n_inf_15",
                canvas_id="cvs_p17",
                node_type="audio",
                title="推断15音频",
                config={"params": {"purpose": "voice"}},
            )
            up_vid_17 = CanvasNode(
                id="up_vid_17",
                canvas_id="cvs_p17",
                node_type="video",
                title="镜头视频",
                status="done",
                output={"url": "https://cdn.example.com/v17.mp4"},
            )
            up_auds_17 = [
                CanvasNode(
                    id=f"up_aud_17_{i}",
                    canvas_id="cvs_p17",
                    node_type="audio",
                    title=f"参考声{i}",
                    status="done",
                    output={"url": f"https://cdn.example.com/a17_{i}.wav"},
                )
                for i in range(4)
            ]
            n_vid_mode_pol = CanvasNode(
                id="n_vmode_pol",
                canvas_id="cvs_p17",
                node_type="video",
                title="视频模式润色",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "params": {"video_mode": "edit", "omni_reference_task_type": "edit"},
                },
            )
            db.add_all(
                [
                    user,
                    cvs,
                    n_dub_15,
                    n_inferred_15,
                    up_vid_17,
                    *up_auds_17,
                    n_vid_mode_pol,
                    CanvasEdge(id="e17_v", canvas_id="cvs_p17", source_node_id="up_vid_17", target_node_id="n_inf_15"),
                    *[
                        CanvasEdge(
                            id=f"e17_a_{i}",
                            canvas_id="cvs_p17",
                            source_node_id=f"up_aud_17_{i}",
                            target_node_id="n_inf_15",
                        )
                        for i in range(4)
                    ],
                ]
            )
            await db.commit()

        token = create_access_token("usr_p17")
        headers = {"Authorization": f"Bearer {token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # P1-7a: Switching 1.5 dubbing node to Seed Audio 1.0 clears stale dubbing (no 400!) + preserves
            # multi-quote output
            r_sw = await client.post(
                "/api/v1/nodes/n_dub_15/polish-prompt",
                headers=headers,
                json={"prompt": "欢迎来到雨夜酒馆", "model": "volcengine:seed-audio-1.0"},
            )
            assert r_sw.status_code == 200
            assert "Seed Audio 1.5" not in (seen_calls[-1].system_prompt or "")
            assert "配音台词润色师" in (seen_calls[-1].system_prompt or "")
            assert r_sw.json()["polished_prompt"] == "“第一句。”\n“第二句。”"

            # P1-7b + Cross-stack audio mapping parity: Inferred is_sa15 (no model set, upstream video + 4 audios)
            # passes SEED_AUDIO_1_5_MODEL_ID and emits `参考视频=` (NEVER `@视频1=`) alongside `@音频4=`!
            r_inf = await client.post(
                "/api/v1/nodes/n_inf_15/polish-prompt",
                headers=headers,
                json={"prompt": "紧贴画面配音：出发吧"},
            )
            assert r_inf.status_code == 200
            inf_prompt = seen_calls[-1].prompt
            assert "参考视频=镜头视频" in inf_prompt
            assert "@视频1" not in inf_prompt
            assert "@音频4=参考声3" in inf_prompt

            # P1-5b: polish-prompt video_mode="first_last" clears stale DB omni_reference_task_type="edit"
            r_vm = await client.post(
                "/api/v1/nodes/n_vmode_pol/polish-prompt",
                headers=headers,
                json={
                    "prompt": "人物缓缓抬头微笑",
                    "params": {"video_mode": "first_last"},
                },
            )
            assert r_vm.status_code == 200
            vm_sys = seen_calls[-1].system_prompt or ""
            vm_user = seen_calls[-1].prompt
            assert "首尾帧（first_last）模式" in vm_sys
            assert "生成模式：first_last" in vm_user
            assert "生成模式：edit" not in vm_user
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# =====================================================================
# Final Convergence Fixes (P1-1..P1-4, Audio Mapping Parity, P2-1..P2-4)
# =====================================================================


def test_convergence_audio_downgrade_sync_video_mode_subtitle_mapping_and_p2_guards() -> None:
    from app.agents.ops.serializers import (
        can_downgrade_audio_model,
        sync_video_mode_params,
    )
    from app.core.user_credentials import _extract_provider_prefix
    from app.orchestration.direct_runner import (
        _extract_dialogue_for_subtitle_fallback,
        format_node_input_ref_mapping,
    )

    # --- P1-1: can_downgrade_audio_model ---
    # Seed Audio 1.5 always allowed regardless of capabilities
    assert can_downgrade_audio_model(
        f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
        ref_image_count=1,
        ref_video_count=1,
        ref_audio_count=6,
        params={"audio_task_type": "separate", "voice_id": "speaker://spk_01"},
    )[0]
    assert can_downgrade_audio_model("seed-audio-1.5", ref_video_count=1)[0]

    # Seed Audio 1.0 / DeepSeek TTS block separate/dubbing (including aliases & dubbing_config)
    for target_m in ("volcengine:seed-audio-1.0", "deepseek:deepseek-tts"):
        assert not can_downgrade_audio_model(target_m, params={"audio_task_type": "separate"})[0]
        assert not can_downgrade_audio_model(target_m, params={"audio_task_type": "stems"})[0]
        assert not can_downgrade_audio_model(target_m, params={"purpose": "split"})[0]
        assert not can_downgrade_audio_model(target_m, params={"audio_task_type": "dubbing"})[0]
        assert not can_downgrade_audio_model(target_m, params={"purpose": "translate_dub"})[0]
        assert not can_downgrade_audio_model(target_m, params={"dubbing_config": {"target_language": "en"}})[0]
        # Non-empty dubbing_config is allowed when audio_task_type == "generate"
        assert can_downgrade_audio_model(
            target_m,
            params={
                "purpose": "voice",
                "audio_task_type": "generate",
                "dubbing_config": {"target_language": "en"},
            },
        )[0]
        # Video ref blocked
        assert not can_downgrade_audio_model(target_m, ref_video_count=1)[0]
        assert not can_downgrade_audio_model(target_m, params={"reference_videos": ["https://cdn.example.com/v1.mp4"]})[
            0
        ]
        assert not can_downgrade_audio_model(
            target_m, params={"reference_video_url": "https://cdn.example.com/v1.mp4"}
        )[0]
        # >3 audio refs blocked, <=3 allowed
        assert not can_downgrade_audio_model(target_m, ref_audio_count=4)[0]
        assert not can_downgrade_audio_model(
            target_m,
            params={
                "reference_audios": [
                    "https://cdn.example.com/a1.wav",
                    "https://cdn.example.com/a2.wav",
                    "https://cdn.example.com/a3.wav",
                    "https://cdn.example.com/a4.wav",
                ]
            },
        )[0]
        assert can_downgrade_audio_model(target_m, ref_audio_count=3, params={"purpose": "voice"})[0]
        # speaker:// and file:// URIs blocked in voice fields and reference_audios
        assert not can_downgrade_audio_model(target_m, params={"voice_id": "speaker://spk_99"})[0]
        assert not can_downgrade_audio_model(target_m, params={"voice_type": "file://abc123"})[0]
        assert not can_downgrade_audio_model(target_m, params={"speaker": "speaker://spk_02"})[0]
        assert not can_downgrade_audio_model(target_m, params={"voice": "file://local.wav"})[0]
        assert not can_downgrade_audio_model(target_m, params={"reference_audios": ["speaker://spk_ref"]})[0]
        assert not can_downgrade_audio_model(target_m, params={"reference_audios": ["file://f_ref"]})[0]
        # TI2A: voice (or default non-music/sfx) + image blocked; music/sfx + image allowed
        assert not can_downgrade_audio_model(target_m, ref_image_count=1, params={"purpose": "voice"})[0]
        assert not can_downgrade_audio_model(target_m, ref_image_count=1, params={})[0]
        assert not can_downgrade_audio_model(
            target_m,
            params={"purpose": "voice", "reference_image_url": "https://cdn.example.com/i.png"},
        )[0]
        assert not can_downgrade_audio_model(
            target_m,
            params={"image_url": "https://cdn.example.com/i.png"},
        )[0]
        assert can_downgrade_audio_model(target_m, ref_image_count=1, params={"purpose": "music"})[0]
        assert can_downgrade_audio_model(target_m, ref_image_count=1, params={"purpose": "sfx"})[0]

    # --- P1-2: sync_video_mode_params & can_downgrade_video_model ---
    p_edit = {
        "video_mode": "first_last",
        "first_frame_url": "https://cdn.example.com/ff.png",
        "last_frame_url": "https://cdn.example.com/lf.png",
        "omni_reference_task_type": "edit",
    }
    sync_video_mode_params(p_edit, {"omni_reference_task_type": "edit"})
    assert p_edit["video_mode"] == "edit"
    assert p_edit["omni_reference_task_type"] == "edit"
    assert "first_frame_url" not in p_edit
    assert "last_frame_url" not in p_edit

    p_auto = {
        "video_mode": "first_last",
        "first_frame": "https://cdn.example.com/ff.png",
        "omni_reference_task_type": "auto",
    }
    sync_video_mode_params(p_auto, {"omni_reference_task_type": "auto"})
    assert p_auto["video_mode"] == "reference"
    assert "first_frame" not in p_auto

    p_clear = {"video_mode": "edit", "omni_reference_task_type": None}
    sync_video_mode_params(p_clear, {"omni_reference_task_type": None})
    assert "omni_reference_task_type" not in p_clear
    assert p_clear["video_mode"] == "reference"

    p_ref = {
        "video_mode": "reference",
        "first_frame_url": "https://cdn.example.com/stale_ff.png",
        "last_frame": "https://cdn.example.com/stale_lf.png",
    }
    sync_video_mode_params(p_ref, {"video_mode": "reference"})
    assert "first_frame_url" not in p_ref
    assert "last_frame" not in p_ref

    # Explicit truthy frame in incoming_patch is NOT popped
    p_explicit_ff = {"video_mode": "reference", "first_frame_url": "https://cdn.example.com/explicit_ff.png"}
    sync_video_mode_params(p_explicit_ff, {"first_frame_url": "https://cdn.example.com/explicit_ff.png"})
    assert p_explicit_ff["first_frame_url"] == "https://cdn.example.com/explicit_ff.png"

    # can_downgrade_video_model MUST still block Seedance 2.0 pure-audio even with stale first_frame_url in
    # reference mode!
    ok_20_stale_ff, reason_20_stale = can_downgrade_video_model(
        "volcengine:doubao-seedance-2-0",
        ref_audio_count=1,
        params={
            "video_mode": "reference",
            "first_frame_url": "https://cdn.example.com/stale_ff.png",
        },
    )
    assert not ok_20_stale_ff
    assert "纯音频" in (reason_20_stale or "")
    # While in first_last mode, first_frame_url DOES count as a visual reference
    assert can_downgrade_video_model(
        "volcengine:doubao-seedance-2-0",
        ref_audio_count=1,
        params={
            "video_mode": "first_last",
            "first_frame_url": "https://cdn.example.com/real_ff.png",
        },
    )[0]

    # --- P1-4: _extract_dialogue_for_subtitle_fallback ---
    # 4a. Multi-line headers without quotes: [整体要求]\n...\n[台词]\n旁白：今天天气不错
    multiline_plain = "[整体要求]\n语速平稳，温暖自然\n[台词]\n旁白：今天天气不错"
    assert _extract_dialogue_for_subtitle_fallback(multiline_plain) == "今天天气不错"

    # 4b. [Background] with quoted SFX prose + [Timeline]
    bg_quote_script = "[Background]\n窗外传来轻柔的“沙沙”雨声\n[Timeline]\n[0.0s:3.0s] 旁白：“雨终于停了。”\n"
    out_bg = _extract_dialogue_for_subtitle_fallback(bg_quote_script, force_strip=True)
    assert out_bg == "雨终于停了。"
    assert "沙沙" not in out_bg

    # 4c. [Speakers] with quoted voice-tone adjective + [Timeline]
    spk_quote_script = (
        "[Speakers]\n小红：25岁女性，声线清脆带点“俏皮”的语气。\n[Timeline]\n[0.0s:2.5s] 小红：“欢迎光临！”\n"
    )
    out_spk = _extract_dialogue_for_subtitle_fallback(spk_quote_script, force_strip=True)
    assert out_spk == "欢迎光临！"
    assert "俏皮" not in out_spk

    # 4d. Untimestamped Tier-2 with meta prose quotes BEFORE real dialogue
    tier2_mixed = "[整体要求]\n风格沉稳\n[Background]\n窗外传来轻柔的“沙沙”雨声\n旁白：“你好”\n"
    out_t2_mix = _extract_dialogue_for_subtitle_fallback(tier2_mixed, force_strip=True)
    assert out_t2_mix == "你好"
    assert "沙沙" not in out_t2_mix
    assert "风格沉稳" not in out_t2_mix

    # --- Cross-stack Audio Mapping Parity ---
    aud_map = {
        "images": ["雨夜街景"],
        "videos": ["主角出场"],
        "audios": ["阿青音色", "老者音色"],
        "first_frame": None,
        "last_frame": None,
        "use_frame_roles": False,
    }
    aud_fmt = format_node_input_ref_mapping(aud_map, node_type="audio")
    assert "参考图=雨夜街景" in aud_fmt
    assert "参考视频=主角出场" in aud_fmt
    assert "@音频1=阿青音色" in aud_fmt
    assert "@音频2=老者音色" in aud_fmt
    assert "@图片1" not in aud_fmt
    assert "@视频1" not in aud_fmt

    vid_fmt = format_node_input_ref_mapping(aud_map)
    assert "@图片1=雨夜街景" in vid_fmt
    assert "@视频1=主角出场" in vid_fmt
    assert "@音频1=阿青音色" in vid_fmt

    # --- P2-1: user_credentials prefix normalization ---
    assert _extract_provider_prefix("bailian:happywan") == "dashscope"
    assert _extract_provider_prefix("bailian:happywan-prime") == "dashscope"
    assert _extract_provider_prefix("bailian-happywan") == "dashscope"
    assert _extract_provider_prefix("dashscope-happywan") == "dashscope"
    assert _extract_provider_prefix("dashscope-happywan-prime") == "dashscope"
    assert _extract_provider_prefix("happy-wan") == "dashscope"

    # --- P2-3: connection_validator video -> non-1.5 audio auto-upgrade guards ---
    src_vid = _make_node("v_src", "video", "源视频")
    src_aud = _make_node("a_src", "audio", "源音频")
    dst_aud_sep = _make_node(
        "a_dst_sep",
        "audio",
        "旧分轨",
        model="volcengine:seed-audio-1.0",
        params={"purpose": "separate"},
    )
    res_sep = validate_agent_connection(
        source=src_vid,
        target=dst_aud_sep,
        all_nodes=[src_vid, dst_aud_sep],
        all_edges=[],
    )
    assert not res_sep.ok
    assert "分轨" in (res_sep.reason or "")

    dst_aud_dub = _make_node(
        "a_dst_dub",
        "audio",
        "旧翻配",
        model="volcengine:seed-audio-1.0",
        params={"purpose": "dubbing"},
    )
    e_existing_aud = _make_edge("e_exist_aud", "a_src", "a_dst_dub")
    res_dub = validate_agent_connection(
        source=src_vid,
        target=dst_aud_dub,
        all_nodes=[src_vid, src_aud, dst_aud_dub],
        all_edges=[e_existing_aud],
    )
    assert not res_dub.ok
    assert "翻配" in (res_dub.reason or "")

    # Without existing audio, video -> non-1.5 dubbing audio still auto-upgrades cleanly
    res_dub_ok = validate_agent_connection(
        source=src_vid,
        target=dst_aud_dub,
        all_nodes=[src_vid, dst_aud_dub],
        all_edges=[],
    )
    assert res_dub_ok.ok
    assert res_dub_ok.upgrade_target_model == SEED_AUDIO_1_5_UPGRADE_MODEL


@pytest.mark.asyncio
async def test_convergence_approve_audio_guard_seedance20_draft_sandbox_blackboard_and_p2_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _fake_lock(*_a: Any, **_kw: Any) -> str:
        return "lock-conv"

    async def _fake_release(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_release)
    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _noop_pub)

    storage = _make_storage(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'convergence.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    seen_vid_reqs: list[VideoGenerationRequest] = []
    next_meta: dict[str, Any] = {}

    class _MockSeedance20Prov:
        provider_name = "volcengine"

        async def generate_video(
            self, req: VideoGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            seen_vid_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                vendor_task_id="cgt-conv-1",
                metadata=dict(next_meta),
            )

    class _MockHappyWanProv:
        provider_name = "dashscope"

        async def generate_video(
            self, req: VideoGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            seen_vid_reqs.append(req)
            return MediaGenerationResult(
                provider="dashscope",
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                vendor_task_id="hw-conv-1",
                metadata=dict(next_meta),
            )

    cloud_reg = ModelRegistry(
        Settings(
            volcengine_ark_api_key="ark-conv",
            dashscope_api_key="sk-hw-conv",
            dashscope_base_url="https://llm-conv.cn-beijing.maas.aliyuncs.com",
        )
    )

    def _resolve_vid(spec: str | None = None) -> tuple[Any, str]:
        s = (spec or "").lower()
        if "happywan" in s or "happy-wan" in s or s.startswith(("dashscope:", "bailian:")):
            return _MockHappyWanProv(), "happywan"
        if "2-0" in s or "2.0" in s:
            return _MockSeedance20Prov(), ("doubao-seedance-2-0-fast" if "fast" in s else "doubao-seedance-2-0")
        if "flash" in s:
            return _MockSeedance20Prov(), "doubao-seedance-2-5-flash"
        return _MockSeedance20Prov(), "doubao-seedance-2-5-260628"

    monkeypatch.setattr(cloud_reg, "resolve_video", _resolve_vid)
    sandbox_reg = ModelRegistry(Settings())

    async def _fake_approve(**kwargs: Any) -> list[str]:
        return list(kwargs.get("approved_task_ids") or [])

    monkeypatch.setattr("app.api.v1.runs.approve_run_pending_generations", _fake_approve)
    app.dependency_overrides[get_db] = _override_get_db

    try:
        async with maker() as db:
            user = User(
                id="usr_conv",
                email="conv@lumen.test",
                username="conv_user",
                nickname="收敛测试用户",
                password_hash=hash_password("Pass12345!"),
            )
            apply_user_credentials_patch(
                user,
                {
                    "deepseek_api_key": "sk-ds-conv",
                    "volcengine_ark_api_key": "ark-conv",
                    "volcengine_speech_api_key": "sp-conv",
                },
            )
            cvs = Canvas(
                id="cvs_conv",
                user_id="usr_conv",
                title="收敛测试画布",
                settings={
                    "production_bible": {"default_ratio": "16:9"},
                    "character_cards": [
                        {
                            "id": "char_c1",
                            "name": "林青",
                            "ark_asset_id": "asset://asset-20260402-linqing",
                            "reference_image_urls": ["https://cdn.example.com/linqing.png"],
                            "description": "白衣剑客",
                        }
                    ],
                },
            )
            # Nodes for /approve audio downgrade guard
            up_vid = CanvasNode(
                id="c_up_v",
                canvas_id="cvs_conv",
                node_type="video",
                title="上游镜头",
                status="done",
                output={"url": "https://cdn.example.com/up_v.mp4"},
            )
            up_img = CanvasNode(
                id="c_up_i",
                canvas_id="cvs_conv",
                node_type="image",
                title="上游场景图",
                status="done",
                output={"url": "https://cdn.example.com/up_i.png"},
            )
            up_auds = [
                CanvasNode(
                    id=f"c_up_a{i}",
                    canvas_id="cvs_conv",
                    node_type="audio",
                    title=f"音色{i}",
                    status="done",
                    output={"url": f"https://cdn.example.com/up_a{i}.wav"},
                )
                for i in range(4)
            ]
            n_aud_dub = CanvasNode(
                id="c_aud_dub",
                canvas_id="cvs_conv",
                node_type="audio",
                title="翻配节点",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "dubbing", "audio_task_type": "dubbing"},
                },
            )
            n_aud_vref = CanvasNode(
                id="c_aud_vref",
                canvas_id="cvs_conv",
                node_type="audio",
                title="视频配音节点",
                config={"model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}", "params": {"purpose": "voice"}},
            )
            n_aud_4ref = CanvasNode(
                id="c_aud_4ref",
                canvas_id="cvs_conv",
                node_type="audio",
                title="四音色节点",
                config={"model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}", "params": {"purpose": "voice"}},
            )
            n_aud_spk = CanvasNode(
                id="c_aud_spk",
                canvas_id="cvs_conv",
                node_type="audio",
                title="专属音色节点",
                config={
                    "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
                    "params": {"purpose": "voice", "voice_id": "speaker://spk_007"},
                },
            )
            n_aud_ti2a = CanvasNode(
                id="c_aud_ti2a",
                canvas_id="cvs_conv",
                node_type="audio",
                title="看图配音节点",
                config={"model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}", "params": {"purpose": "voice"}},
            )
            # Nodes for P1-2, P1-3, P2-1, P2-2, P2-4
            n_vid_20 = CanvasNode(
                id="c_vid_20",
                canvas_id="cvs_conv",
                node_type="video",
                title="Seedance20草稿测试",
            )
            n_vid_sb = CanvasNode(
                id="c_vid_sb",
                canvas_id="cvs_conv",
                node_type="video",
                title="沙盒模型对齐",
            )
            n_vid_up = CanvasNode(
                id="c_vid_up",
                canvas_id="cvs_conv",
                node_type="video",
                title="升清保留画幅",
                status="done",
                output={"ratio": "9:16", "duration": 7},
            )
            n_vid_p22 = CanvasNode(
                id="c_vid_p22",
                canvas_id="cvs_conv",
                node_type="video",
                title="角色首尾帧带参考图",
                config={"params": {"video_mode": "first_last"}},
            )
            n_vid_bb = CanvasNode(
                id="c_vid_bb",
                canvas_id="cvs_conv",
                node_type="video",
                title="黑板模式展示",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "params": {
                        "video_mode": "first_last",
                        "omni_reference_task_type": "edit",
                        "first_frame_url": "https://cdn.example.com/stale_ff.png",
                    },
                },
            )
            n_vid_gen = CanvasNode(
                id="c_vid_gen",
                canvas_id="cvs_conv",
                node_type="video",
                title="工具同步视频模式",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "params": {
                        "video_mode": "first_last",
                        "first_frame_url": "https://cdn.example.com/old_ff.png",
                    },
                },
            )
            run_aud = AgentRun(
                id="run_conv_aud",
                canvas_id="cvs_conv",
                goal="收敛审批音频降级拦截测试",
                status="waiting_approval",
                state={
                    "run_config": {"requester_user_id": "usr_conv"},
                    "waiting_approval_task_ids": [
                        "t_aud_dub",
                        "t_aud_vref",
                        "t_aud_4ref",
                        "t_aud_spk",
                        "t_aud_ti2a",
                    ],
                },
            )
            tasks_aud = [
                TaskItem(
                    id="t_aud_dub",
                    run_id="run_conv_aud",
                    canvas_id="cvs_conv",
                    target_node_id="c_aud_dub",
                    title="翻配节点",
                    instruction="生成音频",
                    assigned_agent="audio_agent",
                    status="pending",
                    result_payload={"awaiting_approval": True, "modality": "audio", "params": {}},
                ),
                TaskItem(
                    id="t_aud_vref",
                    run_id="run_conv_aud",
                    canvas_id="cvs_conv",
                    target_node_id="c_aud_vref",
                    title="视频配音节点",
                    instruction="生成音频",
                    assigned_agent="audio_agent",
                    status="pending",
                    result_payload={"awaiting_approval": True, "modality": "audio", "params": {}},
                ),
                TaskItem(
                    id="t_aud_4ref",
                    run_id="run_conv_aud",
                    canvas_id="cvs_conv",
                    target_node_id="c_aud_4ref",
                    title="四音色节点",
                    instruction="生成音频",
                    assigned_agent="audio_agent",
                    status="pending",
                    result_payload={
                        "awaiting_approval": True,
                        "modality": "audio",
                        "params": {"reference_audios": ["https://cdn.example.com/up_a0.wav"]},
                    },
                ),
                TaskItem(
                    id="t_aud_spk",
                    run_id="run_conv_aud",
                    canvas_id="cvs_conv",
                    target_node_id="c_aud_spk",
                    title="专属音色节点",
                    instruction="生成音频",
                    assigned_agent="audio_agent",
                    status="pending",
                    result_payload={"awaiting_approval": True, "modality": "audio", "params": {}},
                ),
                TaskItem(
                    id="t_aud_ti2a",
                    run_id="run_conv_aud",
                    canvas_id="cvs_conv",
                    target_node_id="c_aud_ti2a",
                    title="看图配音节点",
                    instruction="生成音频",
                    assigned_agent="audio_agent",
                    status="pending",
                    result_payload={"awaiting_approval": True, "modality": "audio", "params": {}},
                ),
            ]
            db.add_all(
                [
                    user,
                    cvs,
                    up_vid,
                    up_img,
                    *up_auds,
                    n_aud_dub,
                    n_aud_vref,
                    n_aud_4ref,
                    n_aud_spk,
                    n_aud_ti2a,
                    n_vid_20,
                    n_vid_sb,
                    n_vid_up,
                    n_vid_p22,
                    n_vid_bb,
                    n_vid_gen,
                    run_aud,
                    *tasks_aud,
                    CanvasEdge(
                        id="ec_vref", canvas_id="cvs_conv", source_node_id="c_up_v", target_node_id="c_aud_vref"
                    ),
                    *[
                        CanvasEdge(
                            id=f"ec_a4_{i}",
                            canvas_id="cvs_conv",
                            source_node_id=f"c_up_a{i}",
                            target_node_id="c_aud_4ref",
                        )
                        for i in range(4)
                    ],
                    CanvasEdge(
                        id="ec_ti2a", canvas_id="cvs_conv", source_node_id="c_up_i", target_node_id="c_aud_ti2a"
                    ),
                    CanvasEdge(
                        id="ec_p22_ref",
                        canvas_id="cvs_conv",
                        source_node_id="c_up_i",
                        target_node_id="c_vid_p22",
                        edge_meta={"slot": "reference"},
                    ),
                ]
            )
            await db.commit()

        # 1) P1-1 HTTP /approve rejects ALL 5 Audio 1.5 -> 1.0 downgrade cases with HTTP 400!
        token = create_access_token("usr_conv")
        headers = {"Authorization": f"Bearer {token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            for tid, expected_kw in (
                ("t_aud_dub", "翻配"),
                ("t_aud_vref", "参考视频"),
                ("t_aud_4ref", "最多 3 段"),
                ("t_aud_spk", "speaker://"),
                ("t_aud_ti2a", "TI2A"),
            ):
                resp = await client.post(
                    "/api/v1/canvases/cvs_conv/runs/run_conv_aud/approve",
                    headers=headers,
                    json={
                        "approved_task_ids": [tid],
                        "task_models": {tid: "volcengine:seed-audio-1.0"},
                    },
                )
                assert resp.status_code == 400, f"Expected 400 for {tid}, got {resp.status_code}: {resp.text}"
                assert expected_kw in resp.json()["detail"]

            # Keeping Seed Audio 1.5 succeeds (HTTP 200)
            resp_ok = await client.post(
                "/api/v1/canvases/cvs_conv/runs/run_conv_aud/approve",
                headers=headers,
                json={
                    "approved_task_ids": ["t_aud_dub"],
                    "task_models": {"t_aud_dub": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}"},
                },
            )
            assert resp_ok.status_code == 200

        async with maker() as db:
            n_vid_20 = await db.get(CanvasNode, "c_vid_20")
            n_vid_sb = await db.get(CanvasNode, "c_vid_sb")
            n_vid_up = await db.get(CanvasNode, "c_vid_up")
            n_vid_p22 = await db.get(CanvasNode, "c_vid_p22")
            n_vid_gen = await db.get(CanvasNode, "c_vid_gen")
            assert n_vid_20 and n_vid_sb and n_vid_up and n_vid_p22 and n_vid_gen

            # 2) P1-3: Seedance 2.0 is_draft=True + resolution="720p" MUST NOT coerce to "480p" (cloud & sandbox)!
            next_meta.clear()
            out_20_cloud = await execute_node_directly(
                db=db,
                node=n_vid_20,
                prompt="雨夜街道慢镜头",
                models=cloud_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-0",
                params={"is_draft": True, "resolution": "720p"},
                requester_user_id="usr_conv",
            )
            assert out_20_cloud["is_draft"] is False
            assert out_20_cloud["resolution"] == "720p"
            assert seen_vid_reqs[-1].resolution == "720p"

            out_20_sb = await execute_node_directly(
                db=db,
                node=n_vid_sb,
                prompt="雨夜街道沙盒",
                models=sandbox_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-0",
                params={"is_draft": True, "resolution": "720p", "duration": -1},
                allow_sandbox=True,
                requester_user_id="usr_conv",
            )
            assert out_20_sb["is_draft"] is False
            assert out_20_sb["resolution"] == "720p"
            assert out_20_sb["output_format"] == "mp4"
            assert out_20_sb["duration"] == 5

            # Sandbox parity: Flash clamps 1080p -> 720p, HappyWan clamps 4k -> 1080p & mov -> mp4
            out_fl_sb = await execute_node_directly(
                db=db,
                node=n_vid_sb,
                prompt="Flash沙盒",
                models=sandbox_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-flash",
                params={"resolution": "1080p"},
                allow_sandbox=True,
                requester_user_id="usr_conv",
            )
            assert out_fl_sb["is_draft"] is False
            assert out_fl_sb["resolution"] == "720p"

            out_hw_sb = await execute_node_directly(
                db=db,
                node=n_vid_sb,
                prompt="HappyWan沙盒",
                models=sandbox_reg,
                storage=storage,
                model_spec="bailian-happywan",
                params={"resolution": "4k", "output_format": "mov"},
                allow_sandbox=True,
                requester_user_id="usr_conv",
            )
            assert out_hw_sb["is_draft"] is False
            assert out_hw_sb["resolution"] == "1080p"
            assert out_hw_sb["output_format"] == "mp4"

            # 3) P2-1: direct_runner recognizes `bailian-happywan` / `dashscope-happywan` as DashScope cloud video
            next_meta.clear()
            out_hw_alias = await execute_node_directly(
                db=db,
                node=n_vid_20,
                prompt="百炼别名测试",
                models=cloud_reg,
                storage=storage,
                model_spec="bailian-happywan",
                params={"resolution": "4k"},
                requester_user_id="usr_conv",
            )
            assert out_hw_alias["resolution"] == "1080p"
            assert seen_vid_reqs[-1].model_id == "happywan"

            # 4) P2-4: Step-2 draft_task_id preserves prev_output["ratio"] when vid_meta & params omit ratio!
            next_meta.clear()
            out_up_prev_ratio = await execute_node_directly(
                db=db,
                node=n_vid_up,
                prompt="",
                models=cloud_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={"draft_task_id": "cgt-draft-ratio-1", "resolution": "1080p"},
                requester_user_id="usr_conv",
            )
            assert out_up_prev_ratio["ratio"] == "9:16"
            assert out_up_prev_ratio["duration"] == 7

            # 5) P2-2: first_last with slotted_ref_images + ark_asset_id character card skips live URL resolution!
            live_calls_p22 = 0

            async def _spy_live_p22(*_a: Any, **_kw: Any) -> list[str]:
                nonlocal live_calls_p22
                live_calls_p22 += 1
                return ["https://cdn.example.com/linqing.png"]

            monkeypatch.setattr(
                "app.orchestration.direct_runner.resolve_character_card_live_urls",
                _spy_live_p22,
            )
            next_meta.clear()
            await execute_node_directly(
                db=db,
                node=n_vid_p22,
                prompt="林青挥剑",
                models=cloud_reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={"video_mode": "first_last"},
                requester_user_id="usr_conv",
            )
            assert live_calls_p22 == 0

            # 6) P1-2 + Cross-stack audio mapping in blackboard (`context.py`)
            loaded_cvs_conv = await db.get(Canvas, "cvs_conv")
            assert loaded_cvs_conv is not None
            bb_conv, _, _ = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=loaded_cvs_conv,
                canvas_id="cvs_conv",
                thread_id=None,
                selected_node_ids=["c_vid_bb", "c_aud_vref", "c_aud_ti2a"],
                focus_text="",
                character_cards=list((loaded_cvs_conv.settings or {}).get("character_cards") or []),
            )
            bb_vid_line = next(ln for ln in bb_conv.splitlines() if "黑板模式展示" in ln)
            assert "模式:edit" in bb_vid_line
            assert "首尾帧" not in bb_vid_line
            bb_aud_v_line = next(ln for ln in bb_conv.splitlines() if "视频配音节点" in ln)
            bb_aud_i_line = next(ln for ln in bb_conv.splitlines() if "看图配音节点" in ln)
            assert "参考视频=上游镜头" in bb_aud_v_line
            assert "@视频1" not in bb_aud_v_line
            assert "参考图=上游场景图" in bb_aud_i_line
            assert "@图片1" not in bb_aud_i_line

            # 7) P1-2: generation_tools manual mode syncs video mode & pops stale first_frame_url
            aliases_conv = AliasRegistry([n_vid_gen])
            deps_conv = AgentDeps(
                db=db,
                canvas_id="cvs_conv",
                thread_id="thd_conv",
                run_id="",
                goal="将视频节点切换为全能参考模式",
                models=cloud_reg,
                storage=storage,
                aliases=aliases_conv,
                cost=RunCostTracker(budget_cny=100.0),
                generation_mode="manual",
                requester_user_id="usr_conv",
            )
            gen_msg = await generate(
                _dummy_ctx(deps_conv),
                items=[
                    {
                        "target": aliases_conv.alias_of(n_vid_gen.id),
                        "prompt": "参考主体运动",
                        "params": {"video_mode": "reference"},
                    }
                ],
            )
            assert "手动" in gen_msg
            await db.refresh(n_vid_gen)
            assert (n_vid_gen.config or {}).get("params", {}).get("video_mode") == "reference"
            assert "first_frame_url" not in ((n_vid_gen.config or {}).get("params") or {})
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
