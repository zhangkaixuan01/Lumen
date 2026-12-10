"""Real-Time Streaming ASR WebSocket endpoint for canvas '按住 空格 说话' & Reception mic."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.database import get_session_factory
from app.core.security import decode_access_token
from app.core.user_credentials import MISSING_SPEECH_KEY_DETAIL, registry_for_user
from app.models.user import User

router = APIRouter(prefix="/asr", tags=["asr"])


@router.websocket("/stream")
async def stream_asr_websocket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
    provider_spec: str | None = Query(default=None),
    audio_format: str = Query(default="pcm"),
    sample_rate: int = Query(default=16000),
) -> None:
    """Bridge browser microphone binary chunks to the configured AudioProvider streaming ASR."""
    if not token:
        await websocket.close(code=4401)
        return
    try:
        user_id = decode_access_token(token)
    except Exception:
        await websocket.close(code=4401)
        return

    factory = get_session_factory()
    async with factory() as db:
        user = await db.get(User, user_id) if isinstance(user_id, str) else None
        if user is None or not user.is_active:
            await websocket.close(code=4401)
            return
        registry = registry_for_user(user)

    await websocket.accept()
    has_speech_auth = bool(
        registry.settings.volcengine_speech_api_key
        or (
            registry.settings.volcengine_speech_app_id
            and registry.settings.volcengine_speech_access_token
        )
        or registry.settings.deepseek_api_key
    )
    if not has_speech_auth:
        await websocket.send_json({"error": MISSING_SPEECH_KEY_DETAIL, "is_final": True})
        with contextlib.suppress(Exception):
            await websocket.close()
        return
    try:
        audio_provider, _ = registry.resolve_audio(provider_spec)
        safe_sample_rate = min(48000, max(8000, int(sample_rate or 16000)))
    except Exception as exc:
        with contextlib.suppress(Exception):
            await websocket.send_json({"error": f"语音识别服务初始化失败：{exc}", "is_final": True})
        with contextlib.suppress(Exception):
            await websocket.close()
        return

    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)

    async def _receive_from_browser() -> None:
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    await queue.put(msg["bytes"])
                elif msg.get("text") == "END":
                    break
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            while queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    async def _chunk_iter() -> AsyncIterator[bytes]:
        while True:
            item = await queue.get()
            if item is None:
                break
            yield item

    receiver_task = asyncio.create_task(_receive_from_browser())
    try:
        async for chunk in audio_provider.stream_transcribe(
            _chunk_iter(),
            audio_format=audio_format,
            sample_rate=safe_sample_rate,
        ):
            await websocket.send_json(
                {
                    "text": chunk.text,
                    "is_final": chunk.is_final,
                    "utterances": chunk.utterances,
                    "log_id": chunk.log_id,
                }
            )
    except Exception as exc:
        with contextlib.suppress(Exception):
            await websocket.send_json({"error": str(exc), "is_final": True})
    finally:
        receiver_task.cancel()
        try:
            await receiver_task
        except asyncio.CancelledError:
            pass
        with contextlib.suppress(Exception):
            await websocket.close()
