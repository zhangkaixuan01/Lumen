"""Real-Time Streaming ASR WebSocket endpoint for canvas '按住 空格 说话' & Reception mic."""

from __future__ import annotations

import asyncio
import contextlib
import inspect as py_inspect
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.agents.character_cards import merge_character_cards
from app.api.deps import has_canvas_access
from app.core.client_ip import extract_client_ip
from app.core.database import get_session_factory
from app.core.security import decode_access_token_payload, verify_token_password_fingerprint
from app.core.user_credentials import MISSING_SPEECH_KEY_DETAIL, registry_for_user
from app.models.canvas import Canvas
from app.models.folder import CanvasFolder
from app.models.user import User
from app.services.usage_audit import audit_scope, record_completed_audit

router = APIRouter(prefix="/asr", tags=["asr"])
logger = logging.getLogger(__name__)

ALLOWED_ASR_AUDIO_FORMATS = frozenset({"pcm", "wav", "mp3", "ogg"})
MAX_ASR_FRAME_BYTES = 256 * 1024  # 256 KB per binary WebSocket frame
MAX_ASR_SESSION_BYTES = 50 * 1024 * 1024  # 50 MB total audio per session
ASR_IDLE_RECEIVE_TIMEOUT_SEC = 60.0
MAX_ASR_SESSION_DURATION_SEC = 900.0
MAX_CONCURRENT_ASR_PER_USER = 3
_ACTIVE_ASR_SESSIONS_BY_USER: dict[str, int] = {}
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
    client_ip = extract_client_ip(websocket)
    if not token:
        await websocket.close(code=4401)
        return
    try:
        token_payload = decode_access_token_payload(token)
        user_id = str(token_payload["sub"])
    except Exception:
        await websocket.close(code=4401)
        return

    hotwords: list[str] = list(_CORE_ASR_HOTWORDS)
    auth_user_id: str | None = None
    user_creds: dict[str, object] | None = None
    valid_canvas_id: str | None = None
    factory = get_session_factory()
    async with factory() as db:
        user = await db.get(User, user_id) if isinstance(user_id, str) else None
        if (
            user is None
            or not user.is_active
            or not verify_token_password_fingerprint(token_payload, user)
        ):
            await websocket.close(code=4401)
            return
        if bool(getattr(user, "must_change_password", False)):
            await websocket.close(code=4403)
            return
        auth_user_id = user.id
        user_creds = (
            dict(user.provider_credentials)
            if isinstance(user.provider_credentials, dict)
            else None
        )
        registry = registry_for_user(user)
        clean_cid = str(canvas_id or "").strip()
        if clean_cid:
            cvs = await db.get(Canvas, clean_cid)
            if cvs is not None and await has_canvas_access(db, cvs, user.id):
                valid_canvas_id = cvs.id
                folder_cards: list[dict[str, object]] = []
                if cvs.folder_id:
                    fld = await db.get(CanvasFolder, cvs.folder_id)
                    if fld is not None:
                        folder_cards = list((fld.settings or {}).get("character_cards") or [])
                canvas_cards = list((cvs.settings or {}).get("character_cards") or [])
                merged_cards = merge_character_cards(folder_cards, canvas_cards)
                hotwords = _build_asr_hotwords(merged_cards)

    assert auth_user_id is not None
    cur_active = _ACTIVE_ASR_SESSIONS_BY_USER.get(auth_user_id, 0)
    if cur_active >= MAX_CONCURRENT_ASR_PER_USER:
        await websocket.close(code=4429, reason="Too many concurrent ASR sessions")
        return
    _ACTIVE_ASR_SESSIONS_BY_USER[auth_user_id] = cur_active + 1
    try:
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
            logger.warning("ASR provider initialization failed for user=%s: %s", auth_user_id, exc)
            with contextlib.suppress(Exception):
                await websocket.send_json(
                    {"error": "语音识别服务初始化失败，请检查语音服务配置后重试", "is_final": True}
                )
            with contextlib.suppress(Exception):
                await websocket.close()
            return

        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
        started_at = datetime.now(UTC)
        started_mono = time.monotonic()
        audio_bytes_received = 0
        audio_chunks_received = 0
        last_log_id: str | None = None
        final_transcript = ""
        max_utterance_end_sec = 0.0
        asr_status = "success"
        asr_error: BaseException | None = None
        limit_error: str | None = None
        asr_provider_name = str(getattr(audio_provider, "provider_name", "") or "unknown")
        eff_asr_model_id = (
            "deepseek-asr"
            if asr_provider_name == "deepseek"
            else (registry.settings.volcengine_asr_resource_id or "volcengine-asr")
        )

        async def _receive_from_browser() -> None:
            nonlocal audio_bytes_received, audio_chunks_received, limit_error
            try:
                while True:
                    remaining = MAX_ASR_SESSION_DURATION_SEC - (time.monotonic() - started_mono)
                    if remaining <= 0.0:
                        limit_error = "语音识别会话已达到最长时长限制"
                        break
                    wait_sec = min(ASR_IDLE_RECEIVE_TIMEOUT_SEC, remaining)
                    try:
                        msg = await asyncio.wait_for(websocket.receive(), timeout=wait_sec)
                    except TimeoutError:
                        if (time.monotonic() - started_mono) >= MAX_ASR_SESSION_DURATION_SEC:
                            limit_error = "语音识别会话已达到最长时长限制"
                        else:
                            limit_error = "语音输入超时，连接已自动关闭"
                        break
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if msg.get("bytes"):
                        raw_b = msg["bytes"]
                        if len(raw_b) > MAX_ASR_FRAME_BYTES:
                            limit_error = "单帧音频数据超出上限（256KB）"
                            break
                        if audio_bytes_received + len(raw_b) > MAX_ASR_SESSION_BYTES:
                            limit_error = "单次语音识别音频总大小超出上限（50MB）"
                            break
                        audio_bytes_received += len(raw_b)
                        audio_chunks_received += 1
                        await queue.put(raw_b)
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
                if (time.monotonic() - started_mono) > MAX_ASR_SESSION_DURATION_SEC:
                    limit_error = limit_error or "语音识别会话已达到最长时长限制"
                    break
                if chunk.log_id:
                    last_log_id = str(chunk.log_id)
                if chunk.text:
                    final_transcript = str(chunk.text)
                if isinstance(chunk.utterances, list):
                    for utt in chunk.utterances:
                        if isinstance(utt, dict):
                            raw_et = utt.get("end_time")
                            if raw_et is not None and not isinstance(raw_et, bool):
                                try:
                                    et_f = float(raw_et)
                                    if et_f > 0:
                                        # Volcengine SAUC utterance timestamps are always in milliseconds
                                        cand_s = et_f / 1000.0
                                        if cand_s > max_utterance_end_sec:
                                            max_utterance_end_sec = cand_s
                                except (TypeError, ValueError):
                                    pass
                await websocket.send_json(
                    {
                        "text": chunk.text,
                        "is_final": chunk.is_final,
                        "utterances": chunk.utterances,
                        "log_id": chunk.log_id,
                    }
                )
            if limit_error:
                with contextlib.suppress(Exception):
                    await websocket.send_json({"error": limit_error, "is_final": True})
        except asyncio.CancelledError as c_exc:
            asr_status = "cancelled"
            asr_error = c_exc
            raise
        except Exception as exc:
            asr_status = "failed"
            asr_error = exc
            logger.warning(
                "ASR streaming failed for user=%s provider=%s: %s",
                auth_user_id,
                asr_provider_name,
                exc,
            )
            with contextlib.suppress(Exception):
                await websocket.send_json(
                    {"error": "语音识别服务暂时不可用，请稍后重试", "is_final": True}
                )
        finally:
            receiver_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await receiver_task
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await websocket.close()

            elapsed_sec = max(0.0, time.monotonic() - started_mono)
            latency_ms = int(elapsed_sec * 1000)
            if clean_fmt == "pcm" and audio_bytes_received > 0:
                duration_sec = round(audio_bytes_received / float(safe_sample_rate * 2), 2)
            elif clean_fmt == "wav" and audio_bytes_received > 44:
                duration_sec = round((audio_bytes_received - 44) / float(safe_sample_rate * 2), 2)
            elif max_utterance_end_sec > 0.0:
                duration_sec = round(max_utterance_end_sec, 2)
            elif audio_bytes_received > 0:
                duration_sec = round(elapsed_sec, 2)
            else:
                duration_sec = 0.0

            vendor_processed = (
                asr_status == "success"
                or last_log_id is not None
                or max_utterance_end_sec > 0.0
            )
            eff_usage = (
                {
                    "duration_sec": duration_sec,
                    "audio_bytes": audio_bytes_received,
                }
                if vendor_processed
                else None
            )

            with contextlib.suppress(Exception, asyncio.CancelledError):
                with audit_scope(
                    user_id=auth_user_id,
                    canvas_id=valid_canvas_id,
                    client_ip=client_ip,
                    user_provider_credentials=user_creds,
                ):
                    await record_completed_audit(
                        category="asr",
                        provider=asr_provider_name,
                        model_id=eff_asr_model_id,
                        action="asr_stream",
                        status=asr_status,
                        input_summary=f"实时语音识别 ({clean_fmt}, {safe_sample_rate}Hz, {audio_bytes_received}B)",
                        input_payload={
                            "audio_format": clean_fmt,
                            "sample_rate": safe_sample_rate,
                            "audio_bytes": audio_bytes_received,
                            "chunk_count": audio_chunks_received,
                            "hotwords_count": len(hotwords),
                        },
                        params={
                            "audio_format": clean_fmt,
                            "sample_rate": safe_sample_rate,
                        },
                        output_summary=final_transcript or None,
                        output_payload={
                            "transcript": final_transcript,
                            "log_id": last_log_id,
                        },
                        usage=eff_usage,
                        vendor_request_id=last_log_id,
                        duration_sec=duration_sec if vendor_processed else None,
                        latency_ms=latency_ms,
                        started_at=started_at,
                        error=asr_error,
                        user_id=auth_user_id,
                        canvas_id=valid_canvas_id,
                        client_ip=client_ip,
                    )
    finally:
        rem = _ACTIVE_ASR_SESSIONS_BY_USER.get(auth_user_id, 1) - 1
        if rem <= 0:
            _ACTIVE_ASR_SESSIONS_BY_USER.pop(auth_user_id, None)
        else:
            _ACTIVE_ASR_SESSIONS_BY_USER[auth_user_id] = rem
