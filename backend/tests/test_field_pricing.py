"""Field quotes against synthetic metadata with the observed sizes and usage. No provider calls."""

from contextlib import asynccontextmanager

import httpx
import pytest

from app.core.config import Settings
from app.core.pricing import (
    calculate_actual_cost_cny,
    estimate_generation_cost_cny,
    estimate_minimax_speech_characters,
)
from app.providers.base import AudioGenerationRequest
from app.providers.minimax import MiniMaxAudioProvider

SEEDANCE = "doubao-seedance-2-5-flash"
VIDEO = {"resolution": "480p", "duration": 4, "generate_audio": False, "ratio": "16:9"}
SPEECH = "speech-2.8-turbo"
SCRIPT = "寄给明天：愿你醒来，还听得见海。"


def test_seedance_first_frame_quote_and_metered_completion() -> None:
    params = {**VIDEO, "first_frame": True}
    quote = estimate_generation_cost_cny("video", f"volcengine:{SEEDANCE}", params)
    assert quote == (1.4367, False)
    assert estimate_generation_cost_cny("video", SEEDANCE, {**params, "generate_audio": True}) == quote
    cost = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id=SEEDANCE,
        usage={"completion_tokens": 38_830},
        params=params,
    )
    assert cost.cost_basis == "exact_usage"
    assert cost.cost_cny == 1.43671
    assert cost.pricing_detail["has_video_input"] is False
    assert round(cost.cost_cny, 4) == quote[0]


def test_seedance_reference_estimates_and_fallback_preserve_meter_precedence() -> None:
    ref = {**VIDEO, "reference_videos": ["reference"]}
    quote, _ = estimate_generation_cost_cny("video", SEEDANCE, ref)
    # Unknown source duration is approximated by the requested output duration.
    assert quote == round((854 * 480 * 193 // 1024) * 22 / 1_000_000, 4)
    cost = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id=SEEDANCE,
        params=ref,
        usage={"completion_tokens": 123_456},
    )
    assert cost.cost_basis == "exact_usage"
    assert cost.cost_cny == round(123_456 * 22 / 1_000_000, 6)
    fallback = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        usage={"served_model": SEEDANCE, "duration": 4},
        params={**VIDEO, "duration": -1},
    )
    assert (fallback.cost_cny, fallback.cost_basis) == (1.4367, "estimated")


@pytest.mark.parametrize(
    ("spec", "size", "expected"),
    [
        ("doubao-seedream-5-0-flash", "2816x1584", 0.12),
        ("doubao-seedream-5-0-flash", "2048x2048", 0.12),
        ("doubao-seedream-5-0-pro", "2K", 0.30),
        ("doubao-seedream-5-5-261028", "2K", 0.28),
        ("doubao-seedream-5-5-261028", "3840x2160", 0.35),
    ],
)
def test_seedream_image_and_edit_use_the_same_tier(spec: str, size: str, expected: float) -> None:
    params = {"size": size, "sequential_count": 3}
    quote = estimate_generation_cost_cny("image", f"volcengine:{spec}", params)
    assert quote == (round(3 * expected, 4), False)
    cost = calculate_actual_cost_cny(
        category="image",
        provider="volcengine",
        model_id=spec,
        usage={"generated_images": 1},
        params=params,
    )
    assert cost.cost_cny == expected
    assert cost.media_count == 1


def test_minimax_script_edit_overrides_stale_text_but_not_vendor_usage() -> None:
    assert estimate_minimax_speech_characters(SCRIPT) == 29
    assert estimate_minimax_speech_characters("A𠀀你 4！🙂") == 9
    params = {"prompt": SCRIPT, "text": "old"}
    assert estimate_generation_cost_cny("audio", SPEECH, params) == (0.0116, False)
    metered = calculate_actual_cost_cny(
        category="audio",
        provider="minimax",
        model_id=SPEECH,
        params=params,
        usage={"usage_characters": 12, "characters": 16, "estimated_characters": 29},
    )
    assert (metered.cost_cny, metered.cost_basis) == (0.0048, "exact_usage")
    fallback = calculate_actual_cost_cny(category="audio", provider="minimax", model_id=SPEECH, params=params)
    assert (fallback.cost_cny, fallback.cost_basis) == (0.0116, "estimated")


