"""Real-Time Streaming ASR WebSocket endpoint for canvas '按住 空格 说话' & Reception mic."""

from __future__ import annotations

import asyncio
import contextlib
import inspect as py_inspect
from collections.abc import AsyncIterator

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.agents.character_cards import merge_character_cards
from app.api.deps import has_canvas_access
from app.core.database import get_session_factory
from app.core.security import decode_access_token
from app.core.user_credentials import MISSING_SPEECH_KEY_DETAIL, registry_for_user
from app.models.canvas import Canvas
from app.models.folder import CanvasFolder
from app.models.user import User

router = APIRouter(prefix="/asr", tags=["asr"])

ALLOWED_ASR_AUDIO_FORMATS = frozenset({"pcm", "wav", "mp3", "ogg"})
_CORE_ASR_HOTWORDS: tuple[str, ...] = (
    "Seedance",
    "Seedream",
    "Seed Audio",
    "Lumen",
    "HappyWan",
    "DeepSeek",
)


def _build_asr_hotwords(character_cards: list[dict[str, object]]) -> list[str]:
    """Assemble deduplicated domain + character hotwords within SAUC 2.0 ~100-token budget."""
    words: list[str] = []
    seen: set[str] = set()

    def _add(term: object) -> None:
        s = str(term or "").strip().lstrip("@").strip()
        if not s or len(s) > 24:
            return
        low = s.lower()
        if low not in seen:
            seen.add(low)
            words.append(s)

    for core_w in _CORE_ASR_HOTWORDS:
        _add(core_w)

    for card in character_cards:
        if not isinstance(card, dict):
            continue
        _add(card.get("name"))
        raw_aliases = card.get("aliases")
        if isinstance(raw_aliases, (list, tuple)):
            for al in raw_aliases[:3]:
                _add(al)
        if len(words) >= 32:
            break

    return words[:32]


@router.websocket("/stream")
async def stream_asr_websocket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
    provider_spec: str | None = Query(default=None),
    audio_format: str = Query(default="pcm"),
    sample_rate: int = Query(default=16000),
    canvas_id: str | None = Query(default=None),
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

    hotwords: list[str] = list(_CORE_ASR_HOTWORDS)
    factory = get_session_factory()
    async with factory() as db:
        user = await db.get(User, user_id) if isinstance(user_id, str) else None
        if user is None or not user.is_active:
            await websocket.close(code=4401)
            return
        registry = registry_for_user(user)
        clean_cid = str(canvas_id or "").strip()
        if clean_cid:
            cvs = await db.get(Canvas, clean_cid)
            if cvs is not None and await has_canvas_access(db, cvs, user.id):
                folder_cards: list[dict[str, object]] = []
                if cvs.folder_id:
                    fld = await db.get(CanvasFolder, cvs.folder_id)
                    if fld is not None:
                        folder_cards = list((fld.settings or {}).get("character_cards") or [])
                canvas_cards = list((cvs.settings or {}).get("character_cards") or [])
                merged_cards = merge_character_cards(folder_cards, canvas_cards)
                hotwords = _build_asr_hotwords(merged_cards)

    await websocket.accept()
    clean_fmt = (audio_format or "pcm").strip().lower()
    if clean_fmt not in ALLOWED_ASR_AUDIO_FORMATS:
        with contextlib.suppress(Exception):
            await websocket.send_json(
                {
                    "error": f"不支持的音频格式 '{audio_format}'，仅支持 pcm / wav / mp3 / ogg",
                    "is_final": True,
                }
            )
        with contextlib.suppress(Exception):
            await websocket.close()
        return

    has_volc_speech = bool(
        registry.settings.volcengine_speech_api_key
        or (
            registry.settings.volcengine_speech_app_id
            and registry.settings.volcengine_speech_access_token
        )
    )
    has_deepseek = bool(registry.settings.deepseek_api_key)
    if not (has_volc_speech or has_deepseek):
        with contextlib.suppress(Exception):
            await websocket.send_json({"error": MISSING_SPEECH_KEY_DETAIL, "is_final": True})
        with contextlib.suppress(Exception):
            await websocket.close()
        return
    try:
        eff_provider_spec = provider_spec
        spec_low = (provider_spec or "").strip().lower()
        if (
            not has_volc_speech
            and has_deepseek
            and (
                not spec_low
                or spec_low.startswith("volcengine")
                or "seed-audio" in spec_low
                or "seed_audio" in spec_low
            )
        ):
            eff_provider_spec = "deepseek:deepseek-tts"
        audio_provider, _ = registry.resolve_audio(eff_provider_spec)
        if getattr(audio_provider, "provider_name", "") == "deepseek" and clean_fmt not in (
            "pcm",
            "wav",
        ):
            with contextlib.suppress(Exception):
                await websocket.send_json(
                    {
                        "error": f"当前语音识别服务（DeepSeek ASR）仅支持 pcm / wav 音频格式，不支持 '{clean_fmt}'",
                        "is_final": True,
                    }
                )
            with contextlib.suppress(Exception):
                await websocket.close()
            return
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
        transcribe_kwargs: dict[str, object] = {
            "audio_format": clean_fmt,
            "sample_rate": safe_sample_rate,
        }
        try:
            sig = py_inspect.signature(audio_provider.stream_transcribe)
            if "hotwords" in sig.parameters:
                transcribe_kwargs["hotwords"] = hotwords
        except (TypeError, ValueError):
            pass
        async for chunk in audio_provider.stream_transcribe(
            _chunk_iter(),
            **transcribe_kwargs,  # type: ignore[arg-type]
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
