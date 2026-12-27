"""Offline regression tests at the final transport and storage boundaries."""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.agents.audio_guardrails import check_spoken_script_length, validate_audio_batch
from app.core.config import Settings
from app.orchestration import direct_text
from app.orchestration.direct_dispatch import ExecutionCancelledError
from app.orchestration.media_result import persist_media_result
from app.providers.base import (
    AudioGenerationRequest,
    ImageGenerationRequest,
    TextGenerationRequest,
    VideoGenerationRequest,
)
from app.providers.dashscope.image import DashScopeImageProvider
from app.providers.dashscope.video import DashScopeVideoProvider
from app.providers.minimax.llm import MiniMaxLLMProvider
from app.providers.minimax.video import MiniMaxVideoProvider
from app.providers.volcengine.audio import SEED_AUDIO_1_5_MODEL_ID, VolcengineAudioProvider
from app.providers.volcengine.video import VolcengineVideoProvider
from app.storage import base
from app.storage.generation import GenerationUploads, current_uploads
from app.storage.local import LocalStorageProvider


@pytest.fixture
def config(tmp_path):
    return Settings(
        _env_file=None,
        dashscope_api_key="fake",
        minimax_api_key="fake",
        volcengine_ark_api_key="fake",
        storage_local_root=str(tmp_path),
    )


@pytest.mark.parametrize("mode", ["image", "s2v"])
async def test_stop_during_temporary_upload_never_submits(config, monkeypatch, mode):
    transport = SimpleNamespace(post=AsyncMock())
    stopped = False

    async def upload(*args, **kwargs):
        nonlocal stopped
        stopped = True
        return "oss://temporary/image"

    async def check():
        return stopped

    fake_upload = AsyncMock(side_effect=upload)
    frame = "data:image/png;base64,YQ=="
    if mode == "s2v":
        provider = DashScopeVideoProvider(config)
        monkeypatch.setattr(provider, "_upload_data_uri_to_dashscope_oss", fake_upload)
        op = provider.generate_video(
            VideoGenerationRequest(
                "wan2.2-s2v", "", first_frame_url=frame, reference_audio_urls=["data:audio/wav;base64,YQ=="]
            ),
            cancel_check=check,
        )
    else:
        provider = DashScopeImageProvider(config)
        monkeypatch.setattr("app.providers.dashscope.image._INLINE_DATA_URI_UPLOAD_THRESHOLD_BYTES", 0)
        monkeypatch.setattr("app.providers.dashscope.image.upload_data_uri_to_dashscope_oss", fake_upload)
        op = provider.generate_image(
            ImageGenerationRequest("qwen-image-3.0-pro", "test", reference_image_urls=[frame]), cancel_check=check
        )
    monkeypatch.setattr(provider, "_borrow_http_client", lambda: contextlib.nullcontext(transport))
    with pytest.raises(ExecutionCancelledError):
        await op
    fake_upload.assert_awaited_once()
    transport.post.assert_not_awaited()


@pytest.mark.parametrize("name", ["minimax", "volcengine"])
async def test_stop_before_fallback_does_not_post_twice(config, monkeypatch, name):
    stopped = False

    async def check():
        return stopped

    async def reject(*args, **kwargs):
        nonlocal stopped
        stopped = True
        if name == "minimax":
            return httpx.Response(200, json={"base_resp": {"status_code": 2013}})
        raise RuntimeError("ModelNotOpen")

    create = AsyncMock(side_effect=reject)
    if name == "minimax":
        provider = MiniMaxVideoProvider(config)
        monkeypatch.setattr(
            provider, "_borrow_http_client", lambda: contextlib.nullcontext(SimpleNamespace(post=create))
        )
        request = VideoGenerationRequest(
            "MiniMax-Hailuo-2.3-Fast", "test", first_frame_url="https://cdn.example.com/a.png"
        )
    else:
        provider = VolcengineVideoProvider(config)
        tasks = SimpleNamespace(create=create)
        monkeypatch.setattr(
            provider, "_get_ark", lambda: SimpleNamespace(content_generation=SimpleNamespace(tasks=tasks))
        )
        request = VideoGenerationRequest("doubao-seedance-2-6-261215", "test")
    with pytest.raises(ExecutionCancelledError):
        await provider.generate_video(request, cancel_check=check)
    create.assert_awaited_once()


