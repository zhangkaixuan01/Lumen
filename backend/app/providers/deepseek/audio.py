"""Official DeepSeek Cloud TTS (`/v1/tools/tts`) & ASR (`/v1/tools/asr`) AudioProvider."""

from __future__ import annotations

import io
import json
import struct
import uuid
import wave
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.core.audio_limits import DEEPSEEK_TTS
from app.core.config import Settings
from app.providers._async_utils import before_submission
from app.providers.base import (
    ASRTranscriptChunk,
    AudioGenerationRequest,
    AudioProvider,
    MediaGenerationResult,
    ProgressCallback,
)

DEEPSEEK_TTS_SAMPLE_RATE = 24000
DEEPSEEK_TTS_MAX_CHARS = DEEPSEEK_TTS.maximum
DEEPSEEK_ASR_MAX_BYTES = 8 * 1024 * 1024
DEEPSEEK_ASR_MAX_DURATION_SEC = 120.0
_ERROR_BODY_LIMIT = 16 * 1024


def _deepseek_api_root(base_url: str) -> str:
    clean = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return clean


def resolve_deepseek_voice_id(voice_id: str | None) -> str:
    """Map `'tide'` or male speaker identifiers to `'tide'`, defaulting to `'stella'`."""
    raw = (voice_id or "").strip().lower()
    if not raw:
        return "stella"
    if raw == "tide":
        return "tide"
    if "female" in raw or "女" in raw or raw == "stella":
        return "stella"
    if "male" in raw or "男" in raw:
        return "tide"
    return "stella"


def build_pcm16_wav_header(
    pcm_byte_len: int,
    *,
    sample_rate: int = DEEPSEEK_TTS_SAMPLE_RATE,
    channels: int = 1,
    bits_per_sample: int = 16,
) -> bytes:
    """Construct canonical 44-byte RIFF `WAVE` PCM header."""
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + pcm_byte_len,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        pcm_byte_len,
    )


def wrap_pcm16_as_wav(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEEPSEEK_TTS_SAMPLE_RATE,
    channels: int = 1,
    bits_per_sample: int = 16,
) -> bytes:
    """Prepend canonical 44-byte RIFF `WAVE` header onto raw 16-bit PCM bytes."""
    aligned_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    clean_pcm = pcm_bytes[:aligned_len]
    return (
        build_pcm16_wav_header(
            len(clean_pcm),
            sample_rate=sample_rate,
            channels=channels,
            bits_per_sample=bits_per_sample,
        )
        + clean_pcm
    )


def _extract_wave_duration_sec(wav_bytes: bytes) -> float:
    """Inspect a canonical RIFF WAVE header to verify recording duration."""
    if len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        raise ValueError("Invalid WAV container header.")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            fr = wf.getframerate()
            nf = wf.getnframes()
            if fr > 0 and nf >= 0:
                return nf / float(fr)
    except Exception:
        pass
    byte_rate = struct.unpack_from("<I", wav_bytes, 28)[0]
    if byte_rate <= 0:
        raise ValueError("Invalid WAV byte_rate.")
    payload_bytes = max(0, len(wav_bytes) - 44)
    return payload_bytes / float(byte_rate)


def build_asr_multipart_body(wav_bytes: bytes) -> tuple[bytes, str]:
    """Build raw `multipart/form-data` payload for `/v1/tools/asr`."""
    boundary = f"dsh-speech-{uuid.uuid4()}"
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="recording.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + wav_bytes + tail, f"multipart/form-data; boundary={boundary}"


def _parse_error_detail(raw_bytes: bytes) -> str:
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return ""
    if isinstance(parsed, dict):
        err_obj = parsed.get("error")
        if isinstance(err_obj, dict) and err_obj.get("message"):
            return str(err_obj["message"]).strip()[:200]
        if parsed.get("message"):
            return str(parsed["message"]).strip()[:200]
    return ""


def _extract_request_id(resp: Any) -> str | None:
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        rid = headers.get("x-request-id") or headers.get("X-Request-Id")
        if isinstance(rid, str) and rid.strip():
            return rid.strip()
    return None


def _attach_request_id(
    exc: Exception,
    req_id: str | None,
    *,
    status_code: int | None = None,
) -> Exception:
    if req_id:
        try:
            exc.vendor_request_id = req_id  # type: ignore[attr-defined]
        except Exception:
            pass
    if status_code is not None:
        try:
            exc.status_code = status_code  # type: ignore[attr-defined]
        except Exception:
            pass
    return exc