@pytest.mark.asyncio
async def test_minimax_provider_preserves_missing_meter_for_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def mock_wire(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {"audio": "12345678", "status": 2},
                "extra_info": {"audio_length": 3540},
                "base_resp": {"status_code": 0, "status_msg": "success"},
            },
        )

    @asynccontextmanager
    async def client(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wire), trust_env=False) as http:
            yield http

    provider = MiniMaxAudioProvider(Settings(minimax_api_key="test-only"))
    monkeypatch.setattr(provider, "_borrow_http_client", client)
    res = await provider.generate_audio(AudioGenerationRequest(text=SCRIPT, model_id=SPEECH))
    usage = res.metadata["usage"]
    assert usage["estimated_characters"] == 29
    assert "characters" not in usage
    cost = calculate_actual_cost_cny(category="audio", provider="minimax", model_id=SPEECH, usage=usage)
    assert (cost.cost_cny, cost.cost_basis) == (0.0116, "estimated")


@pytest.mark.asyncio
async def test_canvas_video_quote_context_matches_preflight_without_keyframes_or_derived_edges() -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.models import Base
    from app.models.canvas import Canvas, CanvasEdge, CanvasNode
    from app.orchestration.video_pricing import load_video_quote_context, reference_video_context

    rows = [
        ("result", "src", {}, 4.5),
        ("result", "src", {"slot": "reference"}, 4.5),
        ("result", "src2", {"slot": "video_ref"}, 6000),
        ("frame", "src", {"slot": "first_frame"}, 4.5),
        ("frame", "src2", {"slot": "last_frame"}, 6000),
        ("derived", "src", {"relation": "derived"}, 4.5),
        ("pending", "src3", {}, None),
    ]
    expected = {
        "result": {"video_input": True, "reference_video_duration": 10.5},
        "pending": {"video_input": True},
    }
    assert reference_video_context(rows) == expected
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as db:
            db.add(Canvas(id="here"))
            sources = {"src": 4.5, "src2": 6000, "src3": None}
            db.add_all(
                [
                    CanvasNode(id=k, canvas_id="here", node_type="video", output={"duration": v})
                    for k, v in sources.items()
                ]
            )
            db.add_all(
                [
                    CanvasNode(id=target, canvas_id="here", node_type="video")
                    for target in ("result", "frame", "derived", "pending")
                ]
            )
            db.add_all(
                [
                    CanvasEdge(canvas_id="here", source_node_id=source, target_node_id=target, edge_meta=meta)
                    for target, source, meta, _ in rows
                ]
            )
            await db.flush()
            assert await load_video_quote_context(db, "here", ["result", "frame", "derived", "pending"]) == expected
            assert await load_video_quote_context(db, "elsewhere", ["result"]) == {}
            assert await load_video_quote_context(db, "here", []) == {}
    finally:
        await engine.dispose()
    quote, _ = estimate_generation_cost_cny("video", SEEDANCE, {**VIDEO, **expected["result"]})
    assert quote == round((854 * 480 * (97 + 252) // 1024) * 22 / 1_000_000, 4)


def test_direct_speech_never_submits_a_truncated_script():
    provider = MiniMaxAudioProvider(Settings(minimax_api_key="test-only"))
    script = "𠀀" * 10_000
    assert provider.build_voice_payload(AudioGenerationRequest(text=script, model_id=SPEECH))["text"] == script
    with pytest.raises(ValueError, match="10000"):
        provider.build_voice_payload(AudioGenerationRequest(text=script + "。", model_id=SPEECH))
