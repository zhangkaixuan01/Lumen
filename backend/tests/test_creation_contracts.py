"""5D. No provider traffic. Use real request builders and probe a short local file."""

import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import imageio_ffmpeg
import pytest
from fastapi import HTTPException
from PIL import Image

from app.api.v1.settings import _build_state
from app.core.config import get_settings
from app.core.delivery import delivery_reply, file_summary
from app.core.media_versions import activate_version
from app.core.pricing import estimate_generation_cost_cny
from app.core.user_credentials import (
    apply_user_credentials_patch,
    assert_registry_can_generate,
    registry_for_user,
    require_user_credentials_for_generation,
)
from app.core.video_audio import video_audio_params
from app.evals.graders import evaluate_code_checks
from app.models.user import User
from app.orchestration.approvals import verify_reviewed_quote
from app.orchestration.generation_budget import approval_quote
from app.orchestration.media_facts import delivered_facts
from app.orchestration.video_poll import poll_inputs, snapshot_for
from app.providers import VideoGenerationRequest
from app.providers.volcengine.client import classify_ark_probe_response, probe_volcengine_models
from app.providers.volcengine.video import VolcengineVideoProvider
from app.schemas.execution import ReviewedTask
from app.services.canvas_projection import shared_config, shared_output
from app.services.video_clip import _run_video_clips_pipeline_sync

MATRIX = json.loads((Path(__file__).parent / "fixtures/model_credentials.json").read_text())
VIDEO = "volcengine:doubao-seedance-2-5-260628"


def configured(*fields):
    user = User(username="creation", nickname="creation", password_hash="unused")
    apply_user_credentials_patch(user, dict.fromkeys(fields, "fixture"))
    return user


@pytest.mark.parametrize("case", MATRIX["cases"])
def test_credentials_match_at_enqueue_and_execution(case):
    user = configured(*case["fields"])
    state = _build_state(user)
    registry = registry_for_user(user)
    assert state.volcengine_icl_train_enabled is case["training"]
    for index, (model, allowed) in enumerate(zip(MATRIX["models"], case["allowed"], strict=True)):
        args = dict(modality="audio" if index < 3 else "video", model_spec=model)
        if allowed:
            require_user_credentials_for_generation(user, **args)
            assert_registry_can_generate(registry, **args)
        else:
            with pytest.raises(HTTPException) as denied:
                require_user_credentials_for_generation(user, **args)
            with pytest.raises(RuntimeError) as blocked:
                assert_registry_can_generate(registry, **args)
            assert denied.value.detail == str(blocked.value)


def test_explicit_alias_and_automatic_audio_are_distinct():
    user = configured("deepseek_api_key")
    for spec in (None, "auto", "deepseek:deepseek-tts"):
        require_user_credentials_for_generation(user, modality="audio", model_spec=spec)
    for spec in ("seed-audio", "seed-audio-1.0", "Seed Audio 1.0", "flash", "seed-icl-2.0"):
        with pytest.raises(HTTPException, match="语音"):
            require_user_credentials_for_generation(user, modality="audio", model_spec=spec)
    with pytest.raises(HTTPException):
        require_user_credentials_for_generation(user, requires_agent=True, model_spec="volcengine:doubao-seed-evolving")


@pytest.mark.parametrize(
    ("code", "err", "status"),
    [
        (200, "", "error"),
        (201, "other", "error"),
        (400, "other", "error"),
        (400, "InvalidParameter", "error"),
        (401, "", "auth_error"),
        (402, "", "quota_error"),
        (403, "AccessDenied", "auth_error"),
        (403, "ModelNotOpen", "not_activated"),
        (429, "LimitExceeded", "error"),
        (429, "QuotaExceeded", "quota_error"),
        (503, "", "error"),
    ],
)
def test_ark_probe_scope(code, err, status):
    value, detail = classify_ark_probe_response(code, {"error": {"code": err, "message": "private upstream"}})
    assert value == status and "private" not in detail and "开通可用" not in detail
    assert classify_ark_probe_response(
        400, {"error": {"code": "InvalidParameter", "message": "messages must not be empty"}}
    ) == ("available", "已通过请求检查，未验证生成")