class DeepSeekAudioProvider(AudioProvider):
    """DeepSeek `/v1/tools/tts` & `/v1/tools/asr` audio synthesis and transcription provider."""

    provider_name = "deepseek"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        api_key = (self.settings.deepseek_api_key or "").strip()
        if not api_key:
            raise RuntimeError("未配置 DeepSeek API Key，无法使用 DeepSeek 语音合成")

        clean_text = DEEPSEEK_TTS.check((req.text or "").strip())
        if not clean_text:
            raise ValueError("语音合成文本不能为空")

        voice = resolve_deepseek_voice_id(req.voice_id)
        endpoint = f"{_deepseek_api_root(self.settings.deepseek_base_url)}/v1/tools/tts"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "text": clean_text,
            "voice_id": voice,
            "format": "pcm",
            "filter_markdown": True,
        }

        if on_progress:
            await on_progress(20, f"正在调用 DeepSeek 语音合成 ({voice})...")

        timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)
        pcm_chunks: list[bytes] = []
        req_id: str | None = None
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            await before_submission()
            async with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                req_id = _extract_request_id(resp)
                if resp.status_code == 401:
                    raise _attach_request_id(
                        RuntimeError("DeepSeek API Key 无效或已失效"),
                        req_id,
                        status_code=401,
                    )

                ctype = (resp.headers.get("content-type") or "").strip().lower()
                # Note: DeepSeek TTS returns `application/json` error bodies even under HTTP 200!
                if resp.status_code != 200 or ctype.startswith("application/json"):
                    err_chunks: list[bytes] = []
                    err_total = 0
                    async for ch in resp.aiter_bytes():
                        err_total += len(ch)
                        if err_total <= _ERROR_BODY_LIMIT:
                            err_chunks.append(ch)
                        else:
                            break
                    detail = _parse_error_detail(b"".join(err_chunks))
                    suffix = f": {detail}" if detail else ""
                    raise _attach_request_id(
                        RuntimeError(f"DeepSeek TTS failed (HTTP {resp.status_code}{suffix})"),
                        req_id,
                        status_code=resp.status_code,
                    )

                async for ch in resp.aiter_bytes():
                    if ch:
                        pcm_chunks.append(ch)

        pcm_bytes = b"".join(pcm_chunks)
        if len(pcm_bytes) < 2:
            raise _attach_request_id(
                RuntimeError("DeepSeek TTS returned empty audio stream"),
                req_id,
            )

        wav_bytes = wrap_pcm16_as_wav(pcm_bytes, sample_rate=DEEPSEEK_TTS_SAMPLE_RATE, channels=1, bits_per_sample=16)
        duration_sec = round((len(wav_bytes) - 44) / float(DEEPSEEK_TTS_SAMPLE_RATE * 2), 2)

        if on_progress:
            await on_progress(85, "语音合成完成，正在转存至对象存储...")

        tts_meta: dict[str, Any] = {
            "voice_id": voice,
            "sample_rate": DEEPSEEK_TTS_SAMPLE_RATE,
            "duration": duration_sec,
        }
        if req_id:
            tts_meta["request_id"] = req_id

        return MediaGenerationResult(
            provider="deepseek",
            model_id="deepseek-tts",
            media_bytes=wav_bytes,
            mime_type="audio/wav",
            metadata=tts_meta,
            vendor_request_id=req_id,
        )

    async def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        api_key = (self.settings.deepseek_api_key or "").strip()
        if not api_key:
            raise RuntimeError("未配置 DeepSeek API Key，无法使用 DeepSeek 语音识别")

        buf: list[bytes] = []
        total_bytes = 0
        safe_sr = min(48000, max(8000, int(sample_rate or 16000)))
        bytes_per_sec = float(safe_sr * 2)

        async for chunk in audio_chunks:
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > DEEPSEEK_ASR_MAX_BYTES:
                raise ValueError("录音体积超出上限（最大支持 8MB）")
            if audio_format == "pcm" and (total_bytes / bytes_per_sec) > DEEPSEEK_ASR_MAX_DURATION_SEC:
                raise ValueError("录音时长超出上限（最大支持 120 秒）")
            buf.append(chunk)

        raw_audio = b"".join(buf)
        if not raw_audio:
            yield ASRTranscriptChunk(text="", is_final=True)
            return

        if len(raw_audio) >= 12 and raw_audio[:4] == b"RIFF" and raw_audio[8:12] == b"WAVE":
            dur_s = _extract_wave_duration_sec(raw_audio)
            if dur_s > DEEPSEEK_ASR_MAX_DURATION_SEC:
                raise ValueError("录音时长超出上限（最大支持 120 秒）")
            wav_bytes = raw_audio
        else:
            if (len(raw_audio) / bytes_per_sec) > DEEPSEEK_ASR_MAX_DURATION_SEC:
                raise ValueError("录音时长超出上限（最大支持 120 秒）")
            wav_bytes = wrap_pcm16_as_wav(raw_audio, sample_rate=safe_sr, channels=1, bits_per_sample=16)

        if len(wav_bytes) > DEEPSEEK_ASR_MAX_BYTES:
            raise ValueError("录音文件超出上限（最大支持 8MB）")

        body_bytes, content_type = build_asr_multipart_body(wav_bytes)
        endpoint = f"{_deepseek_api_root(self.settings.deepseek_base_url)}/v1/tools/asr"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": content_type,
        }

        req_id: str | None = None
        resp_status: int | None = None
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False) as client:
            resp = await client.post(endpoint, headers=headers, content=body_bytes)
            req_id = _extract_request_id(resp)
            resp_status = resp.status_code
            if resp.status_code == 401:
                raise _attach_request_id(
                    RuntimeError("DeepSeek API Key 无效或已失效"),
                    req_id,
                    status_code=401,
                )
            if resp.status_code == 402:
                raise _attach_request_id(
                    RuntimeError("DeepSeek 账号余额不足，无法执行语音识别"),
                    req_id,
                    status_code=402,
                )
            if resp.status_code != 200:
                detail = _parse_error_detail(resp.content[:_ERROR_BODY_LIMIT])
                suffix = f": {detail}" if detail else ""
                raise _attach_request_id(
                    RuntimeError(f"DeepSeek ASR failed (HTTP {resp.status_code}{suffix})"),
                    req_id,
                    status_code=resp.status_code,
                )
            payload = resp.json()

        if isinstance(payload, dict) and payload.get("error"):
            err_val = payload["error"]
            err_msg = (str(err_val.get("message") or err_val) if isinstance(err_val, dict) else str(err_val)).strip()[
                :200
            ]
            raise _attach_request_id(
                RuntimeError(f"DeepSeek ASR failed: {err_msg}"),
                req_id,
                status_code=resp_status,
            )

        recognized_text = str(payload.get("text") or "") if isinstance(payload, dict) else ""
        yield ASRTranscriptChunk(text=recognized_text, is_final=True, log_id=req_id)