@pytest.mark.parametrize(
    ("model", "limit"),
    [
        ("volcengine:seed-audio-1.0", 3000),
        ("volcengine:" + SEED_AUDIO_1_5_MODEL_ID, 10000),
        ("volcengine:seed-icl-2.0", 3000),
        ("minimax:speech-2.8-hd", 10000),
        ("dashscope:cosyvoice-v3-plus", 5000),
        ("dashscope:qwen3-tts-vc-realtime-2026-01-15", 5000),
        ("deepseek:deepseek-tts", 5000),
    ],
)
def test_audio_script_boundary_is_unicode_and_model_specific(model, limit):
    node = SimpleNamespace(node_type="audio", title="voice")
    for length in (limit - 1, limit):
        text = "字" * (length - 1) + "😊"
        assert validate_audio_batch([(node, model, {"purpose": "voice"}, text)], f"只读“{text}”") == [0]
    with pytest.raises(ValueError, match=str(limit)):
        validate_audio_batch([(node, model, {"purpose": "voice"}, text + "尾")], "")
    if "1-5" in model:
        check_spoken_script_length(text + "尾", model, {"audio_task_type": "dubbing"})
    else:
        check_spoken_script_length("参考 @音频1 的音色，以自然温和的语气说：" + text, model)


@pytest.mark.parametrize(("model", "limit"), [("seed-audio-1.0", 3000), (SEED_AUDIO_1_5_MODEL_ID, 10000)])
def test_seed_audio_final_request_preserves_last_char_or_refuses(config, model, limit):
    provider = VolcengineAudioProvider(config)
    make = provider.build_audio_create_payload if limit == 3000 else provider.build_ark_audio_1_5_payload
    text = "甲" * (limit - 1) + "尾"
    result = make(AudioGenerationRequest(model, text))
    assert (result["text_prompt"] if limit == 3000 else result["content"][0]["text"]) == text
    with pytest.raises(ValueError, match=str(limit)):
        make(AudioGenerationRequest(model, text + "。"))


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectTimeout])
async def test_audio_ambiguous_timeout_does_not_repeat_creation(config, monkeypatch, failure):
    provider = VolcengineAudioProvider(config)
    post = AsyncMock(side_effect=failure("timeout"))
    monkeypatch.setattr(
        provider, "_borrow_http_client", lambda **kw: contextlib.nullcontext(SimpleNamespace(post=post))
    )
    with pytest.raises(RuntimeError, match="timeout"):
        await provider.generate_audio(AudioGenerationRequest(SEED_AUDIO_1_5_MODEL_ID, "voice"))
    assert post.await_count == (1 if failure == httpx.ReadTimeout else 2)