@pytest.mark.parametrize("field", ["generate_audio", "with_audio", "audio"])
def test_legacy_silent_video_is_quoted_sent_and_polled_as_silent(field):
    params = video_audio_params(VIDEO, {field: False})
    assert params == {"generate_audio": False}
    quote = approval_quote("video", VIDEO, {field: False}, 1.0)
    assert quote == approval_quote("video", VIDEO, params, 1.0)
    assert quote != approval_quote("video", VIDEO, {"generate_audio": True}, 1.0)
    verify_reviewed_quote(ReviewedTask(estimated_cny=1, generate_audio=False), 1.0, params, None)
    with pytest.raises(HTTPException) as changed:
        verify_reviewed_quote(ReviewedTask(estimated_cny=1, generate_audio=True), 1.0, params, None)
    assert changed.value.status_code == 409
    provider = VolcengineVideoProvider(get_settings())
    req = VideoGenerationRequest(model_id=VIDEO.split(":")[1], prompt="test", **params)
    assert provider.build_create_kwargs(req)["generate_audio"] is False
    plan = SimpleNamespace(request=req, provider=provider, audit={"action": "video"}, seed=None)
    snapshot = json.loads(json.dumps(snapshot_for(plan, "submitted", "test")))
    assert poll_inputs(snapshot, "submitted", "changed")[2]["generate_audio"] is False
    snapshot["request"]["generate_audio"] = True
    assert poll_inputs(snapshot, "submitted", "changed")[2]["generate_audio"] is True


def test_boolean_audio_is_model_local_and_references_are_preserved():
    for asset in ("file.wav", {"id": "ref"}, ["ref"], "false", 0):
        assert video_audio_params(VIDEO, {"audio": asset}) == {"audio": asset}
    assert video_audio_params("kling:kling-v3", {"sound": "off", "audio": True}) == {
        "generate_audio": False,
        "audio": True,
    }
    for sound in ("yes", "native", True):
        assert video_audio_params("kling:kling-v3", {"sound": sound}) == {"generate_audio": True}
        assert approval_quote("video", "kling:kling-v3", {"sound": sound}, 1) == approval_quote(
            "video", "kling:kling-v3", {"generate_audio": True}, 1
        )
    for params in (
        {"audio": False, "generate_audio": True},
        {"audio": False, "reference_audios": ["ref"]},
        {"with_audio": False, "audio_drive_duration": 0},
        {"generate_audio": "maybe"},
    ):
        with pytest.raises(ValueError):
            video_audio_params(VIDEO, params)
    assert video_audio_params(VIDEO, {"generate_audio": None}) == {}


@pytest.mark.parametrize(
    ("source", "description", "has_audio", "signal"),
    [
        (None, "无音轨", False, None),
        ("anullsrc", "有静音音轨", True, False),
        ("sine=frequency=330", "仍含声音", True, True),
    ],
)
def test_file_facts_are_independent_of_request_preview_and_transcript(tmp_path, source, description, has_audio, signal):
    file = tmp_path / "delivery.mp4"
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi", "-i", "color=s=128x96:r=25"]
    if source:
        cmd.extend(["-f", "lavfi", "-i", source])
    subprocess.run([*cmd, "-t", "1", "-c:v", "libx264", "-c:a", "aac", str(file)], check=True, timeout=15)
    facts = delivered_facts("video", None, file)
    assert facts["has_audio"] is has_audio
    assert facts.get("has_audio_signal") is signal
    assert facts["duration_sec"] == pytest.approx(1, abs=0.05)
    assert delivered_facts("video", file.read_bytes(), None) == facts
    if signal:
        facts["audio_mismatch"] = True
        before = file.read_bytes()
        meta = []
        [(_, copy, _, _)] = _run_video_clips_pipeline_sync(
            ffmpeg_exe=imageio_ffmpeg.get_ffmpeg_exe(),
            src_video_path=file,
            has_audio=False,
            clip_specs=[(0, 1, "silent")],
            raw_subtitle_text="",
            work_dir=tmp_path / "clip",
            output_meta=meta,
        )
        assert delivered_facts("video", copy, None)["has_audio"] is False
        assert meta[0]["has_audio"] is False
        assert file.read_bytes() == before
    summary = file_summary(facts)
    assert description in summary and " 秒" in summary
    reply = delivery_reply("构图清晰。视频无音轨，画面 64×48，未检测到语音。", [("V1", summary)])
    assert "构图清晰" in reply and "128×96" in reply and "64×48" not in reply and "未检测" not in reply
    assert description in reply


