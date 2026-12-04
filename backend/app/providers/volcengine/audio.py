"""Volcengine Doubao Voice provider:
1. Audio Generation HTTP (`POST /api/v3/tts/create`, `seed-audio-1.0`)
2. Real-Time Streaming ASR WebSocket (`wss://.../api/v3/sauc/bigmodel_async`, SAUC 2.0)
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import struct
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import websockets

from app.core.config import Settings
from app.providers.base import (
    ASRTranscriptChunk,
    AudioGenerationRequest,
    AudioProvider,
    MediaGenerationResult,
    ProgressCallback,
)

AUDIO_CREATE_URL = "https://openspeech.bytedance.com/api/v3/tts/create"
ASR_STREAMING_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"

AUDIO_MIME_MAP = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "pcm": "audio/pcm",
    "ogg_opus": "audio/ogg",
}

# --- Official Volcengine SAUC v3 WebSocket Binary Protocol Constants ---
_PROTO_V1 = 0b0001
_MSG_CLIENT_FULL_REQUEST = 0b0001
_MSG_CLIENT_AUDIO_ONLY = 0b0010
_MSG_SERVER_FULL_RESPONSE = 0b1001
_MSG_SERVER_ERROR_RESPONSE = 0b1111

_FLAG_POS_SEQ = 0b0001
_FLAG_NEG_WITH_SEQ = 0b0011

_SER_JSON = 0b0001
_COMP_GZIP = 0b0001


def _build_sauc_header(msg_type: int, flags: int) -> bytes:
    return bytes(
        [
            (_PROTO_V1 << 4) | 1,
            (msg_type << 4) | flags,
            (_SER_JSON << 4) | _COMP_GZIP,
            0x00,
        ]
    )


def encode_sauc_full_request(seq: int, payload: dict[str, Any]) -> bytes:
    """Encode the initial SAUC v3 full-client JSON request frame."""
    compressed = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    header = _build_sauc_header(_MSG_CLIENT_FULL_REQUEST, _FLAG_POS_SEQ)
    return header + struct.pack(">i", seq) + struct.pack(">I", len(compressed)) + compressed


def encode_sauc_audio_frame(seq: int, chunk: bytes, *, is_last: bool = False) -> bytes:
    """Encode an audio-only binary frame for SAUC v3 bidirectional streaming."""
    flags = _FLAG_NEG_WITH_SEQ if is_last else _FLAG_POS_SEQ
    wire_seq = -seq if is_last else seq
    compressed = gzip.compress(chunk)
    header = _build_sauc_header(_MSG_CLIENT_AUDIO_ONLY, flags)
    return header + struct.pack(">i", wire_seq) + struct.pack(">I", len(compressed)) + compressed


def decode_sauc_response(raw: bytes) -> dict[str, Any]:
    """Decode a binary response frame returned by Volcengine SAUC v3 WebSocket."""
    if len(raw) < 4:
        raise ValueError(f"Invalid SAUC frame: expected at least 4 header bytes, got {len(raw)}")
    header_size = raw[0] & 0x0F
    msg_type = raw[1] >> 4
    flags = raw[1] & 0x0F
    serialization = raw[2] >> 4
    compression = raw[2] & 0x0F

    payload = raw[header_size * 4 :]
    result: dict[str, Any] = {
        "code": 0,
        "event": 0,
        "is_last_package": False,
        "payload_sequence": 0,
        "payload_msg": None,
    }

    if flags & 0x01:
        if len(payload) < 4:
            raise ValueError("Invalid SAUC frame: truncated payload_sequence")
        result["payload_sequence"] = struct.unpack(">i", payload[:4])[0]
        payload = payload[4:]
    if flags & 0x02:
        result["is_last_package"] = True
    if flags & 0x04:
        if len(payload) < 4:
            raise ValueError("Invalid SAUC frame: truncated event field")
        result["event"] = struct.unpack(">i", payload[:4])[0]
        payload = payload[4:]

    if msg_type == _MSG_SERVER_FULL_RESPONSE:
        payload = payload[4:]  # skip 4-byte payload_size
    elif msg_type == _MSG_SERVER_ERROR_RESPONSE:
        if len(payload) < 4:
            raise ValueError("Invalid SAUC error frame: truncated error code")
        result["code"] = struct.unpack(">i", payload[:4])[0]
        payload = payload[8:]  # skip 4-byte code + 4-byte payload_size

    if not payload:
        return result

    if compression == _COMP_GZIP:
        payload = gzip.decompress(payload)
    if serialization == _SER_JSON:
        result["payload_msg"] = json.loads(payload.decode("utf-8"))

    return result


class VolcengineAudioProvider(AudioProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _speech_auth_headers(self, *, is_asr: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {"X-Api-Request-Id": str(uuid.uuid4())}
        if is_asr:
            headers["X-Api-Resource-Id"] = self.settings.volcengine_asr_resource_id

        if self.settings.volcengine_speech_api_key:
            headers["X-Api-Key"] = self.settings.volcengine_speech_api_key
        elif self.settings.volcengine_speech_app_id and self.settings.volcengine_speech_access_token:
            # Legacy console dual-header auth
            id_header = "X-Api-App-Key" if is_asr else "X-Api-App-Id"
            headers[id_header] = self.settings.volcengine_speech_app_id
            headers["X-Api-Access-Key"] = self.settings.volcengine_speech_access_token
        else:
            raise RuntimeError(
                "Volcengine Speech auth not configured. Set VOLCENGINE_SPEECH_API_KEY "
                "(or legacy VOLCENGINE_SPEECH_APP_ID + VOLCENGINE_SPEECH_ACCESS_TOKEN)."
            )
        return headers

    def build_audio_create_payload(self, req: AudioGenerationRequest) -> dict[str, Any]:
        """Build validated JSON payload for `POST /api/v3/tts/create` (`seed-audio-1.0`)."""
        if req.reference_image_url and (req.voice_id or req.reference_audio_urls):
            raise ValueError(
                "Doubao seed-audio-1.0 does not allow mixing image reference with speaker/audio references."
            )

        references: list[dict[str, str]] = []
        if req.reference_image_url:
            references.append({"image_url": req.reference_image_url})
        else:
            if req.voice_id:
                references.append({"speaker": req.voice_id})
            for audio_url in req.reference_audio_urls[:3]:
                references.append({"audio_url": audio_url})

        sample_rate = 48000 if req.audio_format == "ogg_opus" else req.sample_rate
        payload: dict[str, Any] = {
            "model": req.model_id or "seed-audio-1.0",
            "text_prompt": req.text,
            "audio_config": {
                "format": req.audio_format,
                "sample_rate": sample_rate,
                "speech_rate": req.speech_rate,
                "loudness_rate": req.loudness_rate,
                "pitch_rate": req.pitch_rate,
                "enable_subtitle": req.enable_subtitle,
            },
            "watermark": req.params.get("watermark", {}),
        }
        if references:
            payload["references"] = references
        return payload

    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        headers = {
            "Content-Type": "application/json",
            **self._speech_auth_headers(is_asr=False),
        }
        payload = self.build_audio_create_payload(req)

        if on_progress:
            await on_progress(20, f"正在调用豆包音频生成 ({payload['model']})...")

        async with httpx.AsyncClient(timeout=300.0, trust_env=False) as client:
            resp = await client.post(AUDIO_CREATE_URL, headers=headers, json=payload)
            if resp.status_code >= 400:
                err_detail = ""
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict):
                        err_detail = str(
                            err_json.get("message")
                            or err_json.get("error")
                            or err_json.get("detail")
                            or ""
                        ).strip()
                except ValueError:
                    err_detail = resp.text[:300].strip()
                if err_detail:
                    raise RuntimeError(
                        f"Volcengine audio generation HTTP {resp.status_code}: {err_detail}"
                    )
                resp.raise_for_status()
            body = resp.json()

        code = body.get("code")
        if code not in (None, 0):
            raise RuntimeError(f"Volcengine audio generation failed (code={code}): {body.get('message')}")

        audio_b64 = body.get("audio") or body.get("data")
        audio_bytes = base64.b64decode(audio_b64) if audio_b64 else None
        audio_url = None if audio_bytes else body.get("url")
        if not audio_bytes and not audio_url:
            raise RuntimeError("Volcengine audio generation succeeded without audio bytes or URL.")

        if on_progress:
            await on_progress(85, "音频生成完成，正在转存至对象存储...")

        # Note: body['url'] expires in 2 hours — direct_runner persists media_bytes/url to StorageProvider
        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=payload["model"],
            media_url=audio_url,
            media_bytes=audio_bytes,
            mime_type=AUDIO_MIME_MAP.get(req.audio_format, "audio/mpeg"),
            metadata={
                "duration": body.get("duration"),
                "original_duration": body.get("original_duration"),
                "subtitle": body.get("subtitle"),
                "log_id": resp.headers.get("X-Tt-Logid"),
            },
        )

    async def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        """Bidirectional streaming ASR over Volcengine SAUC v3 WebSocket."""
        headers = self._speech_auth_headers(is_asr=True)
        init_payload = {
            "user": {"uid": "lumen_canvas_user"},
            "audio": {
                "format": audio_format,
                "codec": "raw",
                "rate": sample_rate,
                "bits": 16,
                "channel": 1,
            },
            "request": {
                "model_name": "bigmodel",
                "enable_itn": True,
                "enable_punc": True,
                "enable_ddc": True,
                "show_utterances": True,
                "enable_nonstream": True,
            },
        }

        async with websockets.connect(
            ASR_STREAMING_WS_URL,
            additional_headers=headers,
            open_timeout=10,
            close_timeout=5,
        ) as ws:
            seq = 1
            await ws.send(encode_sauc_full_request(seq, init_payload))
            seq += 1

            # Wait for initial handshake ack frame
            ack_raw = await ws.recv()
            if isinstance(ack_raw, bytes):
                ack = decode_sauc_response(ack_raw)
                if ack["code"] != 0:
                    raise RuntimeError(f"Volcengine ASR handshake failed: {ack}")

            async def _sender() -> None:
                nonlocal seq
                pending: bytes | None = None
                async for chunk in audio_chunks:
                    if not chunk:
                        continue
                    if pending is not None:
                        await ws.send(encode_sauc_audio_frame(seq, pending, is_last=False))
                        seq += 1
                    pending = chunk
                # Mark final audio packet with negative sequence flag
                await ws.send(encode_sauc_audio_frame(seq, pending or b"", is_last=True))

            sender_task = asyncio.create_task(_sender())
            try:
                async for raw_msg in ws:
                    if not isinstance(raw_msg, bytes):
                        continue
                    parsed = decode_sauc_response(raw_msg)
                    if parsed["code"] != 0:
                        raise RuntimeError(f"Volcengine ASR error: {parsed}")
                    msg_body = parsed.get("payload_msg") or {}
                    res = msg_body.get("result") or {}
                    text = res.get("text", "")
                    utterances = res.get("utterances") or []
                    log_id = (res.get("additions") or {}).get("log_id")
                    if text or parsed["is_last_package"]:
                        yield ASRTranscriptChunk(
                            text=text,
                            is_final=bool(parsed["is_last_package"]),
                            utterances=utterances,
                            log_id=log_id,
                        )
                    if parsed["is_last_package"]:
                        break
            finally:
                sender_task.cancel()
                try:
                    await sender_task
                except asyncio.CancelledError:
                    pass
