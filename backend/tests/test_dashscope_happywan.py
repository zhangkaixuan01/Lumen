"""End-to-end unit tests for Alibaba Cloud Bailian HappyWan (`dashscope`) integration."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.serializers import (
    enforce_economy_tier_model_guard,
    normalize_node_model_spec,
    resolve_smart_default_node_model,
)
from app.core.config import Settings
from app.core.pricing import estimate_generation_cost_cny
from app.core.user_credentials import (
    apply_user_credentials_patch,
    assert_registry_can_generate,
    read_user_credentials,
    registry_for_user,
    require_user_credentials_for_generation,
)
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.user import User
from app.providers.base import VideoGenerationRequest
from app.providers.dashscope.video import (
    DashScopeVideoProvider,
    probe_dashscope_connection,
    resolve_dashscope_base_url,
)
from app.providers.registry import ModelRegistry, get_registry_for_credentials


def test_resolve_dashscope_base_url_normalization_and_ssrf_guard() -> None:
    assert resolve_dashscope_base_url("llm-abc123def") == "https://llm-abc123def.cn-beijing.maas.aliyuncs.com"
    assert (
        resolve_dashscope_base_url("llm-abc123.ap-southeast-1.maas.aliyuncs.com")
        == "https://llm-abc123.ap-southeast-1.maas.aliyuncs.com"
    )
    assert (
        resolve_dashscope_base_url(
            "https://llm-abc123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis"
        )
        == "https://llm-abc123.cn-beijing.maas.aliyuncs.com"
    )
    assert resolve_dashscope_base_url("") == ""

    with pytest.raises(ValueError, match="本机"):
        resolve_dashscope_base_url("https://localhost/api")
    with pytest.raises(ValueError, match="内网"):
        resolve_dashscope_base_url("http://127.0.0.1:8000")
    with pytest.raises(ValueError, match="内网"):
        resolve_dashscope_base_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(ValueError, match="https://"):
        resolve_dashscope_base_url("http://llm-abc123.cn-beijing.maas.aliyuncs.com")
    with pytest.raises(ValueError, match="maas.aliyuncs.com"):
        resolve_dashscope_base_url("https://evil.example.com/api")
    with pytest.raises(ValueError, match="dashscope.aliyuncs.com"):
        resolve_dashscope_base_url("https://dashscope.aliyuncs.com")


def test_happywan_build_create_payload_modes_and_guardrails() -> None:
    settings = Settings(
        dashscope_api_key="sk-test-bailian",
        dashscope_base_url="llm-demo123",
    )
    prov = DashScopeVideoProvider(settings)

    # 1. Text-to-video long duration (30s, 1080p)
    p_t2v = prov.build_create_payload(
        VideoGenerationRequest(
            model_id="happywan",
            prompt="航拍雪山日出，云海翻涌",
            ratio="16:9",
            duration_seconds=30,
            resolution="1080p",
            generate_audio=True,
            return_last_frame=True,
            watermark=False,
        )
    )
    assert p_t2v["model"] == "happywan"
    assert p_t2v["input"] == {"prompt": "航拍雪山日出，云海翻涌"}
    assert p_t2v["parameters"] == {
        "reference_task_type": "auto",
        "resolution": "1080P",
        "ratio": "16:9",
        "duration": 30,
        "audio": True,
        "watermark": False,
        "return_last_frame": True,
    }

    # 2. First/Last frame forces reference_task_type="auto" & ratio="adaptive" and drops conflicting refs
    p_fl = prov.build_create_payload(
        VideoGenerationRequest(
            model_id="happywan-prime",
            prompt="角色缓缓转身",
            first_frame_url="https://cdn.example.com/first.jpg",
            last_frame_url="https://cdn.example.com/last.jpg",
            reference_image_urls=["https://cdn.example.com/ignored.jpg"],
            omni_reference_task_type="reference",
            ratio="16:9",
            duration_seconds=8,
            resolution="720p",
        )
    )
    assert p_fl["input"]["media"] == [
        {"type": "first_frame", "url": "https://cdn.example.com/first.jpg"},
        {"type": "last_frame", "url": "https://cdn.example.com/last.jpg"},
    ]
    assert p_fl["parameters"]["reference_task_type"] == "auto"
    assert p_fl["parameters"]["ratio"] == "adaptive"

    # 3. Omni-modal reference mode
    p_omni = prov.build_create_payload(
        VideoGenerationRequest(
            model_id="happywan",
            prompt="图1主角在视频1街头说话，配合音频1配音",
            reference_image_urls=["https://cdn.example.com/r1.png"],
            reference_video_urls=["https://cdn.example.com/v1.mp4"],
            reference_audio_urls=["https://cdn.example.com/a1.mp3"],
            omni_reference_task_type="reference",
            ratio="9:16",
            duration_seconds=15,
            resolution="720p",
            params={"seed": 42, "prompt_extend": False},
        )
    )
    assert p_omni["input"]["media"] == [
        {"type": "reference_image", "url": "https://cdn.example.com/r1.png"},
        {"type": "reference_video", "url": "https://cdn.example.com/v1.mp4"},
        {"type": "reference_audio", "url": "https://cdn.example.com/a1.mp3"},
    ]
    assert p_omni["parameters"]["reference_task_type"] == "reference"
    assert p_omni["parameters"]["seed"] == 42
    assert p_omni["parameters"]["prompt_extend"] is False

    # 4. Edit mode requires reference_video and forces adaptive ratio + duration=-1
    with pytest.raises(ValueError, match="参考视频"):
        prov.build_create_payload(
            VideoGenerationRequest(
                model_id="happywan",
                prompt="替换为雪天",
                omni_reference_task_type="edit",
            )
        )
    p_edit = prov.build_create_payload(
        VideoGenerationRequest(
            model_id="happywan",
            prompt="将背景替换为赛博朋克霓虹雨夜",
            reference_video_urls=["https://cdn.example.com/v1.mp4"],
            omni_reference_task_type="edit",
            ratio="16:9",
            duration_seconds=10,
            draft=True,
        )
    )
    assert p_edit["parameters"]["reference_task_type"] == "edit"
    assert p_edit["parameters"]["ratio"] == "adaptive"
    assert p_edit["parameters"]["duration"] == -1
    assert p_edit["parameters"]["resolution"] == "480P"


@pytest.mark.asyncio
async def test_happywan_generate_video_async_polling_and_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []
    poll_count = 0

    class _FakeResp:
        def __init__(self, status_code: int, data: dict[str, Any]) -> None:
            self.status_code = status_code
            self._data = data
            self.text = str(data)

        def json(self) -> dict[str, Any]:
            return self._data

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
            calls.append(("POST", url, headers))
            assert headers["X-DashScope-Async"] == "enable"
            assert headers["Authorization"] == "Bearer sk-test-key"
            assert json["model"] == "happywan"
            return _FakeResp(200, {"output": {"task_id": "hw_task_001", "task_status": "PENDING"}})

        async def get(self, url: str, *, headers: dict[str, str]) -> _FakeResp:
            nonlocal poll_count
            calls.append(("GET", url, headers))
            if "00000000-0000-0000-0000-000000000000" in url:
                return _FakeResp(
                    400, {"request_id": "req_probe_1", "code": "InvalidParameter", "message": "task_id invalid"}
                )
            poll_count += 1
            if poll_count == 1:
                return _FakeResp(200, {"output": {"task_id": "hw_task_001", "task_status": "RUNNING"}})
            return _FakeResp(
                200,
                {
                    "request_id": "req_done_1",
                    "output": {
                        "task_id": "hw_task_001",
                        "task_status": "SUCCEEDED",
                        "video_url": "https://oss.example.com/happywan_out.mp4",
                        "last_frame_url": "https://oss.example.com/happywan_last.jpg",
                    },
                    "usage": {"duration": 15},
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    settings = Settings(dashscope_api_key="sk-test-key", dashscope_base_url="llm-ws123")
    reg = ModelRegistry(settings)
    prov, mid = reg.resolve_video("dashscope:happywan")
    assert prov.provider_name == "dashscope"
    assert mid == "happywan"

    res = await prov.generate_video(
        VideoGenerationRequest(
            model_id=mid,
            prompt="城市夜景延时摄影",
            duration_seconds=15,
            resolution="720p",
            return_last_frame=True,
        ),
        poll_interval_seconds=0.01,
    )
    assert res.provider == "dashscope"
    assert res.media_url == "https://oss.example.com/happywan_out.mp4"
    assert res.vendor_task_id == "hw_task_001"
    assert res.extra_media_urls == ["https://oss.example.com/happywan_last.jpg"]
    assert res.metadata["last_frame_url"] == "https://oss.example.com/happywan_last.jpg"
    assert (
        calls[0][1]
        == "https://llm-ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis"
    )
    assert calls[1][1] == "https://llm-ws123.cn-beijing.maas.aliyuncs.com/api/v1/tasks/hw_task_001"

    # Probe generic domain rejected upfront
    bad_probe = await probe_dashscope_connection("sk-test-key", "https://dashscope.aliyuncs.com")
    assert bad_probe["ok"] is False
    assert bad_probe["status"] == "invalid_endpoint"

    # Probe workspace domain succeeds on DashScope JSON 400 InvalidParameter
    good_probe = await probe_dashscope_connection("sk-test-key", "llm-ws123")
    assert good_probe["ok"] is True
    assert good_probe["status"] == "available"
    assert good_probe["resolved_base_url"] == "https://llm-ws123.cn-beijing.maas.aliyuncs.com"


def test_happywan_credentials_pricing_routing_and_connection_limits() -> None:
    # 1. Per-user credentials isolate DashScope key + endpoint cleanly without requiring Ark key
    user = User(id="u_hw", username="u_hw", nickname="u_hw", password_hash="x")
    apply_user_credentials_patch(
        user,
        {
            "dashscope_api_key": "sk-bailian-secret",
            "dashscope_endpoint": "llm-space99",
        },
    )
    creds = read_user_credentials(user)
    assert creds["dashscope_api_key"] == "sk-bailian-secret"
    assert creds["dashscope_endpoint"] == "llm-space99"

    # HappyWan succeeds without volcengine_ark_api_key
    require_user_credentials_for_generation(user, modality="video", model_spec="dashscope:happywan")
    user_reg = registry_for_user(user)
    assert_registry_can_generate(user_reg, modality="video", model_spec="dashscope:happywan-prime")

    # Seedance still requires volcengine_ark_api_key
    with pytest.raises(HTTPException) as exc_ark:
        require_user_credentials_for_generation(
            user, modality="video", model_spec="volcengine:doubao-seedance-2-5-260628"
        )
    assert exc_ark.value.status_code == 400

    # Missing endpoint blocks HappyWan clearly
    reg_no_ep = get_registry_for_credentials(dashscope_api_key="sk-only")
    with pytest.raises(RuntimeError, match="业务空间"):
        assert_registry_can_generate(reg_no_ep, modality="video", model_spec="dashscope:happywan")

    # 2. Pricing matches official Bailian per-second rates
    assert estimate_generation_cost_cny("video", "dashscope:happywan", {"duration": 10, "resolution": "480p"}) == (
        3.0,
        False,
    )
    assert estimate_generation_cost_cny("video", "dashscope:happywan", {"duration": 10, "resolution": "720p"}) == (
        6.0,
        False,
    )
    assert estimate_generation_cost_cny("video", "dashscope:happywan", {"duration": 45, "resolution": "1080p"}) == (
        54.0,
        False,
    )
    assert estimate_generation_cost_cny(
        "video", "dashscope:happywan-prime", {"duration": 10, "resolution": "720p"}
    ) == (9.0, False)
    assert estimate_generation_cost_cny(
        "video", "dashscope:happywan-prime", {"duration": 10, "resolution": "1080p"}
    ) == (18.0, False)

    # 3. Shorthands, registry alias resolution, smart routing & economy guard
    assert normalize_node_model_spec("video", "happywan") == ("dashscope:happywan", None)
    assert normalize_node_model_spec("video", "happy-wan-prime") == ("dashscope:happywan-prime", None)
    assert normalize_node_model_spec("video", "bailian:happywan") == ("dashscope:happywan", None)
    prov_alias, mid_alias = user_reg.resolve_video("bailian:happywan-prime")
    assert prov_alias.provider_name == "dashscope"
    assert mid_alias == "happywan-prime"
    assert resolve_smart_default_node_model("video", user_text="请用 happywan 生成 20 秒宣传片") == "dashscope:happywan"
    assert resolve_smart_default_node_model("video", user_text="请用阿里云百炼生成视频") == "dashscope:happywan"
    assert (
        resolve_smart_default_node_model("video", user_text="用 happywan prime 极速出一条视频")
        == "dashscope:happywan-prime"
    )
    # Negation guard: "不要用 HappyWan" must NOT route to HappyWan
    assert not resolve_smart_default_node_model(
        "video", user_text="不要用 HappyWan，用 Seedance 生成一条视频", dashscope_enabled=True, ark_enabled=True
    ).startswith("dashscope:")
    # Provider-aware routing: >30s single-shot video & bailian-only user auto-route to HappyWan;
    # <=30s (e.g. 20s) and adaptive (-1) stay on Seedance 2.5 when Ark is enabled!
    assert (
        resolve_smart_default_node_model(
            "video", user_text="生成一段35秒科幻短片", params={"duration": 35}, dashscope_enabled=True, ark_enabled=True
        )
        == "dashscope:happywan"
    )
    assert not resolve_smart_default_node_model(
        "video", user_text="生成一段20秒科幻短片", params={"duration": 20}, dashscope_enabled=True, ark_enabled=True
    ).startswith("dashscope:")
    assert not resolve_smart_default_node_model(
        "video", user_text="生成一段智能时长科幻短片", params={"duration": -1}, dashscope_enabled=True, ark_enabled=True
    ).startswith("dashscope:")
    assert (
        resolve_smart_default_node_model(
            "video", user_text="生成一段5秒短片", params={"duration": 5}, dashscope_enabled=True, ark_enabled=False
        )
        == "dashscope:happywan"
    )
    # Economy guard must NEVER cross-provider hijack DashScope -> Volcengine
    assert enforce_economy_tier_model_guard(
        "video",
        "dashscope:happywan",
        media_tier="economy",
        user_text="直接生成",
        params={"duration": 5},
    ) == ("dashscope:happywan", False)
    assert enforce_economy_tier_model_guard(
        "video",
        "dashscope:happywan-prime",
        media_tier="economy",
        user_text="生成一条5秒视频",
        params={"duration": 5},
    ) == ("dashscope:happywan", True)
    assert enforce_economy_tier_model_guard(
        "video",
        "dashscope:happywan-prime",
        media_tier="economy",
        user_text="用 happywan prime 生成",
        params={"duration": 5},
    ) == ("dashscope:happywan-prime", False)

    # 4. Connection validator honors HappyWan's 50-image omni limit while enforcing first_last mutual exclusion
    hw_target = CanvasNode(
        id="n_vid_hw",
        canvas_id="c1",
        node_type="video",
        title="HappyWan 节点",
        config={"model": "dashscope:happywan", "params": {"video_mode": "reference"}},
    )
    existing_imgs = [CanvasNode(id=f"img_{i}", canvas_id="c1", node_type="image", title=f"图{i}") for i in range(8)]
    existing_edges = [
        CanvasEdge(
            id=f"edg_{i}",
            canvas_id="c1",
            source_node_id=f"img_{i}",
            target_node_id="n_vid_hw",
            edge_meta={"slot": "reference"},
        )
        for i in range(7)
    ]
    # 8th reference image succeeds on HappyWan (> Seedance 6-image cap)
    res_ok = validate_agent_connection(
        source=existing_imgs[7],
        target=hw_target,
        requested_slot="reference",
        all_nodes=[hw_target, *existing_imgs],
        all_edges=existing_edges,
    )
    assert res_ok.ok is True
    assert res_ok.resolved_slot == "reference"

    # First frame still mutually exclusive with reference edges
    res_conflict = validate_agent_connection(
        source=existing_imgs[7],
        target=hw_target,
        requested_slot="first_frame",
        all_nodes=[hw_target, *existing_imgs],
        all_edges=existing_edges,
    )
    assert res_conflict.ok is False
    assert "HappyWan" in (res_conflict.reason or "")
