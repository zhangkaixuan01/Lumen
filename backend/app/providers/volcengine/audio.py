"""Volcengine Doubao Voice & Ark Seed-Audio provider:
1. Seed-Audio-1.5 (`POST {ark_base_url}/contents/generations`, `doubao-seed-audio-1-5-261128`, Ark API Key):
   - Text-to-Audio (up to 6 min, 21 languages, timeline control)
   - Omni-Modal Reference-to-Audio (TA2A <=6 audios, TI2A 1 image, TV2A 1 video, TAV2A 1 video + <=6 audios)
   - Audio Stem Separation (`separate_audio`, up to 6 stems: speaker/sfx/bgm/composite)
   - Video Dubbing (`dubbing_video`, 30 target languages, dialogue enhancement,
     glossaries/custom_subtitle, SRT + dubbed MP4)
2. Seed-Audio-1.0 (`POST https://openspeech.bytedance.com/api/v3/tts/create`, OpenSpeech API Key)
3. Real-Time Streaming ASR WebSocket (`wss://.../api/v3/sauc/bigmodel_async`, SAUC 2.0)
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import gzip
import json
import logging
import re
import struct
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urljoin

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
from app.providers.volcengine.client import translate_volcengine_error
from app.storage.base import (
    _is_public_http_url,
    create_ssrf_safe_async_client,
    is_safe_remote_http_url,
)

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_MAX_SRT_BYTES = 5 * 1024 * 1024

AUDIO_CREATE_URL = "https://openspeech.bytedance.com/api/v3/tts/create"
TTS_UNIDIRECTIONAL_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
MEGA_TTS_UPLOAD_URL = "https://openspeech.bytedance.com/api/v1/mega_tts/audio/upload"
MEGA_TTS_STATUS_URL = "https://openspeech.bytedance.com/api/v1/mega_tts/status"
ASR_STREAMING_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
SEED_AUDIO_1_5_MODEL_ID = "doubao-seed-audio-1-5-261128"
SEED_ICL_2_0_MODEL_ID = "seed-icl-2.0"
ICL_2_0_RESOURCE_ID = "seed-icl-2.0"
_ICL_2_0_SAMPLE_RATES = frozenset({8000, 16000, 22050, 24000, 32000, 44100, 48000})
_MAX_ICL_AUDIO_BYTES = 50 * 1024 * 1024

SEED_AUDIO_1_5_SAMPLE_RATES = frozenset({8000, 16000, 24000, 32000, 44100, 48000})
SEED_AUDIO_1_0_MP3_SAMPLE_RATES = frozenset({8000, 16000, 24000, 32000, 44100, 48000})
SEED_AUDIO_1_0_PCM_SAMPLE_RATES = frozenset({8000, 16000, 24000, 32000, 40000, 44100, 48000})
SEED_AUDIO_1_5_DIALOGUE_ENHANCEMENTS = frozenset({"off", "low", "medium", "high"})
SEED_AUDIO_1_5_DUBBING_LANGUAGES = frozenset(
    {
        "zh",
        "en",
        "ja",
        "ko",
        "de",
        "fr",
        "pt-BR",
        "th",
        "id",
        "vi",
        "ms",
        "fil",
        "it",
        "ru",
        "nl",
        "pl",
        "tr",
        "sv",
        "es-ES",
        "es-MX",
        "ar",
        "pt-PT",
        "fi",
        "da",
        "no",
        "cs",
        "hu",
        "el",
        "ro",
        "hi",
    }
)


_SEED_AUDIO_1_5_DUBBING_LANG_MAP: dict[str, str] = {
    lang.lower(): lang for lang in SEED_AUDIO_1_5_DUBBING_LANGUAGES
}
_SEED_AUDIO_1_5_EXACT_ALIASES = frozenset(
    {
        "1.5",
        "1-5",
        "audio-1.5",
        "audio-1-5",
        "audio1.5",
        "audio1-5",
        "seed-audio-1.5",
        "seed-audio-1-5",
        "seedaudio1.5",
        "seedaudio1-5",
        "seedaudio-1.5",
        "seedaudio-1-5",
        "doubao-seed-audio-1.5",
        "doubao-seed-audio-1-5",
    }
)


def is_seed_audio_1_5_model(model_spec: str | None) -> bool:
    """Single source of truth identifying Seed Audio 1.5 models, shorthands, and Ark audio Endpoint IDs (`ep-...`)."""
    raw = (model_spec or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if ":" in low:
        prov, bare = low.split(":", 1)
        if prov.strip() != "volcengine":
            return False
        bare = bare.strip()
    else:
        bare = low
    if not bare:
        return False
    if bare.startswith("ep-") and len(bare) > 3:
        return True
    norm_dash = re.sub(r"[\s_]+", "-", bare)
    compact = re.sub(r"[\s_-]+", "", bare)
    if norm_dash in _SEED_AUDIO_1_5_EXACT_ALIASES or compact in (
        "1.5",
        "audio1.5",
        "seedaudio1.5",
        "seedaudio15",
        "doubaoseedaudio1.5",
        "doubaoseedaudio15",
    ):
        return True
    return (
        "seed-audio-1-5" in norm_dash
        or "seed-audio-1.5" in norm_dash
        or "seedaudio-1-5" in norm_dash
        or "seedaudio-1.5" in norm_dash
        or "seedaudio1.5" in compact
        or "seedaudio15" in compact
    )


def normalize_seed_audio_1_5_model_id(model_spec: str | None) -> str:
    """Normalize Seed Audio 1.5 aliases/shorthands to `SEED_AUDIO_1_5_MODEL_ID`, preserving `ep-...` IDs verbatim."""
    raw = (model_spec or "").strip()
    if not raw:
        return SEED_AUDIO_1_5_MODEL_ID
    bare = raw.split(":", 1)[1].strip() if ":" in raw else raw
    if not bare:
        return SEED_AUDIO_1_5_MODEL_ID
    if bare.lower().startswith("ep-") and len(bare) > 3:
        return bare
    if re.fullmatch(r"doubao-seed-audio-1-5-\d{6}", bare.lower()):
        return bare.lower()
    if is_seed_audio_1_5_model(raw):
        return SEED_AUDIO_1_5_MODEL_ID
    return bare


_SEED_ICL_2_0_EXACT_ALIASES = frozenset(
    {
        "seed-icl-2.0",
        "seed-icl-2-0",
        "seed-icl",
        "seedicl2.0",
        "seedicl20",
        "icl-2.0",
        "icl-2-0",
        "icl2.0",
        "icl2",
        "megatts-2.0",
        "mega-tts-2.0",
    }
)


def is_seed_icl_2_0_model(model_spec: str | None) -> bool:
    """Single source of truth identifying Volcengine Voice Cloning ICL 2.0 (`seed-icl-2.0`)."""
    raw = (model_spec or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if ":" in low:
        prov, bare = low.split(":", 1)
        if prov.strip() not in ("volcengine", "doubao"):
            return False
        bare = bare.strip()
    else:
        bare = low
    if not bare:
        return False
    norm_dash = re.sub(r"[\s_]+", "-", bare)
    compact = re.sub(r"[\s_-]+", "", bare)
    if norm_dash in _SEED_ICL_2_0_EXACT_ALIASES or compact in ("seedicl2.0", "seedicl20", "icl2.0", "icl20"):
        return True
    return norm_dash.startswith("seed-icl-")


def normalize_seed_icl_2_0_model_id(model_spec: str | None) -> str:
    """Normalize Volcengine ICL 2.0 aliases to `SEED_ICL_2_0_MODEL_ID`."""
    if is_seed_icl_2_0_model(model_spec):
        return SEED_ICL_2_0_MODEL_ID
    raw = (model_spec or "").strip()
    return raw.split(":", 1)[1].strip() if ":" in raw else (raw or SEED_ICL_2_0_MODEL_ID)


def _translate_volc_icl_error(
    code: Any,
    message: str = "",
    *,
    status_code: int | None = None,
) -> RuntimeError:
    """Translate Volcengine ICL 2.0 / MegaTTS error codes into actionable Chinese messages."""
    code_str = str(code).strip() if code is not None and not isinstance(code, bool) else ""
    msg_clean = str(message or "").strip()[:300]
    msg_low = msg_clean.lower()
    suffix = (
        f"（code={code_str}: {msg_clean}）"
        if (code_str and msg_clean)
        else (f"（{msg_clean or f'code={code_str}'}）" if (msg_clean or code_str) else "")
    )
    if code_str == "55000000" or (
        "speaker" in msg_low
        and ("not found" in msg_low or "invalid" in msg_low or "unauth" in msg_low)
    ):
        return RuntimeError(
            "火山语音 ICL 2.0 音色槽位（Speaker ID）未开通、尚未完成训练或与当前应用凭据不匹配，"
            f"请核对 `S_...` 音色 ID 与火山语音控制台权限{suffix}"
        )
    if code_str in ("1122", "1123") or "limit" in msg_low or "exceed" in msg_low:
        return RuntimeError(
            "火山语音 ICL 2.0 该音色槽位（`S_...`）已达 10 次覆写训练上限或超出额度，"
            f"请更换新的 `S_...` 槽位或复用已有音色{suffix}"
        )
    if status_code in (401, 403) or "auth" in msg_low or "token" in msg_low or "permission" in msg_low:
        return RuntimeError(
            "火山豆包语音凭据无效或无权调用 `seed-icl-2.0`，"
            f"请在「个人设置 → 模型服务」核对豆包语音 API Key / App ID / Access Token{suffix}"
        )
    if status_code == 429 or "qps" in msg_low or "rate" in msg_low:
        return RuntimeError(f"火山语音 ICL 2.0 并发或频率受限，请稍后重试{suffix}")
    return RuntimeError(f"火山语音 ICL 2.0 调用失败{suffix}")


def _find_wav_data_chunk(buf: bytes) -> tuple[int, int] | None:
    """Walk RIFF/WAVE subchunks from offset 12 and return `(data_offset, declared_data_size)`."""
    if len(buf) < 12 or buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        return None
    offset = 12
    buf_len = len(buf)
    while offset + 8 <= buf_len:
        chunk_id = buf[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", buf, offset + 4)[0]
        if chunk_id == b"data":
            return offset, chunk_size
        next_offset = offset + 8 + chunk_size + (chunk_size & 1)
        if next_offset <= offset or next_offset > buf_len:
            return None
        offset = next_offset
    return None


def _patch_streaming_wav_header(
    audio_bytes: bytes,
    *,
    stripped_duplicate_headers: bool = False,
) -> bytes:
    """Fix placeholder or per-chunk RIFF/data chunk sizes in streamed WAV responses."""
    if len(audio_bytes) < 44 or audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
        return audio_bytes
    expected_riff = len(audio_bytes) - 8
    cur_riff = struct.unpack_from("<I", audio_bytes, 4)[0]
    patch_riff = cur_riff in (0, 0xFFFFFFFF) or cur_riff != expected_riff

    data_info = _find_wav_data_chunk(audio_bytes)
    patch_data = False
    data_pos = -1
    expected_data = 0
    if data_info is not None:
        data_pos, cur_data = data_info
        expected_data = len(audio_bytes) - (data_pos + 8)
        if (
            cur_data in (0, 0xFFFFFFFF)
            or data_pos + 8 + cur_data > len(audio_bytes)
            or stripped_duplicate_headers
        ):
            patch_data = cur_data != expected_data

    if patch_riff or patch_data:
        buf = bytearray(audio_bytes)
        if patch_riff:
            struct.pack_into("<I", buf, 4, expected_riff)
        if patch_data and data_pos != -1 and data_pos + 8 <= len(buf):
            struct.pack_into("<I", buf, data_pos + 4, expected_data)
        return bytes(buf)
    return audio_bytes


def _assemble_icl_wav_audio(chunks: list[bytes], sample_rate: int) -> bytes:
    """Wrap raw 16-bit mono PCM chunks into a single valid WAV, or strip duplicate RIFF headers if already framed."""
    non_empty = [c for c in chunks if c]
    if not non_empty:
        return b""
    first = non_empty[0]
    if len(first) >= 44 and first[:4] == b"RIFF" and first[8:12] == b"WAVE":
        cleaned: list[bytes] = [first]
        stripped_duplicate_headers = False
        for chunk in non_empty[1:]:
            if len(chunk) >= 44 and chunk[:4] == b"RIFF" and chunk[8:12] == b"WAVE":
                stripped_duplicate_headers = True
                data_info = _find_wav_data_chunk(chunk)
                if data_info is not None and data_info[0] + 8 <= len(chunk):
                    chunk = chunk[data_info[0] + 8 :]
                else:
                    chunk = chunk[44:]
            if chunk:
                cleaned.append(chunk)
        return _patch_streaming_wav_header(
            b"".join(cleaned), stripped_duplicate_headers=stripped_duplicate_headers
        )

    pcm_bytes = b"".join(non_empty)
    num_channels = 1
    bits_per_sample = 16
    byte_rate = sample_rate * num_channels * (bits_per_sample // 8)
    block_align = num_channels * (bits_per_sample // 8)
    data_size = len(pcm_bytes)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + pcm_bytes


def format_seed_audio_1_5_voice_uri(raw_voice: str) -> str:
    """Format a preset speaker ID or registered Files API voice ID as `speaker://` or `file://` URI."""
    v = (raw_voice or "").strip()
    if not v:
        return ""
    if v.startswith(("speaker://", "file://", "http://", "https://", "data:", "tos://")):
        return v
    if v.startswith("file-v-"):
        return f"file://{v}"
    return f"speaker://{v}"


def _split_base64_data_uri(val: str) -> tuple[str | None, str | None]:
    """Split a `data:...;base64,<b64>` URI into `(None, b64)` or return `(url, None)`."""
    clean = (val or "").strip()
    if clean.startswith("data:") and ";base64," in clean:
        return None, clean.split(";base64,", 1)[1].strip()
    return clean, None


def _trim_glossary_term(raw: Any) -> str:
    """Enforce Seed Audio 1.5 dubbing glossary limits (<= 5 whitespace words, <= 50 chars)."""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    parts = txt.split()
    return " ".join(parts[:5])[:50].strip()


def _is_valid_tos_uri(url: str) -> bool:
    if not url.startswith("tos://"):
        return False
    rest = url[len("tos://") :]
    return "/" in rest and bool(rest.split("/", 1)[0].strip()) and bool(rest.split("/", 1)[1].strip())


def _assert_seed_audio_1_5_video_url(url: str, *, scene_label: str) -> str:
    clean = (url or "").strip()
    if not clean:
        raise ValueError(f"Seed Audio 1.5 {scene_label}需要提供参考视频")
    if clean.startswith("tos://"):
        if not _is_valid_tos_uri(clean):
            raise ValueError(f"Seed Audio 1.5 {scene_label}的 TOS 视频地址格式无效：{clean}")
        return clean
    if clean.startswith("data:") or not _is_public_http_url(clean):
        raise ValueError(
            f"Seed Audio 1.5 {scene_label}仅支持公网可访问的 HTTP(S) 视频链接或火山 TOS URI"
            "（不支持本地 Base64 或内网地址视频），请确保视频已存储在公网对象存储中"
        )
    return clean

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
    if header_size < 1 or len(raw) < header_size * 4:
        raise ValueError(
            f"Invalid SAUC frame: header_size={header_size} requires {header_size * 4} bytes, got {len(raw)}"
        )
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


def _extract_http_request_id(resp: Any, body: Any = None) -> str | None:
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        for hdr in ("x-request-id", "X-Request-Id", "X-Tt-Logid", "x-tt-logid"):
            val = headers.get(hdr)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if isinstance(body, dict):
        for key in ("request_id", "log_id", "reqid", "id"):
            raw_id = body.get(key)
            if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) and str(raw_id).strip():
                return str(raw_id).strip()
    return None


def _attach_audio_err_meta(
    exc: Exception,
    *,
    request_id: str | None = None,
    status_code: int | None = None,
    code: Any = None,
) -> Exception:
    if request_id:
        try:
            if not getattr(exc, "vendor_request_id", None):
                exc.vendor_request_id = request_id  # type: ignore[attr-defined]
        except Exception:
            pass
    if status_code is not None:
        try:
            if getattr(exc, "status_code", None) is None:
                exc.status_code = status_code  # type: ignore[attr-defined]
        except Exception:
            pass
    if code is not None and not isinstance(code, bool) and str(code).strip():
        try:
            if not getattr(exc, "code", None):
                exc.code = str(code).strip()  # type: ignore[attr-defined]
        except Exception:
            pass
    return exc


class VolcengineAudioProvider(AudioProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop_id: int | None = None
        self._srt_http_client: httpx.AsyncClient | None = None
        self._srt_http_client_loop_id: int | None = None

    @staticmethod
    def _current_loop_id() -> int | None:
        try:
            return id(asyncio.get_running_loop())
        except RuntimeError:
            return None

    @contextlib.asynccontextmanager
    async def _borrow_http_client(
        self,
        *,
        timeout: float | httpx.Timeout,
        follow_redirects: bool = False,
    ) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(
                timeout=timeout,
                trust_env=False,
                follow_redirects=follow_redirects,
            ) as temp_client:
                yield temp_client
            return
        loop_id = self._current_loop_id()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or (self._http_client_loop_id is not None and loop_id is not None and self._http_client_loop_id != loop_id)
        ):
            self._http_client = _ORIG_HTTPX_ASYNC_CLIENT(
                timeout=httpx.Timeout(360.0, connect=20.0),
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=12,
                    keepalive_expiry=30.0,
                ),
            )
            self._http_client_loop_id = loop_id
        yield self._http_client

    @contextlib.asynccontextmanager
    async def _borrow_srt_http_client(self) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with create_ssrf_safe_async_client(
                timeout=20.0,
                follow_redirects=False,
                allow_configured_storage=False,
            ) as temp_client:
                yield temp_client
            return
        loop_id = self._current_loop_id()
        if (
            self._srt_http_client is None
            or self._srt_http_client.is_closed
            or (
                self._srt_http_client_loop_id is not None
                and loop_id is not None
                and self._srt_http_client_loop_id != loop_id
            )
        ):
            self._srt_http_client = create_ssrf_safe_async_client(
                timeout=20.0,
                follow_redirects=False,
                allow_configured_storage=False,
                limits=httpx.Limits(
                    max_connections=16,
                    max_keepalive_connections=8,
                    keepalive_expiry=30.0,
                ),
            )
            self._srt_http_client_loop_id = loop_id
        yield self._srt_http_client

    async def aclose(self) -> None:
        """Close pooled HTTP clients held by this provider instance."""
        main_cli, srt_cli = self._http_client, self._srt_http_client
        self._http_client = None
        self._http_client_loop_id = None
        self._srt_http_client = None
        self._srt_http_client_loop_id = None
        for cli in (main_cli, srt_cli):
            if cli is not None and not cli.is_closed:
                with contextlib.suppress(Exception):
                    await cli.aclose()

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
            img_url, img_b64 = _split_base64_data_uri(req.reference_image_url)
            if img_b64:
                references.append({"image_data": img_b64})
            elif img_url:
                references.append({"image_url": img_url})
        else:
            if req.voice_id:
                clean_voice = str(req.voice_id).strip()
                if clean_voice:
                    references.append({"speaker": clean_voice})
            for raw_audio in req.reference_audio_urls or []:
                clean_a = str(raw_audio or "").strip()
                if not clean_a:
                    continue
                aud_url, aud_b64 = _split_base64_data_uri(clean_a)
                if aud_b64:
                    references.append({"audio_data": aud_b64})
                elif aud_url:
                    references.append({"audio_url": aud_url})
            if len(references) > 3:
                raise ValueError("Seed Audio 1.0 最多支持 3 条参考音频（含音色）。")

        audio_format = req.audio_format if req.audio_format in ("wav", "mp3", "pcm", "ogg_opus") else "mp3"
        try:
            coerced_sr = int(req.sample_rate)
        except (TypeError, ValueError):
            coerced_sr = 44100 if audio_format == "mp3" else 40000

        if audio_format == "ogg_opus":
            sample_rate = 48000
        elif audio_format == "mp3":
            sample_rate = coerced_sr if coerced_sr in SEED_AUDIO_1_0_MP3_SAMPLE_RATES else 44100
        else:
            sample_rate = coerced_sr if coerced_sr in SEED_AUDIO_1_0_PCM_SAMPLE_RATES else 40000

        payload: dict[str, Any] = {
            "model": req.model_id or "seed-audio-1.0",
            "text_prompt": (req.text or "")[:3000],
            "audio_config": {
                "format": audio_format,
                "sample_rate": sample_rate,
                "speech_rate": max(-50, min(100, int(req.speech_rate))),
                "loudness_rate": max(-50, min(100, int(req.loudness_rate))),
                "pitch_rate": max(-12, min(12, int(req.pitch_rate))),
                "enable_subtitle": req.enable_subtitle,
            },
        }
        raw_wm = req.params.get("watermark")
        wm: dict[str, Any] = dict(raw_wm) if isinstance(raw_wm, dict) else {}
        if req.watermark and "aigc_watermark" not in wm:
            wm["aigc_watermark"] = True
        if wm:
            payload["watermark"] = wm
        if references:
            payload["references"] = references
        return payload

    def build_ark_audio_1_5_payload(self, req: AudioGenerationRequest) -> dict[str, Any]:
        """Build validated JSON payload for Volcengine Ark `POST /api/v3/contents/generations` (`Seed-Audio-1.5`)."""
        audio_format = req.audio_format if req.audio_format in ("wav", "mp3", "pcm", "ogg_opus") else "wav"
        try:
            coerced_sr = int(req.sample_rate)
        except (TypeError, ValueError):
            coerced_sr = 44100
        if audio_format == "ogg_opus":
            sample_rate = 48000
        elif coerced_sr in SEED_AUDIO_1_5_SAMPLE_RATES:
            sample_rate = coerced_sr
        else:
            sample_rate = 44100

        model_id = normalize_seed_audio_1_5_model_id(req.model_id)

        task_type = (req.audio_task_type or "generate").strip().lower()
        if task_type not in ("generate", "separate", "dubbing"):
            raise ValueError(
                f"不支持的 Seed Audio 1.5 任务类型 `{req.audio_task_type}`（仅支持 generate / separate / dubbing）"
            )
        clean_prompt = (req.text or "").strip()[:10_000]
        content: list[dict[str, Any]] = []
        include: list[str] = []
        audio_config: dict[str, Any] = {"sample_rate": sample_rate}
        dubbing_payload: dict[str, Any] | None = None

        if task_type == "dubbing":
            vid_url = _assert_seed_audio_1_5_video_url(
                req.reference_video_url or "", scene_label="视频翻配"
            )
            content.append(
                {
                    "type": "video_url",
                    "video_url": {"url": vid_url},
                    "role": "dubbing_video",
                }
            )
            raw_dub = dict(req.dubbing_config or {})
            raw_lang = str(raw_dub.get("target_language") or "en").strip()
            target_lang = _SEED_AUDIO_1_5_DUBBING_LANG_MAP.get(raw_lang.replace("_", "-").lower())
            if not target_lang:
                raise ValueError(
                    f"Seed Audio 1.5 视频翻配不支持目标语种 `{raw_lang}`"
                    "（可选如 zh / en / ja / ko / fr / de / es-ES / es-MX / pt-BR / th / vi 等 30 种语种）"
                )
            dubbing_payload = {"target_language": target_lang}
            enh = str(raw_dub.get("dialogue_enhancement") or "").strip().lower()
            if enh in SEED_AUDIO_1_5_DIALOGUE_ENHANCEMENTS and enh != "off":
                dubbing_payload["dialogue_enhancement"] = enh

            raw_gloss = raw_dub.get("glossaries")
            clean_gloss: list[dict[str, str]] = []
            if isinstance(raw_gloss, list):
                for item in raw_gloss:
                    if not isinstance(item, dict):
                        continue
                    src_w = _trim_glossary_term(item.get("source"))
                    if not src_w:
                        continue
                    tgt_w = _trim_glossary_term(item.get("target"))
                    g_entry: dict[str, str] = {"source": src_w}
                    if tgt_w:
                        g_entry["target"] = tgt_w
                    clean_gloss.append(g_entry)
                    if len(clean_gloss) >= 20:
                        break

            raw_custom_sub = raw_dub.get("custom_subtitle")
            sub_url = ""
            if isinstance(raw_custom_sub, dict):
                sub_url = str(raw_custom_sub.get("url") or "").strip()
            elif isinstance(raw_custom_sub, str):
                sub_url = raw_custom_sub.strip()
            has_custom_sub = bool(sub_url)
            has_gloss = len(clean_gloss) > 0
            if has_custom_sub and has_gloss:
                raise ValueError("Seed Audio 1.5 视频翻配的 custom_subtitle 与 glossaries 互斥，不能同时传入")
            if has_custom_sub:
                if sub_url.startswith("tos://"):
                    if not _is_valid_tos_uri(sub_url):
                        raise ValueError(
                            "Seed Audio 1.5 视频翻配的 custom_subtitle.url 格式无效（需为合法的 tos://bucket/key）"
                        )
                elif not _is_public_http_url(sub_url):
                    raise ValueError(
                        "Seed Audio 1.5 视频翻配的 custom_subtitle.url 必须为公网可访问的 "
                        "HTTP(S) URL 或 TOS URI（不支持本地/内网地址或 data URI）"
                    )
                dubbing_payload["custom_subtitle"] = {"format": "srt", "url": sub_url}
            elif has_gloss:
                dubbing_payload["glossaries"] = clean_gloss

            if req.include_video:
                include.append("video_url")
            if req.enable_subtitle and not has_custom_sub:
                include.extend(["subtitles.srt", "subtitles_source.srt"])

        elif task_type == "separate":
            clean_audios = [
                str(u or "").strip() for u in (req.reference_audio_urls or []) if str(u or "").strip()
            ]
            if not clean_audios:
                raise ValueError("Seed Audio 1.5 音频分轨需要连接 1 段待分轨的音频节点")
            if len(clean_audios) > 1:
                raise ValueError(
                    f"Seed Audio 1.5 音频分轨仅支持传入 1 段待分轨音频，当前传入了 {len(clean_audios)} 段"
                )
            sep_audio_url = clean_audios[0]
            if sep_audio_url.startswith(("speaker://", "file://")):
                raise ValueError(
                    "Seed Audio 1.5 音频分轨不支持音色 ID（speaker:// 或 file://），请连接真实音频文件节点"
                )
            if sep_audio_url.startswith("tos://"):
                raise ValueError(
                    "Seed Audio 1.5 音频分轨不支持 tos:// 音频地址"
                    "（仅视频与翻配自定义字幕支持 tos://），请改用公网 HTTP(S) URL 或 Base64 Data URI"
                )
            if not (sep_audio_url.startswith("data:") or _is_public_http_url(sep_audio_url)):
                raise ValueError(
                    "Seed Audio 1.5 音频分轨音频地址必须为公网 HTTP(S) URL 或 Base64 Data URI"
                )
            sep_prompt = (
                clean_prompt
                or "请将这段音频分成三轨：所有人声和说话声一轨；所有背景音乐一轨；所有非音乐类音效一轨。"
            )
            content.append({"type": "text", "text": sep_prompt})
            content.append(
                {
                    "type": "audio_url",
                    "audio_url": {"url": sep_audio_url},
                    "role": "separate_audio",
                }
            )
        else:
            if not clean_prompt:
                raise ValueError("Seed Audio 1.5 音频生成需要提供提示词（请输入声音、台词、配乐或音效描述）")
            content.append({"type": "text", "text": clean_prompt})

            clean_ref_image = (req.reference_image_url or "").strip()
            clean_ref_video = (req.reference_video_url or "").strip()

            audio_uris: list[str] = []
            for raw_a in req.reference_audio_urls or []:
                a_url = str(raw_a or "").strip()
                if not a_url:
                    continue
                if a_url.startswith("tos://"):
                    raise ValueError(
                        "Seed Audio 1.5 参考音频不支持 tos:// 地址"
                        "（仅视频与翻配自定义字幕支持 tos://），"
                        "请改用公网 HTTP(S) URL、Base64 Data URI、speaker:// 或 file://<FILE_ID>"
                    )
                if not (
                    a_url.startswith(("speaker://", "file://", "data:"))
                    or _is_public_http_url(a_url)
                ):
                    raise ValueError(
                        f"Seed Audio 1.5 参考音频地址格式无效或非公网可访问：{a_url[:120]}"
                    )
                if a_url not in audio_uris:
                    audio_uris.append(a_url)
            if req.voice_id:
                v_uri = format_seed_audio_1_5_voice_uri(req.voice_id)
                if v_uri:
                    if v_uri.startswith("tos://"):
                        raise ValueError(
                            "Seed Audio 1.5 音色/参考音频不支持 tos:// 地址"
                            "（仅视频与翻配自定义字幕支持 tos://），"
                            "请改用公网 HTTP(S) URL、Base64 Data URI、speaker:// 或 file://<FILE_ID>"
                        )
                    if not (
                        v_uri.startswith(("speaker://", "file://", "data:"))
                        or _is_public_http_url(v_uri)
                    ):
                        raise ValueError(f"Seed Audio 1.5 音色/参考音频地址无效：{v_uri[:120]}")
                    if v_uri not in audio_uris:
                        audio_uris.append(v_uri)
            if len(audio_uris) > 6:
                raise ValueError(
                    "Seed Audio 1.5 参考音频与节点音色合计最多 6 段，请减少参考音频或取消单独音色。"
                )

            has_vid = bool(clean_ref_video)
            if clean_ref_image and (audio_uris or has_vid):
                raise ValueError(
                    "Seed Audio 1.5 不支持同时混用参考图片与参考音频/视频，请单独使用图片参考或音视频参考"
                )

            if clean_ref_image:
                if clean_ref_image.startswith("tos://"):
                    raise ValueError(
                        "Seed Audio 1.5 参考图片不支持 tos:// 地址"
                        "（仅视频与翻配自定义字幕支持 tos://），请改用公网 HTTP(S) URL 或 Base64 Data URI"
                    )
                if not (clean_ref_image.startswith("data:") or _is_public_http_url(clean_ref_image)):
                    raise ValueError(
                        "Seed Audio 1.5 参考图片地址必须为公网 HTTP(S) URL 或 Base64 Data URI"
                    )
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": clean_ref_image},
                        "role": "reference_image",
                    }
                )
            else:
                if has_vid:
                    vid_url = _assert_seed_audio_1_5_video_url(
                        clean_ref_video, scene_label="参考视频配音"
                    )
                    content.append(
                        {
                            "type": "video_url",
                            "video_url": {"url": vid_url},
                            "role": "reference_video",
                        }
                    )
                    if req.include_video:
                        include.append("video_url")
                for a_uri in audio_uris:
                    content.append(
                        {
                            "type": "audio_url",
                            "audio_url": {"url": a_uri},
                            "role": "reference_audio",
                        }
                    )

            if req.enable_subtitle:
                include.append("subtitles.srt")

            # Official doc guardrail: do NOT pass speech_rate when requesting video_url (would desync A/V)
            if "video_url" not in include:
                audio_config["speech_rate"] = max(-50, min(100, int(req.speech_rate)))
            audio_config["loudness_rate"] = max(-50, min(100, int(req.loudness_rate)))
            audio_config["pitch_rate"] = max(-12, min(12, int(req.pitch_rate)))

        payload: dict[str, Any] = {
            "model": model_id,
            "content": content,
            "output_format": audio_format,
            "audio_config": audio_config,
            "watermark": bool(req.watermark),
        }
        if dubbing_payload is not None:
            payload["dubbing_config"] = dubbing_payload
        if include:
            payload["include"] = include
        return payload

    async def _generate_ark_audio_1_5(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        api_key = (self.settings.volcengine_ark_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "Seed Audio 1.5 通过火山方舟调用，请先在「个人设置 → 模型服务」中配置你的火山方舟 API Key"
            )

        payload = self.build_ark_audio_1_5_payload(req)
        task_type = (req.audio_task_type or "generate").strip().lower()
        create_url = f"{self.settings.volcengine_ark_base_url.rstrip('/')}/contents/generations"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        status_label = {
            "separate": "音频分轨",
            "dubbing": "视频翻配",
        }.get(task_type, "音频生成")
        if on_progress:
            await on_progress(20, f"正在调用火山方舟 Seed Audio 1.5 ({status_label})...")

        read_timeout_sec = (
            95.0 if task_type == "generate" else (900.0 if task_type == "dubbing" else 360.0)
        )
        req_timeout = httpx.Timeout(read_timeout_sec, connect=20.0)
        max_attempts = 2 if task_type == "generate" else 1
        is_mocked_http = httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT
        async with self._borrow_http_client(timeout=req_timeout) as client:
            is_mocked_client = is_mocked_http or not isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT)
            progress_ticker_task: asyncio.Task[None] | None = None
            if on_progress is not None:

                async def _tick_sa15_progress() -> None:
                    for pct_tick in (28, 40, 52, 64, 74):
                        await asyncio.sleep(8.0)
                        with contextlib.suppress(Exception):
                            await on_progress(
                                pct_tick,
                                f"正在合成 Seed Audio 1.5 ({status_label} · {pct_tick}%)...",
                            )

                progress_ticker_task = asyncio.create_task(_tick_sa15_progress())

            try:
                resp: httpx.Response | None = None
                for attempt_idx in range(max_attempts):
                    try:
                        if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT):
                            resp = await client.post(
                                create_url, headers=headers, json=payload, timeout=req_timeout
                            )
                        else:
                            resp = await client.post(create_url, headers=headers, json=payload)
                        break
                    except (httpx.ReadTimeout, httpx.ConnectTimeout) as timeout_exc:
                        if attempt_idx + 1 < max_attempts:
                            if on_progress is not None:
                                with contextlib.suppress(Exception):
                                    await on_progress(
                                        28,
                                        f"Seed Audio 1.5 ({status_label}) 响应超时，正在自动重试...",
                                    )
                            continue
                        err_str = f"{type(timeout_exc).__name__}: {timeout_exc}".rstrip(": ")
                        raise RuntimeError(
                            f"连接火山方舟 Seed Audio 1.5 接口失败：{err_str}"
                        ) from timeout_exc
                    except httpx.HTTPError as exc:
                        err_str = f"{type(exc).__name__}: {exc}".rstrip(": ")
                        raise RuntimeError(
                            f"连接火山方舟 Seed Audio 1.5 接口失败：{err_str}"
                        ) from exc
                assert resp is not None
            finally:
                if progress_ticker_task is not None:
                    progress_ticker_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await progress_ticker_task

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            req_id = _extract_http_request_id(resp, body)

            if resp.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
                err_obj = body.get("error") if isinstance(body, dict) else None
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                raw_err_msg = (
                    f"{err_obj.get('code', '')}: {err_obj.get('message', '')}".strip(": ")
                    if isinstance(err_obj, dict)
                    else str(err_obj or body)[:400]
                )
                translated = translate_volcengine_error(
                    RuntimeError(f"HTTP {resp.status_code} {raw_err_msg}"),
                    model_id=payload["model"],
                )
                if translated is not None:
                    raise _attach_audio_err_meta(
                        translated,
                        request_id=req_id,
                        status_code=resp.status_code,
                        code=err_code,
                    )
                raise _attach_audio_err_meta(
                    RuntimeError(
                        f"火山方舟 Seed Audio 1.5 调用失败（HTTP {resp.status_code}）：{raw_err_msg}"
                    ),
                    request_id=req_id,
                    status_code=resp.status_code,
                    code=err_code,
                )

            if not isinstance(body, dict):
                raise _attach_audio_err_meta(
                    RuntimeError("火山方舟 Seed Audio 1.5 返回了无法解析的响应格式"),
                    request_id=req_id,
                    status_code=resp.status_code,
                )

            content_out = body.get("content") if isinstance(body.get("content"), dict) else {}
            audios_raw = content_out.get("audios") if isinstance(content_out.get("audios"), list) else []
            audios = [
                a for a in audios_raw if isinstance(a, dict) and str(a.get("url") or "").strip()
            ]
            if not audios:
                raise _attach_audio_err_meta(
                    RuntimeError("火山方舟 Seed Audio 1.5 生成成功但未返回音频地址"),
                    request_id=req_id,
                    status_code=resp.status_code,
                )

            if on_progress:
                await on_progress(82, "音频生成完成，正在拉取字幕并转存至对象存储...")

            async def _fetch_srt_from_list(items: Any) -> tuple[str | None, str | None]:
                if not isinstance(items, list):
                    return None, None
                srt_url = ""
                for it in items:
                    if isinstance(it, dict) and str(it.get("format") or "").strip().lower() == "srt":
                        cand = str(it.get("url") or "").strip()
                        if cand:
                            srt_url = cand
                            break
                if not srt_url:
                    return None, None
                current_url = srt_url
                try:
                    async with self._borrow_srt_http_client() as srt_client:
                        srt_is_mocked = is_mocked_client or not isinstance(
                            srt_client, _ORIG_HTTPX_ASYNC_CLIENT
                        )
                        for _hop in range(5):
                            if not await is_safe_remote_http_url(
                                current_url, allow_unresolvable_mock=srt_is_mocked
                            ):
                                logger.warning(
                                    "Blocked unsafe Seed Audio 1.5 SRT URL: %s", current_url
                                )
                                return None, srt_url
                            if isinstance(srt_client, _ORIG_HTTPX_ASYNC_CLIENT):
                                async with srt_client.stream(
                                    "GET",
                                    current_url,
                                    timeout=20.0,
                                    follow_redirects=False,
                                ) as srt_resp:
                                    if srt_resp.status_code in (301, 302, 303, 307, 308):
                                        loc = srt_resp.headers.get("location", "").strip()
                                        if not loc or _hop == 4:
                                            logger.warning(
                                                "Seed Audio 1.5 SRT redirect limit or missing Location for %s",
                                                srt_url,
                                            )
                                            return None, srt_url
                                        current_url = urljoin(current_url, loc)
                                        continue
                                    if not (200 <= srt_resp.status_code < 300):
                                        logger.warning(
                                            "Failed to fetch Seed Audio 1.5 SRT from %s: HTTP %s",
                                            current_url,
                                            srt_resp.status_code,
                                        )
                                        return None, srt_url
                                    clen_raw = srt_resp.headers.get("content-length")
                                    if clen_raw and clen_raw.isdigit() and int(clen_raw) > _MAX_SRT_BYTES:
                                        logger.warning(
                                            "Seed Audio 1.5 SRT exceeded %d bytes from %s",
                                            _MAX_SRT_BYTES,
                                            current_url,
                                        )
                                        return None, srt_url
                                    chunks: list[bytes] = []
                                    total = 0
                                    async for chunk in srt_resp.aiter_bytes(chunk_size=65536):
                                        total += len(chunk)
                                        if total > _MAX_SRT_BYTES:
                                            logger.warning(
                                                "Seed Audio 1.5 SRT stream exceeded %d bytes from %s",
                                                _MAX_SRT_BYTES,
                                                current_url,
                                            )
                                            return None, srt_url
                                        chunks.append(chunk)
                                    decoded = b"".join(chunks).decode("utf-8-sig", errors="replace").strip()
                                    return (decoded or None), srt_url
                            else:
                                srt_resp = await srt_client.get(
                                    current_url,
                                    timeout=20.0,
                                    follow_redirects=False,
                                )
                                resp_headers = getattr(srt_resp, "headers", None) or {}
                                if srt_resp.status_code in (301, 302, 303, 307, 308):
                                    loc = str(resp_headers.get("location") or "").strip()
                                    if not loc or _hop == 4:
                                        logger.warning(
                                            "Seed Audio 1.5 SRT redirect limit or missing Location for %s",
                                            srt_url,
                                        )
                                        return None, srt_url
                                    current_url = urljoin(current_url, loc)
                                    continue
                                if not (200 <= srt_resp.status_code < 300):
                                    logger.warning(
                                        "Failed to fetch Seed Audio 1.5 SRT from %s: HTTP %s",
                                        current_url,
                                        srt_resp.status_code,
                                    )
                                    return None, srt_url
                                raw_bytes = getattr(srt_resp, "content", None)
                                if isinstance(raw_bytes, (bytes, bytearray)):
                                    if len(raw_bytes) > _MAX_SRT_BYTES:
                                        logger.warning(
                                            "Seed Audio 1.5 SRT exceeded %d bytes from %s",
                                            _MAX_SRT_BYTES,
                                            current_url,
                                        )
                                        return None, srt_url
                                    decoded = bytes(raw_bytes).decode("utf-8-sig", errors="replace").strip()
                                    return (decoded or None), srt_url
                                raw_txt = str(getattr(srt_resp, "text", "") or "")
                                if len(raw_txt.encode("utf-8")) > _MAX_SRT_BYTES:
                                    logger.warning(
                                        "Seed Audio 1.5 SRT exceeded %d bytes from %s",
                                        _MAX_SRT_BYTES,
                                        current_url,
                                    )
                                    return None, srt_url
                                decoded = raw_txt.lstrip("\ufeff").strip()
                                return (decoded or None), srt_url
                except Exception as exc:
                    logger.warning("Failed to fetch Seed Audio 1.5 SRT from %s: %s", srt_url, exc)
                return None, srt_url

            subtitle_srt, subtitle_srt_url = await _fetch_srt_from_list(content_out.get("subtitles"))
            subtitle_source_srt, subtitle_source_srt_url = await _fetch_srt_from_list(
                content_out.get("subtitles_source")
            )

        usage_obj = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        final_ms = usage_obj.get("final_duration_ms") or usage_obj.get("duration_ms")
        orig_ms = usage_obj.get("duration_ms") or final_ms
        total_duration_sec = round(float(final_ms) / 1000.0, 3) if final_ms else None
        if task_type == "separate" and len(audios) > 1 and final_ms:
            duration_sec = round(float(final_ms) / 1000.0 / len(audios), 3)
        else:
            duration_sec = total_duration_sec
        orig_duration_sec = round(float(orig_ms) / 1000.0, 3) if orig_ms else duration_sec

        primary = audios[0]
        extra_audios = [
            {
                "url": str(a["url"]).strip(),
                "type": str(a.get("type") or "").strip(),
                "description": str(a.get("description") or "").strip(),
            }
            for a in audios[1:]
        ]
        out_video_url = str(content_out.get("video_url") or "").strip() or None
        out_fmt = str(body.get("output_format") or payload["output_format"]).strip().lower()

        meta: dict[str, Any] = {
            "request_id": req_id or body.get("id"),
            "duration": duration_sec,
            "original_duration": orig_duration_sec,
            "usage": usage_obj,
            "task_type": task_type,
        }
        if task_type == "separate" and len(audios) > 1 and total_duration_sec is not None:
            meta["total_duration"] = total_duration_sec
        if primary.get("type"):
            meta["track_type"] = str(primary["type"]).strip()
        if primary.get("description"):
            meta["track_description"] = str(primary["description"]).strip()
        if extra_audios:
            meta["extra_audios"] = extra_audios
        if out_video_url:
            meta["video_url"] = out_video_url
        if subtitle_srt:
            meta["subtitle_srt"] = subtitle_srt
        if subtitle_srt_url:
            meta["subtitle_srt_url"] = subtitle_srt_url
        if subtitle_source_srt:
            meta["subtitle_source_srt"] = subtitle_source_srt
        if subtitle_source_srt_url:
            meta["subtitle_source_srt_url"] = subtitle_source_srt_url
        if isinstance(body.get("dubbing_config"), dict):
            meta["dubbing_config"] = body["dubbing_config"]

        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=str(body.get("model") or payload["model"]),
            media_url=str(primary["url"]).strip(),
            mime_type=AUDIO_MIME_MAP.get(out_fmt, "audio/wav"),
            vendor_task_id=str(body.get("id") or "") or None,
            extra_media_urls=[a["url"] for a in extra_audios],
            metadata=meta,
            vendor_request_id=req_id,
        )

    async def enroll_icl_2_0(
        self,
        wav_bytes: bytes,
        speaker_id: str,
        *,
        audio_format: str = "wav",
        text: str | None = None,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Upload & train a voice clone sample on a Volcengine ICL 2.0 (`S_...`) speaker slot (`model_type=4`)."""
        if not wav_bytes:
            raise ValueError("参考音频内容为空，无法上传训练火山 ICL 2.0 音色")
        clean_speaker = (speaker_id or self.settings.volcengine_icl_speaker_id or "").strip()
        if not clean_speaker:
            raise ValueError(
                "火山语音 ICL 2.0 音色训练需要提供音色槽位 ID（`S_...`），"
                "请在界面填写或先在「个人设置 → 模型服务」中配置默认 ICL Speaker ID"
            )
        app_id = (self.settings.volcengine_speech_app_id or "").strip()
        if not app_id:
            raise RuntimeError(
                "应用内训练火山 ICL 2.0 音色需要先在「个人设置 → 模型服务 → 火山语音」中填写"
                "「App ID」与「Access Token」（如您已在火山控制台完成训练，可直接填 `S_...` 音色 ID 免训练直连合成）"
            )
        access_token = (self.settings.volcengine_speech_access_token or "").strip()
        if not access_token:
            raise ValueError(
                "火山语音 ICL 2.0 音色训练需要配置 Access Token（volcengine_speech_access_token）"
            )
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Resource-Id": ICL_2_0_RESOURCE_ID,
            "Authorization": f"Bearer;{access_token}",
        }

        audio_item: dict[str, Any] = {
            "audio_bytes": base64.b64encode(wav_bytes).decode("ascii"),
            "audio_format": (audio_format or "wav").strip().lower() or "wav",
        }
        if text and text.strip():
            audio_item["text"] = text.strip()[:500]
        upload_payload: dict[str, Any] = {
            "appid": app_id,
            "speaker_id": clean_speaker,
            "audios": [audio_item],
            "source": 2,
            "language": 0,
            "model_type": 4,
        }
        status_payload = {"appid": app_id, "speaker_id": clean_speaker}

        async with self._borrow_http_client(timeout=120.0, follow_redirects=False) as client:
            # Best-effort pre-upload status snapshot to avoid accepting stale status=2/3/4 during retrain
            prev_status: int | None = None
            prev_version = ""
            prev_demo_audio = ""
            try:
                if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT):
                    pre_resp = await client.post(
                        MEGA_TTS_STATUS_URL,
                        headers=headers,
                        json=status_payload,
                        timeout=10.0,
                    )
                else:
                    pre_resp = await client.post(
                        MEGA_TTS_STATUS_URL, headers=headers, json=status_payload
                    )
                if pre_resp.status_code < 400:
                    pre_body: Any = pre_resp.json()
                    if isinstance(pre_body, dict):
                        pre_base = (
                            pre_body.get("BaseResp")
                            if isinstance(pre_body.get("BaseResp"), dict)
                            else {}
                        )
                        if pre_base.get("StatusCode") in (None, 0):
                            raw_prev_st = pre_body.get("status")
                            try:
                                prev_st_int = int(raw_prev_st) if raw_prev_st is not None else None
                            except (TypeError, ValueError):
                                prev_st_int = None
                            if prev_st_int in (2, 3, 4):
                                prev_status = prev_st_int
                                prev_version = str(pre_body.get("version") or "").strip()
                                prev_demo_audio = str(pre_body.get("demo_audio") or "").strip()
            except Exception:
                pass

            try:
                if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT):
                    up_resp = await client.post(
                        MEGA_TTS_UPLOAD_URL,
                        headers=headers,
                        json=upload_payload,
                        timeout=60.0,
                    )
                else:
                    up_resp = await client.post(
                        MEGA_TTS_UPLOAD_URL, headers=headers, json=upload_payload
                    )
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接火山 MegaTTS 上传接口失败：{exc}") from exc

            try:
                up_body: Any = up_resp.json()
            except ValueError:
                up_body = up_resp.text
            req_id = _extract_http_request_id(up_resp, up_body)
            base_resp = (
                up_body.get("BaseResp")
                if isinstance(up_body, dict) and isinstance(up_body.get("BaseResp"), dict)
                else {}
            )
            status_code_val = base_resp.get("StatusCode")
            if up_resp.status_code >= 400 or (status_code_val not in (None, 0)):
                err_msg = str(
                    base_resp.get("StatusMessage")
                    or (up_body.get("message") if isinstance(up_body, dict) else up_body)
                    or ""
                )
                raise _attach_audio_err_meta(
                    _translate_volc_icl_error(
                        status_code_val if status_code_val is not None else up_resp.status_code,
                        err_msg,
                        status_code=up_resp.status_code,
                    ),
                    request_id=req_id,
                    status_code=up_resp.status_code,
                    code=status_code_val,
                )

            # Poll MegaTTS training status until Ready (2=Success, 4=Active) or Failed (3)
            deadline = time.monotonic() + timeout_seconds
            last_status: int | None = None
            saw_training = False
            stale_ready_polls = 0
            stale_failed_polls = 0
            if poll_interval_seconds > 0:
                await asyncio.sleep(min(poll_interval_seconds, max(0.0, deadline - time.monotonic())))
            while time.monotonic() < deadline:
                try:
                    if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT):
                        st_resp = await client.post(
                            MEGA_TTS_STATUS_URL,
                            headers=headers,
                            json=status_payload,
                            timeout=min(20.0, max(5.0, deadline - time.monotonic())),
                        )
                    else:
                        st_resp = await client.post(
                            MEGA_TTS_STATUS_URL, headers=headers, json=status_payload
                        )
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"轮询火山 MegaTTS 训练状态失败：{exc}") from exc

                try:
                    st_body: Any = st_resp.json()
                except ValueError:
                    st_body = st_resp.text
                st_req_id = _extract_http_request_id(st_resp, st_body) or req_id
                st_base = (
                    st_body.get("BaseResp")
                    if isinstance(st_body, dict) and isinstance(st_body.get("BaseResp"), dict)
                    else {}
                )
                st_code = st_base.get("StatusCode")
                if st_resp.status_code >= 400 or (st_code not in (None, 0)):
                    err_msg = str(
                        st_base.get("StatusMessage")
                        or (st_body.get("message") if isinstance(st_body, dict) else st_body)
                        or ""
                    )
                    raise _attach_audio_err_meta(
                        _translate_volc_icl_error(
                            st_code if st_code is not None else st_resp.status_code,
                            err_msg,
                            status_code=st_resp.status_code,
                        ),
                        request_id=st_req_id,
                        status_code=st_resp.status_code,
                        code=st_code,
                    )

                raw_train_status = st_body.get("status") if isinstance(st_body, dict) else None
                try:
                    train_status = int(raw_train_status) if raw_train_status is not None else 0
                except (TypeError, ValueError):
                    train_status = 0
                last_status = train_status

                if train_status == 1:
                    saw_training = True
                elif train_status in (2, 4):
                    cur_version = (
                        str(st_body.get("version") or "").strip()
                        if isinstance(st_body, dict)
                        else ""
                    )
                    cur_demo = (
                        str(st_body.get("demo_audio") or "").strip()
                        if isinstance(st_body, dict)
                        else ""
                    )
                    if prev_status in (2, 4) and not saw_training:
                        version_changed = bool(
                            prev_version and cur_version and cur_version != prev_version
                        )
                        demo_changed = bool(
                            prev_demo_audio and cur_demo and cur_demo != prev_demo_audio
                        )
                        if not version_changed and not demo_changed:
                            stale_ready_polls += 1
                            if stale_ready_polls <= 3:
                                await asyncio.sleep(poll_interval_seconds)
                                continue
                    return {
                        "speaker_id": clean_speaker,
                        "status": train_status,
                        "version": st_body.get("version") if isinstance(st_body, dict) else None,
                        "demo_audio": st_body.get("demo_audio") if isinstance(st_body, dict) else None,
                        "request_id": st_req_id,
                        "raw": st_body,
                    }
                if train_status == 3:
                    if prev_status == 3 and not saw_training:
                        stale_failed_polls += 1
                        if stale_failed_polls <= 3:
                            await asyncio.sleep(
                                min(poll_interval_seconds, max(0.0, deadline - time.monotonic()))
                            )
                            continue
                    fail_msg = str(st_base.get("StatusMessage") or "").strip()
                    raise _attach_audio_err_meta(
                        RuntimeError(
                            "火山 ICL 2.0 音色训练失败，请确保参考音频人声清晰、背景干净且时长为 3~20 秒"
                            + (f"（{fail_msg}）" if fail_msg else "")
                        ),
                        request_id=st_req_id,
                        code="3",
                    )
                await asyncio.sleep(min(poll_interval_seconds, max(0.0, deadline - time.monotonic())))

            raise _attach_audio_err_meta(
                TimeoutError(
                    f"火山 ICL 2.0 音色训练轮询超时（last_status={last_status}），请稍后重试"
                ),
                request_id=req_id,
            )

    async def _generate_icl_2_0(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        """Synthesize cloned speech via Volcengine OpenSpeech v3 Unidirectional NDJSON API (`seed-icl-2.0`)."""
        clean_text = (req.text or "").strip()
        if not clean_text:
            raise ValueError("语音合成文本不能为空")
        speaker_id = (req.voice_id or self.settings.volcengine_icl_speaker_id or "").strip()
        if not speaker_id:
            raise ValueError(
                "火山语音 ICL 2.0 需要指定已开通的音色槽位 ID（`S_...`），"
                "请在节点音色中填写或先在「个人设置 → 模型服务」中配置默认 ICL Speaker ID"
            )

        headers = {
            "Content-Type": "application/json",
            **self._speech_auth_headers(is_asr=False),
            "X-Api-Resource-Id": ICL_2_0_RESOURCE_ID,
        }
        raw_fmt = str(req.audio_format or "").strip().lower()
        audio_format = raw_fmt if raw_fmt in ("wav", "mp3", "pcm", "ogg_opus") else "wav"
        wire_format = "pcm" if audio_format == "wav" else audio_format
        try:
            coerced_sr = int(req.sample_rate)
        except (TypeError, ValueError):
            coerced_sr = 24000
        sample_rate = coerced_sr if coerced_sr in _ICL_2_0_SAMPLE_RATES else 24000

        additions_obj: dict[str, Any] = {
            "model_type": 4,
            "disable_markdown_filter": True,
        }
        payload: dict[str, Any] = {
            "user": {"uid": "lumen_canvas_user"},
            "req_params": {
                "text": clean_text[:3000],
                "speaker": speaker_id,
                "audio_params": {
                    "format": wire_format,
                    "sample_rate": sample_rate,
                    "speech_rate": max(-50, min(100, int(req.speech_rate))),
                    "loudness_rate": max(-50, min(100, int(req.loudness_rate))),
                },
                "additions": json.dumps(additions_obj, ensure_ascii=False),
            },
        }

        if on_progress:
            await on_progress(25, f"正在调用火山语音 ICL 2.0 ({speaker_id}) 合成人声...")

        audio_chunks: list[bytes] = []
        total_bytes = 0
        usage_obj: dict[str, Any] = {}
        req_id: str | None = None
        finished_ok = False

        def _process_ndjson_line(raw_line: str, status_code: int) -> bool:
            nonlocal total_bytes
            line = raw_line.strip()
            if not line:
                return False
            try:
                obj = json.loads(line)
            except ValueError as exc:
                raise _attach_audio_err_meta(
                    RuntimeError(f"火山 ICL 2.0 返回了无法解析的 NDJSON 行：{line[:120]}"),
                    request_id=req_id,
                    status_code=status_code,
                ) from exc
            if not isinstance(obj, dict):
                return False
            code = obj.get("code")
            if code == 20000000:
                if isinstance(obj.get("usage"), dict):
                    usage_obj.update(obj["usage"])
                return True
            if code not in (None, 0):
                raise _attach_audio_err_meta(
                    _translate_volc_icl_error(
                        code, str(obj.get("message") or ""), status_code=status_code
                    ),
                    request_id=req_id,
                    status_code=status_code,
                    code=code,
                )
            b64_data = obj.get("data")
            if isinstance(b64_data, str) and b64_data:
                try:
                    decoded = base64.b64decode("".join(b64_data.split()), validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise _attach_audio_err_meta(
                        RuntimeError(f"火山 ICL 2.0 音频分片 Base64 解码失败：{exc}"),
                        request_id=req_id,
                        status_code=status_code,
                    ) from exc
                total_bytes += len(decoded)
                if total_bytes > _MAX_ICL_AUDIO_BYTES:
                    raise RuntimeError("火山 ICL 2.0 音频流超出 50MB 安全限制")
                audio_chunks.append(decoded)
            if isinstance(obj.get("usage"), dict):
                usage_obj.update(obj["usage"])
            return False

        req_timeout = httpx.Timeout(300.0, connect=20.0)
        async with self._borrow_http_client(timeout=req_timeout, follow_redirects=False) as client:
            use_stream = isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT) or (
                hasattr(client, "stream") and callable(client.stream)
            )
            if use_stream:
                try:
                    stream_ctx = (
                        client.stream(
                            "POST",
                            TTS_UNIDIRECTIONAL_URL,
                            headers=headers,
                            json=payload,
                            timeout=req_timeout,
                        )
                        if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT)
                        else client.stream(
                            "POST", TTS_UNIDIRECTIONAL_URL, headers=headers, json=payload
                        )
                    )
                    async with stream_ctx as resp:
                        req_id = _extract_http_request_id(resp)
                        if resp.status_code >= 400:
                            err_raw = (await resp.aread()).decode("utf-8", errors="replace")
                            err_code: Any = resp.status_code
                            err_msg = err_raw[:300]
                            try:
                                ej = json.loads(err_raw)
                                if isinstance(ej, dict):
                                    err_code = ej.get("code") or err_code
                                    err_msg = str(ej.get("message") or ej.get("error") or err_msg)
                            except ValueError:
                                pass
                            raise _attach_audio_err_meta(
                                _translate_volc_icl_error(
                                    err_code, err_msg, status_code=resp.status_code
                                ),
                                request_id=req_id,
                                status_code=resp.status_code,
                                code=err_code,
                            )
                        async for raw_line in resp.aiter_lines():
                            if _process_ndjson_line(raw_line, resp.status_code):
                                finished_ok = True
                                break
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"连接火山语音 ICL 2.0 接口失败：{exc}") from exc
            else:
                try:
                    resp = await client.post(
                        TTS_UNIDIRECTIONAL_URL, headers=headers, json=payload
                    )
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"连接火山语音 ICL 2.0 接口失败：{exc}") from exc
                req_id = _extract_http_request_id(resp)
                if resp.status_code >= 400:
                    err_raw = str(getattr(resp, "text", "") or "")
                    err_code = resp.status_code
                    err_msg = err_raw[:300]
                    try:
                        ej = resp.json()
                        if isinstance(ej, dict):
                            err_code = ej.get("code") or err_code
                            err_msg = str(ej.get("message") or ej.get("error") or err_msg)
                    except Exception:
                        pass
                    raise _attach_audio_err_meta(
                        _translate_volc_icl_error(
                            err_code, err_msg, status_code=resp.status_code
                        ),
                        request_id=req_id,
                        status_code=resp.status_code,
                        code=err_code,
                    )
                for raw_line in str(getattr(resp, "text", "") or "").splitlines():
                    if _process_ndjson_line(raw_line, resp.status_code):
                        finished_ok = True
                        break

        if not finished_ok:
            raise _attach_audio_err_meta(
                RuntimeError("火山语音 ICL 2.0 流式响应提前中断，未收到结束帧"),
                request_id=req_id,
            )

        audio_bytes = (
            _assemble_icl_wav_audio(audio_chunks, sample_rate)
            if audio_format == "wav"
            else b"".join(audio_chunks)
        )
        if not audio_bytes:
            raise _attach_audio_err_meta(
                RuntimeError("火山语音 ICL 2.0 合成完成但未返回任何音频数据"),
                request_id=req_id,
            )

        if "characters" not in usage_obj:
            usage_obj["characters"] = len(clean_text)

        if on_progress:
            await on_progress(85, "音频合成完成，正在转存至对象存储...")

        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=SEED_ICL_2_0_MODEL_ID,
            media_bytes=audio_bytes,
            mime_type=AUDIO_MIME_MAP.get(audio_format, "audio/wav"),
            vendor_request_id=req_id,
            metadata={
                "request_id": req_id,
                "speaker_id": speaker_id,
                "sample_rate": sample_rate,
                "format": audio_format,
                "usage": usage_obj,
            },
        )

    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        if is_seed_audio_1_5_model(req.model_id):
            return await self._generate_ark_audio_1_5(req, on_progress=on_progress)
        if is_seed_icl_2_0_model(req.model_id):
            return await self._generate_icl_2_0(req, on_progress=on_progress)

        headers = {
            "Content-Type": "application/json",
            **self._speech_auth_headers(is_asr=False),
        }
        payload = self.build_audio_create_payload(req)

        if on_progress:
            await on_progress(20, f"正在调用豆包音频生成 ({payload['model']})...")

        async with self._borrow_http_client(
            timeout=300.0, follow_redirects=False
        ) as client:
            if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT):
                resp = await client.post(
                    AUDIO_CREATE_URL, headers=headers, json=payload, timeout=300.0
                )
            else:
                resp = await client.post(AUDIO_CREATE_URL, headers=headers, json=payload)
            tts_req_id = _extract_http_request_id(resp)
            if resp.status_code >= 400:
                err_detail = ""
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict):
                        if not tts_req_id:
                            tts_req_id = _extract_http_request_id(resp, err_json)
                        err_detail = str(
                            err_json.get("message")
                            or err_json.get("error")
                            or err_json.get("detail")
                            or ""
                        ).strip()
                except ValueError:
                    err_detail = resp.text[:300].strip()
                if err_detail:
                    raise _attach_audio_err_meta(
                        RuntimeError(
                            f"Volcengine audio generation HTTP {resp.status_code}: {err_detail}"
                        ),
                        request_id=tts_req_id,
                        status_code=resp.status_code,
                    )
                try:
                    resp.raise_for_status()
                except Exception as status_exc:
                    _attach_audio_err_meta(
                        status_exc, request_id=tts_req_id, status_code=resp.status_code
                    )
                    raise
            try:
                body = resp.json()
            except ValueError as exc:
                raise _attach_audio_err_meta(
                    RuntimeError(
                        f"Volcengine audio generation returned invalid JSON (HTTP {resp.status_code})."
                    ),
                    request_id=tts_req_id,
                    status_code=resp.status_code,
                ) from exc
            if not isinstance(body, dict):
                raise _attach_audio_err_meta(
                    RuntimeError(
                        f"Volcengine audio generation returned non-object JSON payload (HTTP {resp.status_code})."
                    ),
                    request_id=tts_req_id,
                    status_code=resp.status_code,
                )

        tts_req_id = tts_req_id or _extract_http_request_id(resp, body)
        code = body.get("code")
        if code not in (None, 0):
            raise _attach_audio_err_meta(
                RuntimeError(
                    f"Volcengine audio generation failed (code={code}): {body.get('message')}"
                ),
                request_id=tts_req_id,
                status_code=resp.status_code,
                code=code,
            )

        raw_audio_b64 = body.get("audio") if body.get("audio") not in (None, "") else body.get("data")
        audio_bytes: bytes | None = None
        if raw_audio_b64 is not None and raw_audio_b64 != "":
            if not isinstance(raw_audio_b64, str):
                raise _attach_audio_err_meta(
                    RuntimeError("Volcengine audio generation returned non-string audio payload."),
                    request_id=tts_req_id,
                    status_code=resp.status_code,
                )
            try:
                audio_bytes = base64.b64decode("".join(raw_audio_b64.split()), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise _attach_audio_err_meta(
                    RuntimeError(f"Volcengine audio generation returned invalid base64 audio: {exc}"),
                    request_id=tts_req_id,
                    status_code=resp.status_code,
                ) from exc
        audio_url = None if audio_bytes else body.get("url")
        if not audio_bytes and not audio_url:
            raise _attach_audio_err_meta(
                RuntimeError("Volcengine audio generation succeeded without audio bytes or URL."),
                request_id=tts_req_id,
                status_code=resp.status_code,
            )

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
                "log_id": resp.headers.get("X-Tt-Logid") or tts_req_id,
                "request_id": tts_req_id,
            },
            vendor_request_id=tts_req_id,
        )

    async def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
        hotwords: list[str] | None = None,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        """Bidirectional streaming ASR over Volcengine SAUC v3 WebSocket."""
        headers = self._speech_auth_headers(is_asr=True)
        clean_fmt = (audio_format or "pcm").strip().lower()
        if clean_fmt not in ("pcm", "wav", "mp3", "ogg"):
            clean_fmt = "pcm"
        codec = "opus" if clean_fmt == "ogg" else "raw"

        req_cfg: dict[str, Any] = {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            "enable_nonstream": True,
            "force_to_speech_time": 1000,
        }
        if hotwords:
            clean_hw: list[str] = []
            seen_hw: set[str] = set()
            total_chars = 0
            for raw_w in hotwords:
                w = str(raw_w or "").strip()[:32].strip()
                if not w:
                    continue
                w_low = w.lower()
                if w_low in seen_hw:
                    continue
                if total_chars + len(w) > 200:
                    continue
                seen_hw.add(w_low)
                clean_hw.append(w)
                total_chars += len(w)
                if len(clean_hw) >= 25:
                    break
            if clean_hw:
                req_cfg["corpus"] = {
                    "context": json.dumps(
                        {"hotwords": [{"word": w} for w in clean_hw]},
                        ensure_ascii=False,
                    )
                }

        init_payload = {
            "user": {"uid": "lumen_canvas_user"},
            "audio": {
                "format": clean_fmt,
                "codec": codec,
                "rate": sample_rate,
                "bits": 16,
                "channel": 1,
            },
            "request": req_cfg,
        }

        async with websockets.connect(
            ASR_STREAMING_WS_URL,
            additional_headers=headers,
            open_timeout=10,
            close_timeout=5,
        ) as ws:
            ws_resp = getattr(ws, "response", None)
            ws_log_id = _extract_http_request_id(ws_resp) if ws_resp is not None else None
            seq = 1
            await ws.send(encode_sauc_full_request(seq, init_payload))
            seq += 1

            # Wait for initial handshake ack frame
            ack_raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            if isinstance(ack_raw, bytes):
                ack = decode_sauc_response(ack_raw)
                if ack["code"] != 0:
                    raise _attach_audio_err_meta(
                        RuntimeError(f"Volcengine ASR handshake failed: {ack}"),
                        request_id=ws_log_id,
                        code=ack["code"],
                    )

            sender_error: list[BaseException] = []

            async def _sender() -> None:
                nonlocal seq
                pending: bytes | None = None
                try:
                    async for chunk in audio_chunks:
                        if not chunk:
                            continue
                        if pending is not None:
                            await ws.send(encode_sauc_audio_frame(seq, pending, is_last=False))
                            seq += 1
                        pending = chunk
                    # Mark final audio packet with negative sequence flag
                    await ws.send(encode_sauc_audio_frame(seq, pending or b"", is_last=True))
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    sender_error.append(exc)
                    with contextlib.suppress(Exception):
                        await ws.close()
                    raise

            sender_task = asyncio.create_task(_sender())
            recv_task: asyncio.Task[Any] | None = None
            try:
                ws_iter = ws.__aiter__()
                while True:
                    if sender_task.done():
                        if not sender_task.cancelled():
                            s_exc = sender_task.exception()
                            if s_exc is not None:
                                raise s_exc
                        if sender_error:
                            raise sender_error[0]
                    recv_task = asyncio.create_task(ws_iter.__anext__())
                    wait_set = {recv_task, sender_task} if not sender_task.done() else {recv_task}
                    done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
                    if sender_task in done:
                        if not sender_task.cancelled():
                            s_exc = sender_task.exception()
                            if s_exc is not None:
                                recv_task.cancel()
                                with contextlib.suppress(Exception, asyncio.CancelledError):
                                    await recv_task
                                raise s_exc
                        if recv_task not in done:
                            try:
                                raw_msg = await recv_task
                            except StopAsyncIteration:
                                break
                        else:
                            try:
                                raw_msg = recv_task.result()
                            except StopAsyncIteration:
                                break
                    else:
                        try:
                            raw_msg = recv_task.result()
                        except StopAsyncIteration:
                            break
                    if not isinstance(raw_msg, bytes):
                        continue
                    parsed = decode_sauc_response(raw_msg)
                    if parsed["code"] != 0:
                        raise _attach_audio_err_meta(
                            RuntimeError(f"Volcengine ASR error: {parsed}"),
                            request_id=ws_log_id,
                            code=parsed["code"],
                        )
                    msg_body = parsed.get("payload_msg") or {}
                    raw_res = msg_body.get("result") if isinstance(msg_body, dict) else None
                    if isinstance(raw_res, list):
                        res: dict[str, Any] = next(
                            (it for it in raw_res if isinstance(it, dict)), {}
                        )
                    elif isinstance(raw_res, dict):
                        res = raw_res
                    else:
                        res = {}
                    text = str(res.get("text") or "")
                    utterances = (
                        res.get("utterances") if isinstance(res.get("utterances"), list) else []
                    )
                    additions = res.get("additions")
                    raw_add_log_id = additions.get("log_id") if isinstance(additions, dict) else None
                    clean_add_log_id = (
                        str(raw_add_log_id).strip()
                        if isinstance(raw_add_log_id, (str, int))
                        and not isinstance(raw_add_log_id, bool)
                        and str(raw_add_log_id).strip()
                        else None
                    )
                    log_id = clean_add_log_id or ws_log_id
                    if text or parsed["is_last_package"]:
                        yield ASRTranscriptChunk(
                            text=text,
                            is_final=bool(parsed["is_last_package"]),
                            utterances=utterances,
                            log_id=log_id,
                        )
                    if parsed["is_last_package"]:
                        break
                if sender_error:
                    raise sender_error[0]
            finally:
                if recv_task is not None and not recv_task.done():
                    recv_task.cancel()
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await recv_task
                elif recv_task is not None and not recv_task.cancelled():
                    with contextlib.suppress(BaseException):
                        recv_task.exception()
                sender_task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await sender_task
