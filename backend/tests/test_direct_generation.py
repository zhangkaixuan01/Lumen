"""Contracts shared by direct jobs, agent attempts and simulated generation."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.orchestration.direct_dispatch import Dispatch
from app.orchestration.direct_inputs import (
    GenerationInput,
    next_version,
    prepare_prompt,
    resolve_image_settings,
    split_inputs,
)
from app.orchestration.direct_result import AudioOutput, VoiceResolution, merge_config
from app.orchestration.direct_runner import ExecutionCancelledError, GenerationAttempt
from app.orchestration.task_executor import _can_replay_generation


def test_request_only_values_never_enter_the_persisted_params():
    params = {
        "_explicit_character_ids": ["x", " y "],
        "character_ids": ["x"],
        "mask_url": "fallback",
        "mask_bbox_pct": {"x": 0},
        "_ephemeral_inpaint": {"mask_url": "nested", "point_tags": ["here"]},
        "draft_task_id": " draft ",
        "last_skip_reason": "skipped",
        "confirm_overwrite": "yes",
        "seed": 0,
        "watermark": False,
    }
    split = split_inputs("image", params, {"mask_url": "explicit"})
    assert split.persisted_params == {"character_ids": ["x"], "seed": 0, "watermark": False}
    assert split.character_ids == ["x", "y"] and split.confirm_overwrite
    assert split.inpaint == {"mask_url": "explicit", "mask_bbox_pct": {"x": 0}, "point_tags": ["here"]}
    assert split.draft_task_id is None
    assert params["_ephemeral_inpaint"]["mask_url"] == "nested"
    video = split_inputs("video", params, None)
    assert video.draft_task_id == "draft" and video.inpaint["mask_url"] == "nested"
    assert split_inputs("image", {"mask_url": "legacy"}, {}).inpaint == {"mask_url": "legacy"}


@pytest.mark.parametrize("kind", ["text", "image", "audio", "video"])
def test_upstream_caption_scope_and_prompt_limits(kind):
    options = dict(
        node_type=kind,
        prompt="ask",
        upstream="x" * 401,
        captions="caption",
        execution_mode="manual",
        inject_upstream_text=True,
        is_image_layer_decomp=False,
        draft_task_id=None,
    )
    result = prepare_prompt(**options)
    assert ("caption" in result.upstream) == (kind == "text")
    if kind == "audio":
        assert result.effective == "ask"
    elif kind == "text":
        assert result.effective.endswith("caption")
        assert len(prepare_prompt(**{**options, "execution_mode": "agent"}).capped) == 400
    else:
        assert result.capped == "x" * 400
        special = {"draft_task_id": "draft"} if kind == "video" else {"is_image_layer_decomp": True}
        assert prepare_prompt(**{**options, **special}).effective == "ask"
    assert prepare_prompt(**{**options, "inject_upstream_text": False}).effective == "ask"


def test_inpaint_ratio_prefers_the_current_source_then_explicit_choice():
    options = dict(
        node_type="image",
        params={},
        prompt="",
        eff_inpaint={"mask_url": "mask"},
        prev_output={"url": "old", "ratio": "1:1"},
        production_bible={"default_ratio": "16:9"},
        upstream_images=[{"width": 720, "height": 1280}],
    )
    assert resolve_image_settings(**options).ratio == "9:16"
    assert resolve_image_settings(**{**options, "params": {"ratio": "4:3"}}).ratio == "4:3"
    assert resolve_image_settings(**{**options, "upstream_images": []}).ratio == "1:1"


def test_migrated_clone_respects_new_voice_and_prompt_while_waiting():
    params = {"voice_clone_id": "old", "voice_id": "legacy"}
    inputs = GenerationInput(
        prompt="sent",
        model_spec="model",
        params=params,
        prev_output={},
        next_version=1,
        watermark=False,
        owner_user_id="owner",
    )
    voice = VoiceResolution(
        clone_id="migrated",
        row=None,
        source_url="",
        model_spec="model",
        upstream_url="",
        explicit_url="",
        param_url="",
        upstream_title="",
        migrated=True,
        mismatched=True,
        dashscope=True,
        from_card=False,
        connected=False,
    )
    audio = AudioOutput(duration=1, suppress_fallback=False, purpose="voice", voice=voice)
    config = {"prompt": "new", "model": "model", "params": params}
    assert merge_config(config, inputs, audio) == {
        "prompt": "new",
        "model": "model",
        "params": {"voice_clone_id": "migrated", "purpose": "voice"},
    }
    edited = {"voice_clone_id": "other", "voice_id": "new selection", "purpose": "song"}
    assert merge_config({**config, "params": edited}, inputs, audio)["params"] == edited
    assert merge_config({**config, "model": "other"}, inputs, audio)["params"] == params
    assert params["voice_clone_id"] == "old" and params["voice_id"] == "legacy"
    assert next_version(4, {"versions": [{"version": 6}, {"version": 2}]}) == 7
    assert next_version(1, {}) == 1


def _dispatch():
    return Dispatch(
        attempt=GenerationAttempt(),
        guard=AsyncMock(),
        progress=AsyncMock(),
        cancelled=AsyncMock(return_value=False),
        begin_audit=AsyncMock(),
    )


async def test_voice_enrollment_has_its_own_paid_boundary():
    dispatch = _dispatch()
    dispatch.guard.side_effect = ExecutionCancelledError()
    with pytest.raises(ExecutionCancelledError):
        await dispatch.before_enroll()
    assert not dispatch.attempt.started
    dispatch.guard.side_effect = None
    await dispatch.before_enroll()
    assert dispatch.attempt.started and not dispatch.dispatched
    assert not _can_replay_generation(dispatch.attempt, TimeoutError(), resume_id=None, terminal=False)
    for method in ("POST", "GET"):
        request = httpx.Request(method, "https://example.invalid")
        rejection = httpx.HTTPStatusError("rejected", request=request, response=httpx.Response(429, request=request))
        assert _can_replay_generation(dispatch.attempt, rejection, resume_id=None, terminal=False) == (method == "POST")


async def test_video_acceptance_and_retry_are_independent():
    dispatch = _dispatch()
    audit = SimpleNamespace(bind=nullcontext, finish=AsyncMock())
    dispatch.begin_audit.return_value = audit
    with pytest.raises(TimeoutError):
        async with dispatch.audit(None, category="video", parent_vendor_task_id="draft") as handle:
            with dispatch.submit(handle, wait_for_task_id=True):
                assert dispatch.attempt.started and not dispatch.dispatched
                raise TimeoutError()
    assert not dispatch.attempt.received
    assert audit.finish.await_args.kwargs["parent_vendor_task_id"] == "draft"
    assert not _can_replay_generation(dispatch.attempt, TimeoutError(), resume_id=None, terminal=False)
    assert _can_replay_generation(dispatch.attempt, TimeoutError(), resume_id="accepted", terminal=False)
    assert not _can_replay_generation(dispatch.attempt, TimeoutError(), resume_id="accepted", terminal=True)
