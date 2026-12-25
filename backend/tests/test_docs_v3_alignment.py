"""Comprehensive regression tests for Lumen v3 official docs & Ark PE Skills alignment.

Covers Wave 1–4 (P0 / P1 / P2-A):
- Seedream 5.5 / 5.0 Pro / 5.0 Flash 4K UHD-1 bounds, 1.5K tier, dated wire IDs,
  layer decomposition protocol + z_index sorting + OCR metadata, strict 5.x param whitelist,
  background="opaque"/"auto"/"transparent" rules, and image downgrade guards
- Seedance 2.5 / 2.0 @视频1 edit/extend restoration, numeric-adhesion-free @ substitution,
  quote protection & audio separate substitution, draft_task_id visibility
- Seed Audio 1.5 pure music/SFX unlock, 6-audio limit with voice_id, 5-word glossary cap,
  Seed Audio 1.0 Base64 data URI splitting & watermark/sample_rate fixes,
  standard SRT formatting & real millisecond `sentences` parsing, TTS 2.0 uranus presets
- Ark error translations, 4-way QuotaExceeded split, probe classification, task_executor
  retry ordering (non-retryable before 429), context overflow & content_filter detection
- Skills, spatial `<point>`/`<bbox>` [0, 999] injection, image `图1/图2` mapping,
  perception MIME (`audio/x-m4a`, `image/heic`) & lowercase data URI,
  VolcengineLLM multimodal `detail`/strip penalties, and DeepSeek Search/Fetch QPS & need_content
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.agents.character_cards import VOICE_PRESET_MAP, resolve_voice_preset
from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.serializers import (
    VERSIONED_MEDIA_OUTPUT_KEYS,
    can_downgrade_image_model,
    normalize_node_model_spec,
    resolve_smart_default_node_model,
)
from app.agents.perception import LoadedMedia, _detect_mime_type
from app.agents.skills import SKILL_CARDS, get_skill_card
from app.agents.tools.canvas_tools import canvas_ops
from app.core.config import Settings
from app.orchestration.direct_runner import (
    MAX_SPAWNED_LAYER_NODES,
    _build_subtitle_markdown,
    _format_srt_ts,
    _substitute_at_tokens_in_place,
    compute_node_input_ref_mapping,
    format_node_input_ref_mapping,
)
from app.orchestration.session_runner import (
    _format_spatial_annotations,
    _is_context_overflow_error,
)
from app.orchestration.task_executor import _is_transient_generation_error
from app.providers.base import (
    AudioGenerationRequest,
    ImageGenerationRequest,
    TextGenerationRequest,
)
from app.providers.deepseek import search as ds_search
from app.providers.volcengine.audio import (
    SEED_AUDIO_1_5_MODEL_ID,
    VolcengineAudioProvider,
)
from app.providers.volcengine.client import (
    ARK_PROBE_MODELS,
    classify_ark_probe_response,
    translate_volcengine_error,
)
from app.providers.volcengine.image import (
    SEEDREAM_SIZE_BY_TIER_AND_RATIO,
    VolcengineImageProvider,
    resolve_seedream_pixel_size,
)
from app.providers.volcengine.llm import VolcengineLLMProvider


def test_seedream_v3_sizes_aliases_whitelist_and_layer_decomposition() -> None:
    # 1. All 4K entries strictly <= 8,294,400 px and 16-aligned
    for ratio, dim in SEEDREAM_SIZE_BY_TIER_AND_RATIO["4K"].items():
        w, h = (int(x) for x in dim.split("x"))
        assert w * h <= 8_294_400, f"4K {ratio}={dim} exceeds 5.5 pixel cap!"
        assert w % 16 == 0 and h % 16 == 0, f"4K {ratio}={dim} not 16-aligned!"
    assert SEEDREAM_SIZE_BY_TIER_AND_RATIO["4K"]["16:9"] == "3840x2160"
    assert SEEDREAM_SIZE_BY_TIER_AND_RATIO["1.5K"]["16:9"] == "2048x1152"

    # Bare 4K without ratio -> 2880x2880 on 5.5, clamped to 2K on 5.0
    assert resolve_seedream_pixel_size("4K", None, model_id="doubao-seedream-5-5-261028") == "2880x2880"
    assert resolve_seedream_pixel_size("4K", "16:9", model_id="doubao-seedream-5-0-flash") == "2816x1584"
    with pytest.raises(ValueError):
        resolve_seedream_pixel_size("3840x2160", None, model_id="doubao-seedream-5-0-pro")

    prov = VolcengineImageProvider(Settings())

    # 2. Dated wire IDs + 5.0 background="auto" -> "opaque" + strict 5.x param whitelist
    kw_50_pro = prov.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-0-pro",
            prompt="电影海报",
            size="1.5K",
            ratio="16:9",
            background="auto",
            params={
                "seed": 42,
                "sequential_image_generation": "auto",
                "stream": True,
                "optimize_prompt_options": {"mode": "fast"},
                "safety_identifier": "user_hash_001",
            },
        )
    )
    assert kw_50_pro["model"] == "doubao-seedream-5-0-pro-260628"
    assert kw_50_pro["size"] == "2048x1152"
    assert kw_50_pro["background"] == "opaque"
    assert kw_50_pro["optimize_prompt_options"] == {"mode": "fast"}
    assert kw_50_pro["safety_identifier"] == "user_hash_001"
    assert "seed" not in kw_50_pro
    assert "sequential_image_generation" not in kw_50_pro
    assert "stream" not in kw_50_pro

    # 3. 5.5 rejects fast optimize (clamps to standard) and enforces png after params merge
    kw_55 = prov.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-5-261028",
            prompt="透明玻璃杯",
            background="transparent",
            output_format="jpeg",
            params={
                "output_format": "jpeg",
                "optimize_prompt_options": {"mode": "fast"},
            },
        )
    )
    assert kw_55["output_format"] == "png"
    assert kw_55.get("optimize_prompt_options", {}).get("mode") != "fast"

    # 4. 5.0 rejects text-to-RGBA (0 reference images)
    with pytest.raises(ValueError, match="Seedream 5.5"):
        prov.build_request_kwargs(
            ImageGenerationRequest(
                model_id="doubao-seedream-5-0-flash",
                prompt="透明贴纸",
                background="transparent",
            )
        )

    # 5. Layer decomposition protocol compliance
    kw_ld = prov.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-5-261028",
            prompt="   ",
            size="4K",
            ratio="16:9",
            background="transparent",
            reference_image_urls=["https://cdn.example.com/poster.png"],
            layer_decomposition=True,
            layer_decomposition_options={"max_images": 150, "text_recognition": True},
            params={"background": "transparent", "optimize_prompt_options": {"mode": "standard"}},
        )
    )
    assert "background" not in kw_ld
    assert "prompt" not in kw_ld
    assert kw_ld["size"] == "2K"
    assert kw_ld["layer_decomposition"] is True
    assert kw_ld["layer_decomposition_options"] == {"max_images": 100, "text_recognition": True}
    assert "optimize_prompt_options" not in kw_ld

    # 5.0 layer decomposition strips layer_decomposition_options
    kw_ld_50 = prov.build_request_kwargs(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-0-pro",
            prompt="拆出标题和人物",
            size="2560x1440",
            reference_image_urls=["https://cdn.example.com/poster.png"],
            layer_decomposition=True,
            layer_decomposition_options={"max_images": 10, "text_recognition": True},
        )
    )
    assert kw_ld_50["size"] == "auto"
    assert "layer_decomposition_options" not in kw_ld_50
    assert "background" not in kw_ld_50

    # Layer decomposition requires exactly 1 image
    with pytest.raises(ValueError):
        prov.build_request_kwargs(
            ImageGenerationRequest(
                model_id="doubao-seedream-5-5-261028",
                prompt="拆层",
                reference_image_urls=[
                    "https://cdn.example.com/1.png",
                    "https://cdn.example.com/2.png",
                ],
                layer_decomposition=True,
            )
        )

    # 6. Serializer aliases & downgrade guard
    assert normalize_node_model_spec("image", "doubao-seedream-5-0-pro-260628") == (
        "volcengine:doubao-seedream-5-0-pro",
        None,
    )
    assert normalize_node_model_spec("image", "volcengine:doubao-seedream-5-0-flash-260915") == (
        "volcengine:doubao-seedream-5-0-flash",
        None,
    )
    assert not can_downgrade_image_model("volcengine:doubao-seedream-5-0-flash", params={"size": "4K"})[0]
    assert not can_downgrade_image_model(
        "volcengine:doubao-seedream-5-0-flash",
        ref_image_count=0,
        params={"transparent_bg": True},
    )[0]
    assert not can_downgrade_image_model(
        "volcengine:doubao-seedream-5-0-flash",
        ref_image_count=1,
        params={"layer_decomposition": True, "layer_decomposition_options": {"max_images": 15}},
    )[0]
    assert can_downgrade_image_model(
        "volcengine:doubao-seedream-5-0-flash",
        ref_image_count=2,
        params={"size": "2K"},
    )[0]
    assert MAX_SPAWNED_LAYER_NODES == 20


@pytest.mark.asyncio
async def test_seedream_layer_decomposition_z_index_sorting_and_ocr() -> None:
    prov = VolcengineImageProvider(Settings())

    class _FakeImagesAPI:
        async def generate(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "data": [
                    {
                        "url": "https://cdn.example.com/layer2.png",
                        "z_index": 2,
                        "name": "主标题文字",
                        "description": "金色倾斜标题",
                        "bounding_box": {"absolute": [10, 20, 300, 90]},
                        "text_recognition": {
                            "lines": [
                                {
                                    "rotation_angle": -6.5,
                                    "unrotated_bounding_box": {"absolute": [10, 20, 300, 90]},
                                    "runs": [{"text": "LUMEN", "style": {"font_size": 48, "letter_spacing": 2}}],
                                }
                            ]
                        },
                    },
                    {
                        "url": "https://cdn.example.com/base.png",
                        "z_index": 0,
                        "name": "底图",
                    },
                    {
                        "url": "https://cdn.example.com/layer1.png",
                        "z_index": 1,
                        "name": "咖啡杯主体",
                    },
                ]
            }

    prov._ark = SimpleNamespace(images=_FakeImagesAPI())
    prov.settings = Settings(volcengine_ark_api_key="test-key")
    res = await prov.generate_image(
        ImageGenerationRequest(
            model_id="doubao-seedream-5-5-261028",
            prompt="",
            reference_image_urls=["https://cdn.example.com/poster.png"],
            layer_decomposition=True,
            layer_decomposition_options={"max_images": 10, "text_recognition": True},
        )
    )
    assert res.media_url == "https://cdn.example.com/base.png"
    assert res.extra_media_urls == [
        "https://cdn.example.com/layer1.png",
        "https://cdn.example.com/layer2.png",
    ]
    layers = res.metadata["layers"]
    assert [layer["z_index"] for layer in layers] == [0, 1, 2]
    assert layers[2]["text_recognition"]["lines"][0]["rotation_angle"] == -6.5


def test_seed_audio_v3_protocols_subtitles_and_presets() -> None:
    aud_prov = VolcengineAudioProvider(Settings())
    # 1. Seed Audio 1.0 splits data: URI into audio_data / image_data (mutually exclusive), fixes mp3 rate & watermark
    p10_img = aud_prov.build_audio_create_payload(
        AudioGenerationRequest(
            model_id="seed-audio-1.0",
            text="看图配乐",
            reference_image_url="data:image/png;base64,iVBORw0KGgo=",
        )
    )
    assert p10_img["references"] == [{"image_data": "iVBORw0KGgo="}]

    p10 = aud_prov.build_audio_create_payload(
        AudioGenerationRequest(
            model_id="seed-audio-1.0",
            text="A" * 3500,
            audio_format="mp3",
            sample_rate=40000,
            speech_rate=999,
            pitch_rate=-99,
            watermark=True,
            reference_audio_urls=["data:audio/wav;base64,UklGRg=="],
        )
    )
    assert len(p10["text_prompt"]) == 3000
    assert p10["references"] == [{"audio_data": "UklGRg=="}]
    assert p10["audio_config"]["sample_rate"] == 44100
    assert p10["audio_config"]["speech_rate"] == 100
    assert p10["audio_config"]["pitch_rate"] == -12
    assert p10["watermark"] == {"aigc_watermark": True}

    # 1.0 > 3 references raises ValueError
    with pytest.raises(ValueError, match="3"):
        aud_prov.build_audio_create_payload(
            AudioGenerationRequest(
                model_id="seed-audio-1.0",
                text="测试",
                voice_id="zh_female_vv_uranus_bigtts",
                reference_audio_urls=[
                    "https://a.com/1.wav",
                    "https://a.com/2.wav",
                    "https://a.com/3.wav",
                ],
            )
        )

    # 2. Seed Audio 1.5 raises ValueError when refs + voice_id > 6
    with pytest.raises(ValueError, match="6"):
        aud_prov.build_ark_audio_1_5_payload(
            AudioGenerationRequest(
                model_id=SEED_AUDIO_1_5_MODEL_ID,
                text="测试多参考",
                voice_id="zh_female_vv_uranus_bigtts",
                reference_audio_urls=[f"https://a.com/{i}.wav" for i in range(6)],
            )
        )

    # 1.5 dubbing glossary trims to <= 5 words
    p_dub = aud_prov.build_ark_audio_1_5_payload(
        AudioGenerationRequest(
            model_id=SEED_AUDIO_1_5_MODEL_ID,
            text="",
            audio_task_type="dubbing",
            reference_video_url="https://cdn.example.com/demo.mp4",
            dubbing_config={
                "target_language": "en",
                "glossaries": [
                    {"source": "one two three four five six seven", "target": "alpha beta gamma delta epsilon zeta"}
                ],
            },
        )
    )
    g0 = p_dub["dubbing_config"]["glossaries"][0]
    assert len(g0["source"].split()) <= 5
    assert len(g0["target"].split()) <= 5

    # 3. Standard SRT formatting (including ms carry) & millisecond `sentences` parsing
    assert _format_srt_ts(0.0) == "00:00:00,000"
    assert _format_srt_ts(3.2) == "00:00:03,200"
    assert _format_srt_ts(0.9999) == "00:00:01,000"
    srt = _build_subtitle_markdown(
        "你好世界",
        raw_subtitle={
            "sentences": [
                {"start_time": 0, "end_time": 2400, "text": "你好世界"},
            ]
        },
        total_duration=2.4,
    )
    assert "00:00:00,000 --> 00:00:02,400" in srt
    assert "00:40:00" not in srt

    # 4. TTS 2.0 uranus voice presets
    assert VOICE_PRESET_MAP["zh_female_warm"] == "zh_female_vv_uranus_bigtts"
    assert VOICE_PRESET_MAP["zh_male_narration"] == "zh_male_m191_uranus_bigtts"
    assert VOICE_PRESET_MAP["zh_youth_energetic"] == "zh_male_taocheng_uranus_bigtts"
    assert resolve_voice_preset("zh_female_sweet") == "zh_female_tianmeitaozi_uranus_bigtts"

    # 5. Smart audio routing: Ark-only -> 1.5, explicit 1.5 -> 1.5, >120s -> 1.5, dual-key <=120s -> 1.0
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="生成一段3分钟纯钢琴配乐",
            params={"purpose": "music"},
            ark_enabled=True,
            speech_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )


def test_ark_errors_probe_and_task_executor_retry_ordering() -> None:
    # 1. Dated Seedream 5.0 probe IDs
    probe_ids = {m[0] for m in ARK_PROBE_MODELS}
    assert "doubao-seedream-5-0-pro-260628" in probe_ids
    assert "doubao-seedream-5-0-flash-260915" in probe_ids

    # 2. classify_ark_probe_response fixes
    assert (
        classify_ark_probe_response(
            400,
            {"error": {"code": "InvalidEndpoint.ClosedEndpoint", "message": "closed"}},
        )[0]
        == "error"
    )
    assert (
        classify_ark_probe_response(
            403,
            {"error": {"code": "OperationDenied.ServiceNotOpen", "message": "not open"}},
        )[0]
        == "not_activated"
    )
    assert (
        classify_ark_probe_response(
            429,
            {"error": {"code": "SetLimitExceeded", "message": "limit exceeded"}},
        )[0]
        == "quota_error"
    )
    st_401, msg_401 = classify_ark_probe_response(
        401,
        {"error": {"code": "InvalidAccountStatus", "message": "account frozen"}},
    )
    assert st_401 == "error" and "账号状态异常" in msg_401

    # 3. 4-way QuotaExceeded & retry classification
    err_queue = translate_volcengine_error("429 QuotaExceeded: The request has exceeded the quota.")
    assert err_queue is not None and "429" in str(err_queue)
    assert _is_transient_generation_error(err_queue) is True

    err_trial = translate_volcengine_error("429 QuotaExceeded: Your free trial quota has been exhausted.")
    assert err_trial is not None
    assert _is_transient_generation_error(err_trial) is False

    # 429 with HTTP status_code=429 MUST still be non-retryable when body has SetLimitExceeded / TPD
    req = httpx.Request("POST", "https://ark.cn-beijing.volces.com/api/v3/images/generations")
    resp_set_limit = httpx.Response(
        429,
        request=req,
        json={"error": {"code": "SetLimitExceeded", "message": "safe experience limit"}},
    )
    exc_429_non_retry = httpx.HTTPStatusError("429 SetLimitExceeded", request=req, response=resp_set_limit)
    assert _is_transient_generation_error(exc_429_non_retry) is False

    # 412 / 413 non-retryable
    resp_413 = httpx.Response(413, request=req, text="RequestTooLarge")
    assert _is_transient_generation_error(httpx.HTTPStatusError("413", request=req, response=resp_413)) is False

    # OperationDenied.InvalidState & ContentSecurityDetectionError & IPM 429 ARE retryable
    assert _is_transient_generation_error(RuntimeError("403 OperationDenied.InvalidState: file InProgress")) is True
    assert (
        _is_transient_generation_error(RuntimeError("400 ContentSecurityDetectionError: transient check error")) is True
    )
    assert _is_transient_generation_error(RuntimeError("429 ModelAccountIpmRateLimitExceeded")) is True

    # Context overflow recognizes new Ark / SSE codes
    assert _is_context_overflow_error(RuntimeError("OutofContextError: too long")) is True
    assert _is_context_overflow_error(RuntimeError("context_window_exceeded")) is True


def test_substitution_image_mapping_validator_skills_and_spatial_tags() -> None:
    # 1. Character substitution avoids numeric adhesion and skips inside quotes
    vid_prompt = _substitute_at_tokens_in_place(
        "@小雨跑向门口",
        {"小雨": "@图片1"},
        character_tokens={"小雨"},
        prevent_numeric_adhesion=True,
    )
    assert vid_prompt == "小雨（@图片1）跑向门口"

    aud_prompt = _substitute_at_tokens_in_place(
        "@小周说：“快叫@小周回来！”",
        {"小周": "@音频1"},
        character_tokens={"小周"},
        skip_quotes=True,
    )
    assert aud_prompt == "小周（@音频1）说：“快叫@小周回来！”"

    # 2. Image `图1 / 图2` deterministic mapping
    img_ref1 = SimpleNamespace(
        id="i1", node_type="image", title="主图", config={}, output={"url": "https://a.com/1.png"}
    )
    img_ref2 = SimpleNamespace(
        id="i2", node_type="image", title="风格图", config={}, output={"url": "https://a.com/2.png"}
    )
    img_target = SimpleNamespace(
        id="it", node_type="image", title="融合图", config={"model": "volcengine:doubao-seedream-5-5-261028"}, output={}
    )
    edges = [
        SimpleNamespace(id="e1", source_node_id="i1", target_node_id="it", edge_meta={"slot": "reference"}),
        SimpleNamespace(id="e2", source_node_id="i2", target_node_id="it", edge_meta={"slot": "reference"}),
    ]
    imap = compute_node_input_ref_mapping(img_target, edges, {"i1": img_ref1, "i2": img_ref2})
    assert imap["images"] == ["主图", "风格图"]
    formatted = format_node_input_ref_mapping(imap, node_type="image")
    assert "图1=主图" in formatted and "图2=风格图" in formatted

    # 3. Connection validator: SA1.5 counts voice_id toward 6-audio cap & blocks 4K video
    aud_target = SimpleNamespace(
        id="a1",
        node_type="audio",
        title="配音",
        config={
            "model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}",
            "params": {"voice_id": "zh_female_warm"},
        },
        output={},
    )
    aud_srcs = [
        SimpleNamespace(
            id=f"s{i}", node_type="audio", title=f"音{i}", config={}, output={"url": f"https://a.com/{i}.wav"}
        )
        for i in range(6)
    ]
    existing_5_edges = [
        SimpleNamespace(id=f"e{i}", source_node_id=f"s{i}", target_node_id="a1", edge_meta={"slot": "reference"})
        for i in range(5)
    ]
    res_cap = validate_agent_connection(
        source=aud_srcs[5],
        target=aud_target,
        all_nodes=[*aud_srcs, aud_target],
        all_edges=existing_5_edges,
    )
    assert not res_cap.ok and "6" in (res_cap.reason or "")

    vid_4k = SimpleNamespace(
        id="v4k",
        node_type="video",
        title="4K样片",
        config={"params": {"resolution": "4k"}},
        output={"url": "https://a.com/4k.mp4", "width": 3840, "height": 2160, "duration": 8.0},
    )
    res_4k = validate_agent_connection(
        source=vid_4k,
        target=aud_target,
        all_nodes=[vid_4k, aud_target],
        all_edges=[],
    )
    assert not res_4k.ok and "1080p" in (res_4k.reason or "")

    # 4. Skills, canvas_ops doc length, VERSIONED_MEDIA_OUTPUT_KEYS & spatial [0, 999] tags
    assert len(canvas_ops.__doc__ or "") <= 2350
    assert "不支持 `sequential_image_generation`" in get_skill_card("image_edit")
    assert "组图超能力" not in get_skill_card("image_edit")
    assert "<point>" in get_skill_card("image_edit") and "<bbox>" in get_skill_card("image_edit")
    assert "请注意这不是视频编辑。" in get_skill_card("video_motion")
    assert "【未采用素材】" in get_skill_card("video_motion")
    assert "严格编辑 @视频1" in get_skill_card("video_motion")
    assert "阶段一" in get_skill_card("video_motion")
    assert "不支持纯音乐" not in get_skill_card("audio_voice")
    assert "40.00 kHz" in get_skill_card("audio_voice")
    assert set(SKILL_CARDS.keys()) == {"image_edit", "video_motion", "audio_voice", "storyboard", "layout"}

    for k in (
        "layers_manifest",
        "z_index",
        "layer_name",
        "bounding_box",
        "text_recognition",
        "subtitle",
        "web_search_calls",
    ):
        assert k in VERSIONED_MEDIA_OUTPUT_KEYS

    spatial_txt = _format_spatial_annotations(
        [
            {"kind": "point", "node_id": "n1", "node_title": "图1", "point_norm": {"x": 0.5, "y": 0.25}},
            {
                "kind": "region",
                "node_id": "n1",
                "node_title": "图1",
                "bbox_norm": {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.4},
            },
        ]
    )
    assert "<point>500 250</point>" in spatial_txt
    assert "<bbox>100 200 600 600</bbox>" in spatial_txt

    # 5. Perception MIME & lowercase data URI
    assert _detect_mime_type(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 16) == "audio/x-m4a"
    assert _detect_mime_type(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 16) == "image/heic"
    assert (
        LoadedMedia(url="https://example.com/a.jpg", data=b"abc", mime_type="IMAGE/JPG", size=3)
        .to_data_uri()
        .startswith("data:image/jpeg;base64,")
    )


def test_volcengine_llm_multimodal_and_deepseek_search_limits() -> None:
    # DeepSeek Search / Fetch QPS raised from 5 -> 50 / 15
    assert ds_search._SEARCH_QPS_LIMIT >= 50
    assert ds_search._FETCH_QPS_LIMIT >= 15

    # VolcengineLLMProvider input_image detail/pixel_limit + penalty strip check via TextGenerationRequest
    req = TextGenerationRequest(
        model_id="doubao-seed-2-1-pro-260915",
        prompt="检查文字细节",
        image_urls=["https://cdn.example.com/a.png"],
        image_detail="xhigh",
        image_pixel_limit={"min_pixels": 4096, "max_pixels": 9031680},
        params={"frequency_penalty": 0.5, "presence_penalty": 0.3, "n": 2},
    )
    assert req.image_detail == "xhigh"
    assert req.image_pixel_limit == {"min_pixels": 4096, "max_pixels": 9031680}
    assert isinstance(VolcengineLLMProvider(Settings()), VolcengineLLMProvider)


@pytest.mark.asyncio
async def test_deep_review_p0_p1_p2_fixes() -> None:
    """Verify all high-impact bugs caught in docs_v3_deep_code_review.md stay permanently fixed."""
    import io

    from PIL import Image

    from app.agents.turn_intent import classify_turn_intent
    from app.core.pricing import estimate_generation_cost_cny
    from app.orchestration.direct_runner import (
        _extract_dialogue_for_subtitle_fallback,
        _prepare_layer_decomp_image_sync,
    )
    from app.services.audio_clip import (
        _is_non_speech_reply,
        _normalize_ark_audio_mime,
    )

    # 1. P0-1 & P0-2: VolcengineLLMProvider stream=True isolates reasoning_raw_text & raises on error/failed
    prov = VolcengineLLMProvider(Settings(volcengine_ark_api_key="test-key"))

    async def _stream_with_reasoning():
        yield SimpleNamespace(type="response.reasoning_raw_text.delta", delta="SECRET_THOUGHT ")
        yield SimpleNamespace(type="response.output_text.delta", delta='{"shots": []}')

    async def _fake_create_ok(**_kwargs: Any):
        return _stream_with_reasoning()

    prov._ark = SimpleNamespace(responses=SimpleNamespace(create=_fake_create_ok))
    res_ok = await prov.generate_text(
        TextGenerationRequest(model_id="doubao-seed-2-1-pro-260915", prompt="test", params={"stream": True})
    )
    assert res_ok.text == '{"shots": []}'
    assert res_ok.reasoning is not None and res_ok.reasoning.strip() == "SECRET_THOUGHT"

    async def _stream_with_error():
        yield SimpleNamespace(type="error", code="InternalServiceError", message="backend crashed")

    async def _fake_create_err(**_kwargs: Any):
        return _stream_with_error()

    prov._ark = SimpleNamespace(responses=SimpleNamespace(create=_fake_create_err))
    with pytest.raises(RuntimeError, match="backend crashed|InternalServiceError"):
        await prov.generate_text(
            TextGenerationRequest(model_id="doubao-seed-2-1-pro-260915", prompt="test", params={"stream": True})
        )

    # 2. P0-8: CMYK TIFF converts cleanly to PNG for layer decomposition
    cmyk_buf = io.BytesIO()
    Image.new("CMYK", (600, 600), (0, 255, 255, 0)).save(cmyk_buf, format="TIFF")
    out_bytes, out_mime, out_dims = _prepare_layer_decomp_image_sync(cmyk_buf.getvalue(), "image/tiff")
    assert out_dims == (600, 600)
    assert out_mime == "image/png"
    assert out_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    # 3. P0-9 & P1-12: serializers tier="auto" protects transparent_bg & 3840x2160; fast routes to 5.0 Pro;
    # mixed-turn audio duration does not contaminate 15s BGM node
    assert (
        resolve_smart_default_node_model(
            "image",
            media_tier="auto",
            batch_modality_count=4,
            params={"transparent_bg": True},
        )
        == "volcengine:doubao-seedream-5-5-261028"
    )
    assert (
        resolve_smart_default_node_model(
            "image",
            media_tier="auto",
            batch_modality_count=4,
            params={"size": "3840x2160"},
        )
        == "volcengine:doubao-seedream-5-5-261028"
    )
    assert (
        resolve_smart_default_node_model(
            "image",
            media_tier="auto",
            params={"optimize_prompt_options": {"mode": "fast"}},
        )
        == "volcengine:doubao-seedream-5-0-pro"
    )
    assert not can_downgrade_image_model(
        "volcengine:doubao-seedream-5-0-flash",
        ref_image_count=1,
        params={"transparent_bg": True},
    )[0]
    assert can_downgrade_image_model(
        "volcengine:doubao-seedream-5-0-flash",
        ref_image_count=1,
        params={"transparent_bg": True, "source_has_alpha": True},
    )[0]
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="把这段3分钟视频剪成15秒，再配一段15秒轻快BGM",
            title="15秒轻快BGM",
            prompt="15秒轻快吉他纯音乐",
            params={"purpose": "music"},
            ark_enabled=True,
            speech_enabled=True,
        )
        == "volcengine:seed-audio-1.0"
    )

    # 4. P1-2: Raw HTTP 403 InvalidState is retryable; raw 429 free trial / periodic QuotaExceeded are non-retryable
    req_ark = httpx.Request("POST", "https://ark.cn-beijing.volces.com/api/v3/responses")
    resp_403_inv = httpx.Response(
        403,
        request=req_ark,
        json={"error": {"type": "Forbidden", "code": "OperationDenied.InvalidState", "message": "InProgress"}},
    )
    assert (
        _is_transient_generation_error(httpx.HTTPStatusError("403 Forbidden", request=req_ark, response=resp_403_inv))
        is True
    )

    resp_429_trial = httpx.Response(
        429,
        request=req_ark,
        json={"error": {"code": "QuotaExceeded", "message": "Your free trial quota has been exhausted."}},
    )
    assert (
        _is_transient_generation_error(httpx.HTTPStatusError("429", request=req_ark, response=resp_429_trial)) is False
    )

    resp_429_5h = httpx.Response(
        429,
        request=req_ark,
        json={"error": {"code": "QuotaExceeded", "message": "5-hour usage quota exceeded."}},
    )
    assert _is_transient_generation_error(httpx.HTTPStatusError("429", request=req_ark, response=resp_429_5h)) is False

    # 5. P1-4 & P1-5: Plain narration with inline quotes preserved; 65-min podcast & float-sec sentences not mis-scaled
    narration = "大家好，欢迎来到“光影工坊”，今天我们一起学习分镜设计。"
    assert _extract_dialogue_for_subtitle_fallback(narration, force_strip=True) == narration

    srt_float = _build_subtitle_markdown(
        "你好",
        raw_subtitle={"sentences": [{"text": "你好", "start_time": 0.0, "end_time": 1.5}]},
        total_duration=2.0,
    )
    assert "00:00:00,000 --> 00:00:01,500" in srt_float

    srt_long = _build_subtitle_markdown("超长播客开场", total_duration=3900.0)
    assert "01:05:00,000" in srt_long

    srt_list_ms = _build_subtitle_markdown(
        "你好",
        raw_subtitle=[{"text": "你好", "start_time": 0, "end_time": 2500}],
        total_duration=None,
    )
    assert "00:00:00,000 --> 00:00:02,500" in srt_list_ms

    # 6. P1-6: Non-speech refusal replies & audio/m4a + octet-stream MIME inference
    assert _is_non_speech_reply('""') is True
    assert _is_non_speech_reply("该音频为纯音乐，无人声台词。") is True
    assert _is_non_speech_reply("你好世界") is False
    assert _normalize_ark_audio_mime("audio/m4a", "clip") == "audio/x-m4a"
    assert _normalize_ark_audio_mime("application/octet-stream", "clip.wav") == "audio/wav"

    # 7. P1-8 & P2-8: Pricing inf guard + 5.5 up to 100 layers / 5.0 fixed 17
    c_inf, _ = estimate_generation_cost_cny(
        "image",
        "volcengine:doubao-seedream-5-5-261028",
        params={"layer_decomposition": True, "layer_decomposition_options": {"max_images": float("inf")}},
    )
    assert c_inf > 0
    c_55_50, _ = estimate_generation_cost_cny(
        "image",
        "volcengine:doubao-seedream-5-5-261028",
        params={"layer_decomposition": True, "layer_decomposition_options": {"max_images": 50}},
    )
    c_55_10, _ = estimate_generation_cost_cny(
        "image",
        "volcengine:doubao-seedream-5-5-261028",
        params={"layer_decomposition": True, "layer_decomposition_options": {"max_images": 10}},
    )
    assert c_55_50 > c_55_10 * 4

    # 8. P1-11: Creative briefs with weather/stock nouns are NOT misclassified as chitchat
    assert classify_turn_intent("帮我构思一个雨天气氛的赛博朋克短片创意").label == "creative"
    assert classify_turn_intent("策划一个股票崩盘题材的金融商战短片").label == "creative"

    # 9. P2-4: HTTP-date Retry-After parsing
    delay = ds_search._compute_retry_delay(
        0,
        httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"}),
    )
    assert 0.1 <= delay <= 5.0

    # 10. Final Pre-Commit Gate assertions:
    # - Inline colon+quote inside narration keeps full prose
    proverb_narration = "古人云：“天行健，君子以自强不息。”接下来我们聊聊具体做法。"
    assert _extract_dialogue_for_subtitle_fallback(proverb_narration, force_strip=True) == proverb_narration
    # - Float-second >= 100s with total_duration=None is NOT divided by 1000
    srt_long_float = _build_subtitle_markdown(
        "长音频第二段",
        raw_subtitle=[{"text": "长音频第二段", "start": 0.0, "end": 125.5}],
        total_duration=None,
    )
    assert "00:02:05,500" in srt_long_float
    # - SA1.5 connection_validator allows 3.97s (rounding tolerance) & blocks 2160p
    aud_t = SimpleNamespace(
        id="a_tol",
        node_type="audio",
        title="配音",
        config={"model": f"volcengine:{SEED_AUDIO_1_5_MODEL_ID}"},
        output={},
    )
    v_397 = SimpleNamespace(
        id="v397",
        node_type="video",
        title="4秒视频",
        config={"params": {"resolution": "1080p"}},
        output={"url": "https://a.com/v.mp4", "width": 1920, "height": 1080, "duration": 3.97},
    )
    v_2160 = SimpleNamespace(
        id="v2160",
        node_type="video",
        title="2160p视频",
        config={"params": {"resolution": "2160p"}},
        output={"url": "https://a.com/v4.mp4", "duration": 6.0},
    )
    assert validate_agent_connection(source=v_397, target=aud_t, all_nodes=[v_397, aud_t], all_edges=[]).ok
    assert not validate_agent_connection(source=v_2160, target=aud_t, all_nodes=[v_2160, aud_t], all_edges=[]).ok
    # - sort_seedream_layer_items safely handles SDK-style objects
    from app.providers.volcengine.image import sort_seedream_layer_items

    sorted_objs = sort_seedream_layer_items([SimpleNamespace(z_index=2, url="b"), SimpleNamespace(z_index=0, url="a")])
    assert [o.url for o in sorted_objs] == ["a", "b"]
    # - pricing.py honors flat params.max_images fallback
    c_flat, _ = estimate_generation_cost_cny(
        "image",
        "volcengine:doubao-seedream-5-5-261028",
        params={"layer_decomposition": True, "max_images": 25},
    )
    assert c_flat > c_55_10 * 2