def test_missing_media_does_not_turn_into_silence_and_full_image_wins():
    assert delivered_facts("video", b"bad", None) == {}
    for size in (1200, 300):
        buf = io.BytesIO()
        Image.new("RGB", (size, size // 2)).save(buf, "PNG")
        assert delivered_facts("image", buf.getvalue(), None) == {"width": size, "height": size // 2}
    assert delivery_reply("视频无音轨。", [("V1", "")]) == "V1 · 已生成"


def test_media_checks_preserve_titles_and_adjacent_failure_and_cost_notes():
    files = [("V1", "有音轨且含声音")]
    creative = "短片《无声》用冷色表现海岸。"
    assert delivery_reply(creative, files) == creative
    reply = delivery_reply(creative + "主图已完成，分辨率为 320×180，配音失败。视频无音轨，已用 ¥2。", files)
    assert creative in reply and "主图已完成，配音失败。" in reply and "已用 ¥2。" in reply
    assert "320×180" not in reply and "无音轨" not in reply and "有音轨且含声音" in reply


def test_sfx_is_not_assumed_to_last_half_a_minute():
    for model, amount in zip(MATRIX["models"][1:3], [0.0107, 0.0667], strict=True):
        for params in (
            {"duration": 4},
            {"duration_sec": "4s"},
            {"duration_ms": 4000},
            {"duration_ms": "4000ms"},
            {"prompt": "4 秒海浪"},
            {"prompt": "4s海浪"},
            {"prompt": "音效，时长：4秒"},
        ):
            assert estimate_generation_cost_cny("audio", model, {**params, "purpose": "sfx"}) == (amount, False)
    assert estimate_generation_cost_cny("audio", MATRIX["models"][2], {"purpose": "sfx"}) == (0.5, False)


@pytest.mark.parametrize(("reply", "ok"), [("水" * 15 + "。", True), ("水" * 16, False), ("...", False)])
def test_short_caption_adherence_is_observed_without_retries(reply, ok):
    _, results = evaluate_code_checks({"max_reply_han": 15}, {"final_reply": reply})
    assert next(row["passed"] for row in results if row["name"] == "max_reply_han") is ok


def test_version_switch_resets_sound_and_shares_only_a_boolean_legacy_field():
    facts = dict(has_audio=True, has_audio_signal=True, audio_mismatch=True, duration_sec=4.01)
    out = {"has_audio": False, "url": "new"}
    activate_version(out, {"url": "old", **facts}, 1, {})
    assert all(shared_output(out)[k] == v for k, v in facts.items())
    activate_version(out, {"url": "new", "has_audio": False}, 2, {})
    assert out["has_audio"] is False
    assert not {"audio_mismatch", "has_audio_signal", "duration_sec"}.intersection(out)
    assert shared_config({"params": {"audio": False}})["params"]["audio"] is False
    assert not shared_config({"params": {"audio": "private"}})["params"]
    assert delivery_reply("无声的告别。", [("V", "")]) == "无声的告别。"
    assert video_audio_params("minimax:MiniMax-Hailuo-2.3-Fast", {})["generate_audio"] is False
    with pytest.raises(ValueError, match="冲突"):
        video_audio_params("dashscope:wan2.2-s2v", {"generate_audio": False})


def test_sfx_does_not_treat_a_cue_or_range_as_a_total_length():
    for duration, expected in [("4秒", 0.5), (1, 0.0001)]:
        assert estimate_generation_cost_cny(
            "audio", MATRIX["models"][2], {"purpose": "sfx", "duration_ms": duration}
        ) == (expected, False)
    for prompt in ("第4秒敲鼓", "4-6s", "4 秒海浪，3 秒风声", "4 秒后敲鼓", "4s later, bells ring"):
        params = {"audio_task_type": "sound_effect", "prompt": prompt}
        assert estimate_generation_cost_cny("audio", MATRIX["models"][2], params) == (0.5, False)


async def test_scoped_check_only_probes_catalog_target_and_does_not_echo_exception(monkeypatch):
    requests = []

    async def post(client, url, *, headers, json):
        requests.append(json)
        raise httpx.ReadTimeout("upstream credential")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    async def probe(model):
        return await probe_volcengine_models("fixture", base_url="https://fixture.invalid", model_id=model)

    assert (await probe("unknown"))["models"] == []
    report = await probe(VIDEO)
    assert requests == [{"model": VIDEO.split(":")[1], "content": []}]
    assert report["checked_at"] and report["models"][0]["status"] == "error"
    assert "upstream credential" not in str(report)
