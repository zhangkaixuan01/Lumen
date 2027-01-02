"""Exercise the quote, actual wire payload, poll and meter as one offline contract."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from app.agents.model_policy import clamp_video_params_for_model
from app.core.config import Settings
from app.core.pricing import calculate_actual_cost_cny, estimate_generation_cost_cny
from app.orchestration.video_pricing import reference_video_context
from app.providers.base import VideoGenerationRequest
from app.providers.kling.video import KlingVideoProvider
from app.providers.minimax.video import MiniMaxVideoProvider

KLING = "kling:kling-4.5-preview"


def test_quotes_only_live_drive_edges_with_longest_duration():
    inputs = reference_video_context(
        [
            ("v", "s1", {"slot": "audio_drive"}, 7750, "audio"),
            ("v", "s2", {"slot": "audio_drive"}, 12.5, "audio"),
            ("v", "s3", {"slot": "reference"}, 15, "audio"),
            ("v", "s4", {"slot": "audio_drive", "relation": "derived"}, 20, "audio"),
            ("v", "s5", {"slot": "last_frame"}, 20, "video"),
            ("pending", "s6", {"slot": "audio_drive"}, None, "audio"),
        ]
    )
    assert inputs == {"v": {"audio_drive_duration": 12.5}, "pending": {"audio_drive_duration": 0}}
    assert reference_video_context([("v", "s3", {"slot": "reference"}, 15, "audio")]) == {
        "v": {"has_audio_reference": True}
    }
    assert reference_video_context([("v", "s3", {"relation": "derived"}, 15, "audio")]) == {}
    for target, seconds in [("v", 12.5), ("pending", 5)]:
        quote = estimate_generation_cost_cny(
            "video", "dashscope:wan2.2-s2v", {"resolution": "720p", "duration": 20, **inputs[target]}
        )
        assert quote[0] == pytest.approx(0.93 * seconds)


def prepare(monkeypatch, provider, *, fallback=False, duration=None):
    submitted = []
    polls = []

    async def wire(req):
        if req.method == "POST":
            submitted.append(json.loads(req.content))
            if fallback and len(submitted) == 1:
                return httpx.Response(404, json={"code": 404})
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "job"}})
        polls.append(req.url.path)
        video = {"url": "https://example.invalid/media", "duration": duration}
        if isinstance(provider, MiniMaxVideoProvider):
            return httpx.Response(200, json={"status": "Success", "content": video, "base_resp": {"status_code": 0}})
        return httpx.Response(
            200,
            json={"code": 0, "data": {"task_id": "job", "task_status": "succeed", "task_result": {"videos": [video]}}},
        )

    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False) as http:
            yield http

    monkeypatch.setattr(provider, "_borrow_http_client", client)
    monkeypatch.setattr("app.providers.kling.video._sleep_with_cancel", AsyncMock())
    monkeypatch.setattr("app.providers.minimax.video._sleep_with_cancel", AsyncMock())
    return submitted, polls


@pytest.mark.parametrize(
    ("mode", "resolution"), [("std", None), ("draft", None), ("pro", "1080p"), (None, None), ("std", "480p")]
)
async def test_kling_quote_prices_first_post_not_legacy_mode(monkeypatch, mode, resolution):
    raw = {"duration": 20, "kling_mode": mode}
    if resolution:
        raw["resolution"] = resolution
    params = clamp_video_params_for_model(KLING, raw)
    provider = KlingVideoProvider(Settings(kling_api_key="fake"))
    submitted, _ = prepare(monkeypatch, provider, duration=20)
    request = VideoGenerationRequest(
        model_id="kling-4.5-preview",
        prompt="test",
        duration_seconds=20,
        resolution=params["resolution"],
        draft=params.get("is_draft", False),
        params=params,
    )
    result = await provider.generate_video(request)
    wire = submitted[0]["settings"]
    assert wire["resolution"] == ("480p" if resolution == "480p" else "1080p")
    actual = calculate_actual_cost_cny(
        category="video", provider="kling", model_id=request.model_id, params=params, usage=result.metadata["usage"]
    )
    assert actual.cost_basis == "exact_usage"
    assert (
        actual.cost_cny
        == estimate_generation_cost_cny("video", KLING, params)[0]
        == (2.20 if resolution == "480p" else 11.4)
    )


async def test_kling_blocks_price_increase_before_second_post(monkeypatch):
    provider = KlingVideoProvider(Settings(kling_api_key="fake"))
    submitted, polls = prepare(monkeypatch, provider, fallback=True)
    with pytest.raises(ValueError, match="费用更高"):
        await provider.generate_video(
            VideoGenerationRequest(
                model_id="kling-4.5-preview",
                prompt="test",
                resolution="480p",
                duration_seconds=20,
            )
        )
    assert len(submitted) == 1 and polls == []


async def test_kling_cheaper_fallback_keeps_served_tier_across_resume(monkeypatch):
    provider = KlingVideoProvider(Settings(kling_api_key="fake"))
    submitted, polls = prepare(monkeypatch, provider, fallback=True, duration=20)
    req = VideoGenerationRequest(
        model_id="kling-4.5-preview",
        prompt="test",
        resolution="1080p",
        duration_seconds=20,
        params={"kling_mode": "std"},
    )
    received = AsyncMock()
    result = await provider.generate_video(req, on_task_created=received)
    received.assert_awaited_once_with(result.vendor_task_id)
    resumed = await provider.generate_video(req, resume_task_id=result.vendor_task_id)
    assert len(submitted) == 2 and submitted[-1]["mode"] == "std"
    assert polls == ["/v1/videos/text2video/job"] * 2
    assert result.vendor_task_id == resumed.vendor_task_id
    for res in (result, resumed):
        actual = calculate_actual_cost_cny(
            category="video", provider="kling", model_id=req.model_id, params=req.params, usage=res.metadata["usage"]
        )
        assert actual.pricing_detail["resolution"] == "720p"
        assert actual.cost_cny == 7.0


@pytest.mark.parametrize("is_kling", [True, False])
@pytest.mark.parametrize("duration", [None, "nan", -2, True, "6.25"])
async def test_true_reported_usage_and_missing_duration_are_distinguishable(monkeypatch, is_kling, duration):
    settings = Settings(kling_api_key="fake", minimax_api_key="fake")
    provider = KlingVideoProvider(settings) if is_kling else MiniMaxVideoProvider(settings)
    submitted, _ = prepare(monkeypatch, provider, duration=duration)
    req = VideoGenerationRequest(
        model_id="kling-4.5-preview" if is_kling else "MiniMax-H3",
        prompt="test",
        duration_seconds=6,
        resolution="1080p" if is_kling else "768p",
    )
    result = await provider.generate_video(req, resume_task_id="v1/videos/text2video:job" if is_kling else "v2:job")
    assert not submitted
    usage = result.metadata["usage"]
    measured = duration == "6.25"
    assert ("video_duration" in usage) == measured
    actual = calculate_actual_cost_cny(
        category="video",
        provider=provider.provider_name,
        model_id=req.model_id,
        usage=usage,
        duration_sec=result.metadata["duration"],
    )
    assert actual.cost_basis == ("exact_usage" if measured else "estimated")
    assert actual.duration_sec == (6.25 if measured else 6)