@pytest.mark.parametrize(
    ("content", "reason"), [(None, "length"), (" \n", "stop"), ("片段", "length"), ("完成", "stop")]
)
async def test_empty_text_fails_while_partial_output_is_preserved(config, monkeypatch, content, reason):
    provider = MiniMaxLLMProvider(config)
    create = AsyncMock(
        return_value={
            "id": "rid",
            "usage": {"total_tokens": 3},
            "choices": [{"finish_reason": reason, "message": {"content": content, "reasoning_content": "thinking"}}],
        }
    )
    monkeypatch.setattr(
        provider,
        "_get_openai",
        lambda: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    request = TextGenerationRequest("MiniMax-M4", "test")
    audit = SimpleNamespace(finish=AsyncMock())
    dispatch = SimpleNamespace(
        audit=lambda *a, **kw: contextlib.nullcontext(audit), submit=lambda *a: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        direct_text, "_prepare_text", AsyncMock(return_value=direct_text._TextPlan(provider, request, {}))
    )
    op = direct_text.generate_text(
        SimpleNamespace(db=None), None, dispatch, slotted_ctx=None, effective_prompt="", all_ref_images=[]
    )
    if not (content or "").strip():
        with pytest.raises(ValueError, match="正文"):
            await op
        assert audit.finish.await_args.kwargs["status"] == "failed"
    else:
        result = await op
        assert result.entry["text"] == content
        assert bool(result.entry.get("incomplete")) == (reason == "length")
    assert audit.finish.await_args.kwargs["usage"]["total_tokens"] == 3
    assert audit.finish.await_args.kwargs["vendor_request_id"] == "rid"


def _fake_get(monkeypatch, responses):
    def fetch(method, url):
        assert method == "GET"
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        result.request = httpx.Request(method, url)
        return contextlib.nullcontext(result)

    stream = Mock(side_effect=fetch)
    monkeypatch.setattr(
        base, "_borrow_mirror_http_client", lambda timeout: contextlib.nullcontext(SimpleNamespace(stream=stream))
    )
    return stream


@pytest.mark.parametrize(
    ("status", "mime", "data"),
    [
        (200, "text/html", b"<html>expired"),
        (200, "image/png", b'{"error":"bad"}'),
        (200, "audio/wav", b"RIFF"),
        (200, "application/octet-stream", b"\xef\xbb\xbf <!DOCTYPE HTML>"),
        (200, "image/png", b"RIFF1234WAVE"),
        (403, "text/plain", b"forbidden"),
        (200, "image/png", b"x" * 100),
    ],
)
async def test_mirror_rejects_expired_wrong_or_oversize_results(config, monkeypatch, status, mime, data):
    store = LocalStorageProvider(config)
    stream = _fake_get(monkeypatch, iter([httpx.Response(status, headers={"content-type": mime}, content=data)]))
    pending = []
    node = SimpleNamespace(id="n", canvas_id="c", node_type="image", title="a")
    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        await persist_media_result(
            None,
            node,
            store,
            "https://cdn.example.com/file",
            None,
            "image/png",
            max_mirror_bytes=60,
            pending_assets=pending,
        )
    assert not pending and not list(store.root.rglob("*"))
    stream.assert_called_once()


async def test_mirror_restarts_interrupted_get_without_duplicating_bytes(config, monkeypatch):
    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"broken" * 14000
            raise httpx.ReadError("interrupted")

    store = LocalStorageProvider(config)
    content = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" />'
    stream = _fake_get(
        monkeypatch,
        iter(
            [
                httpx.Response(200, stream=Interrupted()),
                httpx.Response(429),
                httpx.Response(302, headers={"location": "/ok"}),
                httpx.Response(200, content=content),
            ]
        ),
    )
    stored = await store.mirror_from_url("https://cdn.example.com/media", fallback_content_type="image/svg+xml")
    assert stream.call_count == 4 and await store.get_bytes(stored.object_key) == content


async def test_mirror_cancel_during_retry_and_budget(config, monkeypatch):
    store = LocalStorageProvider(config)
    stream = _fake_get(monkeypatch, iter([httpx.Response(503), httpx.Response(503)]))
    token = current_uploads.set(GenerationUploads(store, AsyncMock(side_effect=[False, True])))
    try:
        with pytest.raises(ExecutionCancelledError):
            await store.mirror_from_url("https://cdn.example.com/media")
    finally:
        current_uploads.reset(token)
    stream.assert_called_once()
    with pytest.raises(TimeoutError):
        await store.mirror_from_url("https://cdn.example.com/media", timeout_seconds=0.05)
    assert stream.call_count == 2


async def test_sandbox_svg_preview_is_not_an_exception_for_real_video(config):
    store = LocalStorageProvider(config)
    node = SimpleNamespace(id="n", canvas_id="c", node_type="video", title="preview")
    with pytest.raises(ValueError, match="媒体类型"):
        await persist_media_result(None, node, store, None, b"<svg/>", "image/svg+xml", pending_assets=[])
    entry = await persist_media_result(
        None, node, store, None, b"<svg/>", "image/svg+xml", pending_assets=[], sandbox_video_preview=True
    )
    assert await store.get_bytes(entry["object_key"]) == b"<svg/>"


async def test_generation_uploads_reclaim_parallel_sidecars_and_leave_history(config):
    from app.storage.media import upload_media_bytes

    store = LocalStorageProvider(config)
    old = await store.put_bytes(b"history", object_key="canvas/n/history.png")
    batch = GenerationUploads(store, AsyncMock(return_value=False))
    token = current_uploads.set(batch)
    try:
        await asyncio.gather(
            *(
                upload_media_bytes(store, b"sidecar", object_key=f"canvas/n/frames/{n}.jpg", content_type="image/jpeg")
                for n in range(4)
            )
        )
        with pytest.raises(ValueError):
            await upload_media_bytes(store, b"", object_key="canvas/n/fail.mp4", content_type="video/mp4")
    finally:
        current_uploads.reset(token)
        await batch.cleanup(None, "n")
    assert len(batch.keys) == 4
    assert [await store.get_bytes(key) for key in batch.keys] == [None] * 4
    assert await store.get_bytes(old.object_key) == b"history"


async def test_resumed_dispatch_refuses_new_creation_even_for_legacy_provider_retries():
    from app.orchestration.direct_dispatch import Dispatch, GenerationAttempt
    from app.providers._async_utils import before_submission

    guard = AsyncMock()
    dispatch = Dispatch(
        attempt=GenerationAttempt(),
        guard=guard,
        cancelled=AsyncMock(return_value=False),
        progress=AsyncMock(),
        begin_audit=AsyncMock(),
    )
    with pytest.raises(ValueError, match="禁止创建"):
        with dispatch.submit(SimpleNamespace(bind=contextlib.nullcontext), poll_only=True):
            await before_submission()
    guard.assert_not_awaited()
    with dispatch.submit(SimpleNamespace(bind=contextlib.nullcontext)):
        await before_submission()
    guard.assert_awaited_once()


@pytest.mark.parametrize("committed", [False, True])
async def test_generated_subtitle_files_follow_generation_transaction(config, committed):
    from app.orchestration.audio_subtitles import _maybe_offload_large_srt

    storage = LocalStorageProvider(config)
    batch = GenerationUploads(storage, AsyncMock(return_value=False))
    token = current_uploads.set(batch)
    full = "字幕" * 18000
    try:
        for suffix in ("subtitle", "subtitle_source"):
            excerpt, url = await _maybe_offload_large_srt(
                full,
                storage=storage,
                canvas_id="c",
                node_id="n",
                suffix=suffix,
            )
            assert url and len(excerpt) < len(full)
        batch.committed = committed
    finally:
        current_uploads.reset(token)
        await batch.cleanup(None, "n")
    assert len(batch.keys) == 2
    for key in batch.keys:
        assert await storage.get_bytes(key) == (full.encode() if committed else None)


async def test_deepseek_secondary_audit_loses_permission_before_any_paid_request(config, monkeypatch):
    from app.providers._async_utils import submission_guard
    from app.providers.deepseek import llm

    provider = llm.DeepSeekLLMProvider(config.model_copy(update={"deepseek_api_key": "test"}))
    create = AsyncMock()
    monkeypatch.setattr(provider, "_get_client", lambda: SimpleNamespace(responses=SimpleNamespace(create=create)))
    audit = SimpleNamespace(finish=AsyncMock(), bind=contextlib.nullcontext)

    async def guard():
        if llm.begin_audit.await_count:
            raise ExecutionCancelledError("permission lost")

    monkeypatch.setattr(llm, "begin_audit", AsyncMock(return_value=audit))
    token = submission_guard.set(guard)
    try:
        with pytest.raises(ExecutionCancelledError):
            await provider.generate_text(TextGenerationRequest("deepseek-pro", "text", image_urls=["image"]))
    finally:
        submission_guard.reset(token)
    create.assert_not_awaited()
    audit.finish.assert_awaited_once()
    assert audit.finish.await_args.kwargs["status"] == "cancelled"


@pytest.mark.parametrize(
    ("url", "content"),
    [
        ("data:image/png;base64,bG9uZw==", None),
        ("data:image/png;base64,eA==@", None),
        ("data:text/html,%3Chtml%3E", None),
        ("data:audio/wav;base64,YQ==", None),
        (None, b"long"),
    ],
)
async def test_inline_outputs_enforce_content_and_size_before_upload(config, url, content):
    store = LocalStorageProvider(config)
    pending = []
    node = SimpleNamespace(id="n", canvas_id="c", node_type="image", title="preview")
    with pytest.raises(ValueError):
        await persist_media_result(
            None, node, store, url, content, "image/png", pending_assets=pending, max_mirror_bytes=3
        )
    assert not pending and not list(store.root.rglob("*"))


async def test_failed_overflow_mirrors_do_not_survive_in_the_image_manifest(config, monkeypatch):
    from app.orchestration import direct_image
    from app.providers.base import MediaGenerationResult

    monkeypatch.setattr(direct_image, "MAX_SPAWNED_LAYER_NODES", 0)
    monkeypatch.setattr(direct_image, "release_readonly_tx", AsyncMock())
    primary = "data:image/png;base64,iVBORw0KGgo="
    good = "data:image/png;base64,iVBORw0KGgo%3D"
    bad = ["data:image/png;base64,PGh0bWw+", "data:audio/wav;base64,YQ==", "https://cdn.invalid/expired"]
    storage = LocalStorageProvider(config)
    monkeypatch.setattr(storage, "mirror_from_url", AsyncMock(side_effect=ValueError("bad media")))
    plan = SimpleNamespace(
        request=ImageGenerationRequest("seedream", "", layer_decomposition=True),
        provider=SimpleNamespace(provider_name="volcengine"),
        transparent_bg=False,
        bbox=None,
        base_url=None,
        original=None,
        seed=None,
    )
    node = SimpleNamespace(id="n", canvas_id="c", node_type="image", title="preview")
    io = SimpleNamespace(node=node, db=None, storage=storage, persist=persist_media_result)
    inputs = SimpleNamespace(owner_user_id="u", prompt="", watermark=False, next_version=1)
    result = await direct_image._convert_image(
        io,
        inputs,
        plan,
        MediaGenerationResult(
            "volcengine", "seedream", media_url=primary, mime_type="image/png", extra_media_urls=[*bad, good]
        ),
        SimpleNamespace(finish=AsyncMock()),
    )
    urls = [item["url"] for item in result.entry["layers_manifest"]]
    assert len(urls) == 2
    assert all(url.startswith(storage.public_base_url + "/canvas/c/") for url in urls)
    storage.mirror_from_url.assert_awaited_once()


@pytest.mark.parametrize("when", ["progress", "append"])
async def test_qwen_commit_does_not_follow_a_revoked_request(config, monkeypatch, when):
    import json

    from app.providers._async_utils import submission_guard
    from app.providers.dashscope import audio

    stopped = False
    sent = []

    async def progress(pct, _message):
        nonlocal stopped
        if pct == 50 and when == "progress":
            stopped = True

    async def send(message):
        nonlocal stopped
        kind = json.loads(message)["type"]
        sent.append(kind)
        if kind == "input_text_buffer.append" and when == "append":
            stopped = True

    async def guard():
        if stopped:
            raise ExecutionCancelledError("permission lost")

    socket = SimpleNamespace(
        recv=AsyncMock(side_effect=['{"type":"session.created"}', '{"type":"session.updated"}']), send=send
    )
    monkeypatch.setattr(audio.websockets, "connect", lambda *a, **kw: contextlib.nullcontext(socket))
    token = submission_guard.set(guard)
    try:
        with pytest.raises(ExecutionCancelledError):
            await audio.DashScopeAudioProvider(config).synthesize_qwen_tts_vc("hello", "voice", on_progress=progress)
    finally:
        submission_guard.reset(token)
    assert sent == (["session.update"] if when == "progress" else ["session.update", "input_text_buffer.append"])
