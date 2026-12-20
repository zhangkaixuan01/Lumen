"""Alibaba Cloud Bailian (DashScope / Model Studio) Voice Cloning & TTS AudioProvider.

Supports two professional voice-cloning engines:
1. CosyVoice v3 (`cosyvoice-v3-flash` / `cosyvoice-v3-plus`, HTTP enroll + WebSocket TTS):
   - Enroll: `POST {base}/api/v1/services/audio/tts/customization` (`model="voice-enrollment"`, `action="create_voice"`)
   - Synthesize: `wss://{host}/api-ws/v1/inference` (`run-task` -> `continue-task` -> `finish-task`)
   - Delete: `POST {base}/api/v1/services/audio/tts/customization` (`action="delete_voice"`)
2. Qwen3-TTS-VC (`qwen3-tts-vc-realtime-2026-01-15`, HTTP enroll + Realtime WebSocket TTS):
   - Enroll: `POST {base}/api/v1/services/audio/tts/customization` (`model="qwen-voice-enrollment"`, `action="create"`)
   - Synthesize: `wss://{host}/api-ws/v1/realtime?model={eff_model}`
   - Delete: `POST {base}/api/v1/services/audio/tts/customization` (`action="delete"`)

Protocol separation guardrail:
Unlike HappyWan video (`providers/dashscope/video.py`) which forbids `dashscope.aliyuncs.com`,
audio voice cloning uses its own `resolve_dashscope_audio_base_url()` which defaults to
`https://dashscope.aliyuncs.com` when `dashscope_base_url` is unset while also allowing
workspace-specific `https://{WorkspaceId}.{region}.maas.aliyuncs.com` endpoints under a strict
SSRF allowlist.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import ipaddress
import json
import logging
import re
import struct
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx
import websockets

from app.core.config import Settings
from app.providers._async_utils import (
    _close_client_safely,
    _current_loop_id,
    retire_replaced_client,
)
from app.providers._async_utils import (
    _parse_bool as _parse_bool,
)
from app.providers._async_utils import (
    _raise_if_cancelled as _raise_if_cancelled,
)
from app.providers._async_utils import (
    _safe_progress as _safe_progress,
)
from app.providers._async_utils import (
    _sleep_with_cancel as _sleep_with_cancel,
)
from app.providers.base import (
    ASRTranscriptChunk,
    AudioGenerationRequest,
    AudioProvider,
    MediaGenerationResult,
    ProgressCallback,
)
from app.storage.base import (
    _is_public_http_url,
    create_ssrf_safe_async_client,
    is_safe_remote_http_url,
)

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_MAX_AUDIO_DOWNLOAD_BYTES = 50 * 1024 * 1024

DEFAULT_DASHSCOPE_REGION = "cn-beijing"
DEFAULT_DASHSCOPE_AUDIO_BASE_URL = "https://dashscope.aliyuncs.com"

QWEN_TTS_VC_MODEL_ID = "qwen3-tts-vc-realtime-2026-01-15"
LEGACY_QWEN_TTS_VC_MODEL_ID = "qwen3-tts-vc-2026-01-22"
COSYVOICE_V3_PLUS_MODEL_ID = "cosyvoice-v3-plus"
COSYVOICE_V3_FLASH_MODEL_ID = "cosyvoice-v3-flash"

DASHSCOPE_VOICE_CLONE_MODELS: tuple[str, ...] = (
    COSYVOICE_V3_FLASH_MODEL_ID,
    COSYVOICE_V3_PLUS_MODEL_ID,
    QWEN_TTS_VC_MODEL_ID,
)

DASHSCOPE_CUSTOMIZATION_PATH = "/api/v1/services/audio/tts/customization"
DASHSCOPE_MULTIMODAL_GEN_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
DASHSCOPE_WS_INFERENCE_PATH = "/api-ws/v1/inference"
DASHSCOPE_WS_REALTIME_PATH = "/api-ws/v1/realtime"

_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,127}$")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?$")
_ALLOWED_GENERIC_AUDIO_HOSTS = frozenset(
    {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com",
    }
)
_COSYVOICE_SAMPLE_RATES = frozenset({8000, 16000, 22050, 24000, 44100, 48000})
_AUDIO_MIME_BY_FMT: dict[str, str] = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "pcm": "audio/pcm",
}


def _assert_safe_audio_host(hostname: str) -> None:
    host_low = (hostname or "").strip().lower().rstrip(".")
    if not host_low or host_low in ("localhost", "localhost.localdomain"):
        raise ValueError("阿里云百炼音频域名不能指向本机地址")
    try:
        ip = ipaddress.ip_address(host_low)
    except ValueError:
        return
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ValueError("阿里云百炼音频域名不能指向内网或保留 IP 地址")


def _assert_official_dashscope_audio_host(hostname: str) -> str:
    host_low = (hostname or "").strip().lower().rstrip(".")
    _assert_safe_audio_host(host_low)
    if host_low in _ALLOWED_GENERIC_AUDIO_HOSTS:
        return host_low
    labels = host_low.split(".")
    if (
        host_low.endswith(".maas.aliyuncs.com")
        and len(labels) >= 5
        and all(_HOST_LABEL_RE.fullmatch(lbl) for lbl in labels)
    ):
        return host_low
    raise ValueError(
        "阿里云百炼音频接口仅允许官方域名 dashscope.aliyuncs.com "
        "或百炼业务空间专属域名（*.maas.aliyuncs.com）"
    )


def resolve_dashscope_audio_base_url(
    endpoint: str | None,
    *,
    default_region: str = DEFAULT_DASHSCOPE_REGION,
) -> str:
    """Resolve DashScope audio base URL with strict SSRF allowlist.

    - Empty/None -> `https://dashscope.aliyuncs.com` (zero-friction Qwen3-TTS-VC default).
    - Official generic hosts (`dashscope.aliyuncs.com`, `dashscope-intl.aliyuncs.com`,
      `dashscope-us.aliyuncs.com`) -> allowed.
    - Bailian workspace ID (`llm-xxxx`) -> `https://{ws}.{region}.maas.aliyuncs.com`.
    - Workspace MaaS host/URL (`https://{ws}.{region}.maas.aliyuncs.com`) -> allowed.
    - Any other host, private IP, non-https scheme, or custom port -> raises `ValueError`.
    """
    raw = str(endpoint or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_DASHSCOPE_AUDIO_BASE_URL

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.hostname:
            raise ValueError("阿里云百炼音频域名格式无效")
        host_low = _assert_official_dashscope_audio_host(parsed.hostname)
        if parsed.scheme != "https":
            raise ValueError("阿里云百炼音频域名仅支持 https:// 协议")
        if parsed.port is not None and parsed.port != 443:
            raise ValueError("阿里云百炼音频域名不支持自定义端口")
        return f"https://{host_low}"

    if "." in raw or "/" in raw:
        parsed = urlparse(f"https://{raw.lstrip('/')}")
        if not parsed.hostname or "." not in parsed.hostname:
            raise ValueError("阿里云百炼音频域名格式无效")
        host_low = _assert_official_dashscope_audio_host(parsed.hostname)
        if parsed.port is not None and parsed.port != 443:
            raise ValueError("阿里云百炼音频域名不支持自定义端口")
        return f"https://{host_low}"

    if not _WORKSPACE_ID_RE.fullmatch(raw):
        raise ValueError(
            "阿里云百炼业务空间 ID 格式无效（留空默认使用 dashscope.aliyuncs.com，"
            "或填写 llm-xxxxxxxxxxxx / https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
        )
    region = (default_region or DEFAULT_DASHSCOPE_REGION).strip().lower()
    return f"https://{raw}.{region}.maas.aliyuncs.com"


def _strip_dashscope_model_bare(model_id: str | None) -> tuple[str, str]:
    raw = (model_id or "").strip().lower()
    if not raw:
        return "", ""
    if ":" in raw:
        prov, bare = raw.split(":", 1)
        return prov.strip(), bare.strip()
    return "", raw


def is_qwen_tts_vc_model(model_id: str | None) -> bool:
    prov, bare = _strip_dashscope_model_bare(model_id)
    if prov and prov not in ("dashscope", "bailian"):
        return False
    if not bare:
        return False
    norm = re.sub(r"[\s_]+", "-", bare)
    return (
        norm.startswith("qwen3-tts-vc")
        or norm.startswith("qwen-tts-vc")
        or norm in ("qwen3-tts", "qwen-vc", "qwen-voice-enrollment")
    )


def is_cosyvoice_model(model_id: str | None) -> bool:
    prov, bare = _strip_dashscope_model_bare(model_id)
    if prov and prov not in ("dashscope", "bailian"):
        return False
    if not bare:
        return False
    norm = re.sub(r"[\s_]+", "-", bare)
    return norm.startswith("cosyvoice")


def is_dashscope_voice_clone_model(model_id: str | None) -> bool:
    return is_qwen_tts_vc_model(model_id) or is_cosyvoice_model(model_id)


def normalize_dashscope_audio_model_id(model_id: str | None) -> str:
    _, bare = _strip_dashscope_model_bare(model_id)
    if not bare:
        return COSYVOICE_V3_FLASH_MODEL_ID
    norm = re.sub(r"[\s_]+", "-", bare)
    if is_qwen_tts_vc_model(norm):
        if norm in (
            LEGACY_QWEN_TTS_VC_MODEL_ID,
            "qwen3-tts-vc",
            "qwen3-tts-vc-realtime",
            "qwen-tts-vc",
            "qwen3-tts",
            "qwen-vc",
        ):
            return QWEN_TTS_VC_MODEL_ID
        if re.fullmatch(r"qwen3-tts-vc-realtime-\d{4}-\d{2}-\d{2}", norm):
            return norm
        return QWEN_TTS_VC_MODEL_ID
    if is_cosyvoice_model(norm):
        if "flash" in norm:
            return COSYVOICE_V3_FLASH_MODEL_ID
        return COSYVOICE_V3_PLUS_MODEL_ID
    return bare


def _sanitize_qwen_preferred_name(raw_name: str | None) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "", str(raw_name or ""))
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"v_{cleaned}" if cleaned else f"lumen_{uuid.uuid4().hex[:6]}"
    return cleaned[:16]


def _sanitize_cosyvoice_prefix(raw_prefix: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9]", "", str(raw_prefix or "").lower())
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"v{cleaned}" if cleaned else f"lm{uuid.uuid4().hex[:6]}"
    return cleaned[:10]


def _extract_dashscope_audio_request_id(body: Any, resp: Any = None) -> str | None:
    if isinstance(body, dict):
        raw = body.get("request_id")
        if isinstance(raw, (str, int)) and not isinstance(raw, bool) and str(raw).strip():
            return str(raw).strip()
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        h = headers.get("x-request-id") or headers.get("X-Request-Id")
        if isinstance(h, str) and h.strip():
            return h.strip()
    return None


def _attach_err_meta(
    err: Exception,
    *,
    request_id: str | None = None,
    status_code: int | None = None,
    code: str | None = None,
) -> Exception:
    try:
        if request_id and not getattr(err, "vendor_request_id", None):
            err.vendor_request_id = request_id  # type: ignore[attr-defined]
        if status_code is not None and getattr(err, "status_code", None) is None:
            err.status_code = status_code  # type: ignore[attr-defined]
        if code and not getattr(err, "code", None):
            err.code = code  # type: ignore[attr-defined]
    except Exception:
        pass
    return err


def _estimate_dashscope_tts_characters(text: str) -> int:
    """Estimate DashScope TTS billed characters (1 non-ASCII/CJK char = 2, 1 ASCII char = 1)."""
    return sum(2 if ord(c) > 127 else 1 for c in text)


def _safe_positive_usage_chars(usage: dict[str, Any]) -> int:
    raw = usage.get("characters")
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        val = int(raw)
        return val if val > 0 else 0
    except (TypeError, ValueError):
        return 0


def translate_dashscope_audio_error(
    status_code: int | None,
    body: Any,
    *,
    model_id: str = QWEN_TTS_VC_MODEL_ID,
) -> RuntimeError:
    code = ""
    message = ""
    if isinstance(body, dict):
        err_obj = body.get("error") if isinstance(body.get("error"), dict) else {}
        output = body.get("output") if isinstance(body.get("output"), dict) else {}
        header = body.get("header") if isinstance(body.get("header"), dict) else {}
        code = str(
            body.get("code")
            or err_obj.get("code")
            or output.get("code")
            or header.get("error_code")
            or err_obj.get("type")
            or ""
        ).strip()
        message = str(
            body.get("message")
            or err_obj.get("message")
            or output.get("message")
            or header.get("error_message")
            or ""
        ).strip()
    elif isinstance(body, str):
        message = body.strip()[:300]

    code_low = code.lower()
    msg_low = message.lower()
    suffix = (
        f"（{code}: {message}）"
        if (code and message)
        else (f"（{message or code}）" if (message or code) else "")
    )

    if status_code == 401 or "invalidapikey" in code_low or "unauthorized" in code_low:
        return RuntimeError(
            "阿里云百炼 API Key 无效或已过期，请在「个人设置 → 模型服务」核对你的百炼 API Key"
            f"{suffix}"
        )
    if status_code == 402 or "arrearage" in code_low or "quota" in code_low or "insufficient" in msg_low:
        return RuntimeError(f"阿里云百炼账户余额不足或音色/调用配额已达上限{suffix}")
    if "datainspection" in code_low or "inappropriate" in msg_low or "sensitive" in msg_low:
        return RuntimeError(f"文本或参考音频未通过阿里云内容安全审核，请调整后重试{suffix}")
    if "voice" in msg_low and ("not found" in msg_low or "invalid" in msg_low or "exist" in msg_low):
        return RuntimeError(f"百炼复刻音色无效或已被删除，请重新复刻参考音频后再试{suffix}")
    if "accessdenied" in code_low or "modelnotfound" in code_low or status_code == 403:
        return RuntimeError(
            f"当前百炼账号暂未开通 {model_id} 或无调用权限，请在阿里云百炼控制台确认模型权限{suffix}"
        )
    if status_code == 429 or "throttl" in code_low or "rate" in msg_low:
        return RuntimeError(f"阿里云百炼 {model_id} 调用频率受限，请稍后重试{suffix}")
    if status_code is not None:
        return RuntimeError(f"阿里云百炼 {model_id} 调用失败（HTTP {status_code}）{suffix}")
    return RuntimeError(f"阿里云百炼 {model_id} 执行失败{suffix}")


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


def _assemble_streaming_wav_chunks(chunks: list[bytes]) -> bytes:
    """Join streaming WAV chunks, stripping duplicate RIFF headers and patching RIFF/data sizes in-place."""
    if not chunks:
        return b""
    cleaned: list[bytes] = []
    stripped_duplicate_headers = False
    for chunk in chunks:
        if not chunk:
            continue
        if (
            bool(cleaned)
            and len(chunk) >= 44
            and chunk[:4] == b"RIFF"
            and chunk[8:12] == b"WAVE"
        ):
            stripped_duplicate_headers = True
            data_info = _find_wav_data_chunk(chunk)
            if data_info is not None and data_info[0] + 8 <= len(chunk):
                chunk = chunk[data_info[0] + 8 :]
            else:
                chunk = chunk[44:]
        if chunk:
            cleaned.append(chunk)
    audio_bytes = b"".join(cleaned)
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


def _wrap_pcm16le_mono_wav(pcm_bytes: bytes, sample_rate: int = 24000) -> bytes:
    """Wrap raw 16-bit signed little-endian mono PCM bytes into a standard 44-byte RIFF/WAVE container."""
    if len(pcm_bytes) >= 12 and pcm_bytes[:4] == b"RIFF" and pcm_bytes[8:12] == b"WAVE":
        return _assemble_streaming_wav_chunks([pcm_bytes])
    return (
        struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            36 + len(pcm_bytes),
            b"WAVE",
            b"fmt ",
            16,
            1,
            1,
            sample_rate,
            sample_rate * 2,
            2,
            16,
            b"data",
            len(pcm_bytes),
        )
        + pcm_bytes
    )


async def probe_dashscope_audio_connection(api_key: str) -> tuple[bool, str]:
    """Lightweight key-only connectivity probe via `voice-enrollment` `list_voice` (`page_size=1`)."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return False, "请先填写阿里云百炼 API Key"
    if not clean_key.isascii() or any(ch in clean_key for ch in ("\r", "\n")):
        return False, "阿里云百炼 API Key 无效（仅支持 ASCII 字符，请勿包含中文或换行）"
    base_url = resolve_dashscope_audio_base_url(None)
    probe_url = f"{base_url}{DASHSCOPE_CUSTOMIZATION_PATH}"
    payload = {
        "model": "voice-enrollment",
        "input": {"action": "list_voice", "page_index": 0, "page_size": 1},
    }
    try:
        async with httpx.AsyncClient(timeout=12.0, trust_env=False) as client:
            res = await client.post(
                probe_url,
                headers={
                    "Authorization": f"Bearer {clean_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        return False, f"无法连接到阿里云百炼语音接口（{base_url}）：{exc}"

    try:
        body: Any = res.json()
    except ValueError:
        body = res.text

    code = str(body.get("code") or "").strip() if isinstance(body, dict) else ""
    msg = str(body.get("message") or "").strip() if isinstance(body, dict) else ""
    code_low = code.lower()

    if res.status_code in (401, 403) or "invalidapikey" in code_low or "unauthorized" in code_low:
        return (
            False,
            "阿里云百炼 API Key 无效或无权访问声音复刻接口"
            f"（{code or f'HTTP {res.status_code}'}{f': {msg}' if msg else ''}）",
        )

    if 200 <= res.status_code < 300 and not code:
        return True, "百炼 API Key 连通正常（声音复刻可用；如需 HappyWan 视频需再配置专属部署 URL）"

    return (
        False,
        f"百炼语音接口返回异常（HTTP {res.status_code}）：{code or msg or '请核对 API Key 权限'}",
    )


class DashScopeAudioProvider(AudioProvider):
    """Alibaba Cloud Bailian voice cloning & speech synthesis provider (Qwen3-TTS-VC + CosyVoice v3)."""

    provider_name = "dashscope"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop_id: int | None = None
        self._download_client: httpx.AsyncClient | None = None
        self._download_client_loop_id: int | None = None

    _current_loop_id = staticmethod(_current_loop_id)

    @contextlib.asynccontextmanager
    async def _borrow_http_client(
        self,
        *,
        timeout: float | httpx.Timeout = 120.0,
    ) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as temp_client:
                yield temp_client
            return
        loop_id = _current_loop_id()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or (
                self._http_client_loop_id is not None
                and loop_id is not None
                and self._http_client_loop_id != loop_id
            )
        ):
            old_cli, old_loop_id = self._http_client, self._http_client_loop_id
            self._http_client = _ORIG_HTTPX_ASYNC_CLIENT(
                timeout=httpx.Timeout(120.0, connect=20.0),
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=12,
                    keepalive_expiry=30.0,
                ),
            )
            self._http_client_loop_id = loop_id
            retire_replaced_client(old_cli, owner_loop_id=old_loop_id)
        yield self._http_client

    @contextlib.asynccontextmanager
    async def _borrow_download_client(self) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with create_ssrf_safe_async_client(
                timeout=60.0,
                follow_redirects=False,
                allow_configured_storage=False,
            ) as temp_client:
                yield temp_client
            return
        loop_id = _current_loop_id()
        if (
            self._download_client is None
            or self._download_client.is_closed
            or (
                self._download_client_loop_id is not None
                and loop_id is not None
                and self._download_client_loop_id != loop_id
            )
        ):
            old_dl, old_dl_loop_id = self._download_client, self._download_client_loop_id
            self._download_client = create_ssrf_safe_async_client(
                timeout=60.0,
                follow_redirects=False,
                allow_configured_storage=False,
                limits=httpx.Limits(
                    max_connections=16,
                    max_keepalive_connections=8,
                    keepalive_expiry=30.0,
                ),
            )
            self._download_client_loop_id = loop_id
            retire_replaced_client(old_dl, owner_loop_id=old_dl_loop_id)
        yield self._download_client

    async def aclose(self) -> None:
        main_cli, dl_cli = self._http_client, self._download_client
        self._http_client = None
        self._http_client_loop_id = None
        self._download_client = None
        self._download_client_loop_id = None
        await _close_client_safely(main_cli, dl_cli)

    def _resolve_credentials(self) -> tuple[str, str]:
        api_key = (self.settings.dashscope_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中配置你的百炼 API Key"
            )
        base_url = resolve_dashscope_audio_base_url(self.settings.dashscope_base_url)
        return api_key, base_url

    async def _download_remote_audio_safely(self, audio_url: str) -> tuple[bytes, str]:
        """Download temporary DashScope audio URL with strict SSRF & size guards."""
        current_url = (audio_url or "").strip()
        is_mocked_http = httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT
        async with self._borrow_download_client() as dl_client:
            is_mocked = is_mocked_http or not isinstance(dl_client, _ORIG_HTTPX_ASYNC_CLIENT)
            for _hop in range(5):
                if not await is_safe_remote_http_url(
                    current_url, allow_unresolvable_mock=is_mocked
                ):
                    raise RuntimeError(f"百炼返回了不安全的音频下载地址，已拦截：{current_url[:120]}")
                if isinstance(dl_client, _ORIG_HTTPX_ASYNC_CLIENT):
                    async with dl_client.stream(
                        "GET", current_url, timeout=60.0, follow_redirects=False
                    ) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = (resp.headers.get("location") or "").strip()
                            if not loc or _hop == 4:
                                raise RuntimeError("下载百炼合成音频时重定向次数过多或缺少目标地址")
                            current_url = urljoin(current_url, loc)
                            continue
                        if not (200 <= resp.status_code < 300):
                            raise RuntimeError(f"下载百炼合成音频失败（HTTP {resp.status_code}）")
                        clen_raw = resp.headers.get("content-length")
                        if clen_raw and clen_raw.isdigit() and int(clen_raw) > _MAX_AUDIO_DOWNLOAD_BYTES:
                            raise RuntimeError("百炼合成音频文件体积超出 50MB 安全限制")
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            total += len(chunk)
                            if total > _MAX_AUDIO_DOWNLOAD_BYTES:
                                raise RuntimeError("百炼合成音频流超出 50MB 安全限制")
                            chunks.append(chunk)
                        ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                        mime = ct if ct.startswith("audio/") else "audio/wav"
                        return b"".join(chunks), mime
                else:
                    resp = await dl_client.get(
                        current_url, timeout=60.0, follow_redirects=False
                    )
                    resp_headers = getattr(resp, "headers", None) or {}
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = str(resp_headers.get("location") or "").strip()
                        if not loc or _hop == 4:
                            raise RuntimeError("下载百炼合成音频时重定向次数过多或缺少目标地址")
                        current_url = urljoin(current_url, loc)
                        continue
                    if not (200 <= resp.status_code < 300):
                        raise RuntimeError(f"下载百炼合成音频失败（HTTP {resp.status_code}）")
                    raw_bytes = getattr(resp, "content", None)
                    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
                        raise RuntimeError("下载百炼合成音频返回了空内容")
                    if len(raw_bytes) > _MAX_AUDIO_DOWNLOAD_BYTES:
                        raise RuntimeError("百炼合成音频文件体积超出 50MB 安全限制")
                    ct = str(resp_headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    mime = ct if ct.startswith("audio/") else "audio/wav"
                    return bytes(raw_bytes), mime
        raise RuntimeError("下载百炼合成音频失败：重定向超限")

    async def enroll_qwen_voice(
        self,
        wav_bytes: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        """Enroll a voice clone via HTTP POST `qwen-voice-enrollment` (`action="create"`)."""
        if not wav_bytes:
            raise ValueError("参考音频内容为空，无法注册 Qwen3-TTS-VC 音色")
        api_key, base_url = self._resolve_credentials()
        eff_target = normalize_dashscope_audio_model_id(target_model)
        safe_name = _sanitize_qwen_preferred_name(preferred_name)
        b64_wav = base64.b64encode(wav_bytes).decode("ascii")
        data_uri = f"data:audio/wav;base64,{b64_wav}"

        url = f"{base_url}{DASHSCOPE_CUSTOMIZATION_PATH}"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "model": "qwen-voice-enrollment",
            "input": {
                "action": "create",
                "target_model": eff_target,
                "preferred_name": safe_name,
                "audio": {"data": data_uri},
            },
        }

        async with self._borrow_http_client(timeout=120.0) as client:
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接阿里云百炼声音复刻接口失败（{base_url}）：{exc}") from exc

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            req_id = _extract_dashscope_audio_request_id(body, resp)
            if resp.status_code >= 400 or (isinstance(body, dict) and body.get("code")):
                err = translate_dashscope_audio_error(
                    resp.status_code, body, model_id="qwen-voice-enrollment"
                )
                raise _attach_err_meta(
                    err,
                    request_id=req_id,
                    status_code=resp.status_code,
                    code=str(body.get("code") or "") if isinstance(body, dict) else None,
                )

            output = body.get("output") if isinstance(body, dict) and isinstance(body.get("output"), dict) else {}
            voice_id = str(output.get("voice") or output.get("voice_id") or "").strip()
            if not voice_id:
                err = RuntimeError("阿里云百炼 Qwen3-TTS-VC 音色注册成功但未返回 voice ID")
                raise _attach_err_meta(err, request_id=req_id, status_code=resp.status_code)

            return {
                "voice_id": voice_id,
                "request_id": req_id,
                "target_model": eff_target,
                "preferred_name": safe_name,
                "raw": body,
            }

    async def synthesize_qwen_tts_vc(
        self,
        text: str,
        voice_id: str,
        *,
        model_id: str = QWEN_TTS_VC_MODEL_ID,
        language_type: str = "Chinese",
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        """Synthesize speech using an enrolled Qwen3-TTS-VC voice over DashScope Realtime WebSocket."""
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("语音合成文本不能为空")
        if not any(ch.isalnum() for ch in clean_text):
            raise ValueError("语音合成文本需包含有效可发音文字")
        clean_voice = (voice_id or "").strip()
        if not clean_voice:
            raise ValueError("Qwen3-TTS-VC 合成需要提供已注册的复刻音色 ID")
        capped_text = clean_text[:5000]

        api_key, base_url = self._resolve_credentials()
        eff_model = normalize_dashscope_audio_model_id(model_id)
        host = urlparse(base_url).hostname or "dashscope.aliyuncs.com"
        ws_url = f"wss://{host}{DASHSCOPE_WS_REALTIME_PATH}?model={quote(eff_model, safe='-._~')}"
        eff_lang = (language_type or "Chinese").strip() or "Chinese"

        if on_progress:
            await on_progress(25, f"正在建立阿里云百炼 {eff_model} Realtime WebSocket 连接...")

        pcm_chunks: list[bytes] = []
        total_bytes = 0
        usage_obj: dict[str, Any] = {}
        session_id = ""
        last_event_id = ""
        saw_response_done = False

        def _append_pcm(chunk_b: bytes) -> None:
            nonlocal total_bytes
            if not chunk_b:
                return
            total_bytes += len(chunk_b)
            if total_bytes > _MAX_AUDIO_DOWNLOAD_BYTES:
                raise RuntimeError("百炼 Qwen3-TTS-VC 音频流超出 50MB 限制")
            pcm_chunks.append(chunk_b)

        def _append_b64_delta(raw_delta: Any, req_id_hint: str | None) -> None:
            b64_s = "".join(str(raw_delta or "").split())
            if not b64_s:
                return
            try:
                decoded = base64.b64decode(b64_s, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise _attach_err_meta(
                    RuntimeError(f"百炼 Qwen3-TTS-VC 返回了无效的 Base64 音频：{exc}"),
                    request_id=req_id_hint,
                ) from exc
            _append_pcm(decoded)

        def _raise_ws_error(ev: dict[str, Any]) -> None:
            ev_err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            err_code = (
                str(ev.get("code") or ev_err.get("code") or ev_err.get("type") or "").strip()
                or None
            )
            ev_req_id = (
                str(
                    ev.get("request_id")
                    or session_id
                    or ev.get("event_id")
                    or last_event_id
                    or ""
                ).strip()
                or None
            )
            raise _attach_err_meta(
                translate_dashscope_audio_error(None, ev, model_id=eff_model),
                request_id=ev_req_id,
                code=err_code,
            )

        try:
            async with websockets.connect(
                ws_url,
                additional_headers={"Authorization": f"Bearer {api_key}"},
                open_timeout=15,
                close_timeout=5,
                max_size=16 * 1024 * 1024,
            ) as ws:
                handshake_deadline = time.monotonic() + 45.0

                # 1. Wait for session.created
                created = False
                while not created:
                    rem = handshake_deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("等待阿里云百炼 Qwen3-TTS-VC session.created 超时")
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=min(30.0, rem))
                    if isinstance(raw_msg, (bytes, bytearray)):
                        _append_pcm(bytes(raw_msg))
                        continue
                    try:
                        ev = json.loads(raw_msg)
                    except (ValueError, TypeError) as exc:
                        raise RuntimeError(
                            f"阿里云百炼 {eff_model} 返回了无法解析的控制帧：{str(raw_msg)[:120]}"
                        ) from exc
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("event_id"):
                        last_event_id = str(ev["event_id"]).strip()
                    ev_type = str(ev.get("type") or "").strip()
                    if ev_type == "error" or isinstance(ev.get("error"), dict) or ev.get("code"):
                        _raise_ws_error(ev)
                    if ev_type == "session.created":
                        sess_obj = ev.get("session") if isinstance(ev.get("session"), dict) else {}
                        session_id = str(sess_obj.get("id") or ev.get("event_id") or "").strip()
                        created = True

                # 2. Configure commit-mode voice session (24kHz PCM) and wait for session.updated
                await ws.send(
                    json.dumps(
                        {
                            "event_id": uuid.uuid4().hex,
                            "type": "session.update",
                            "session": {
                                "mode": "commit",
                                "voice": clean_voice,
                                "language_type": eff_lang,
                                "response_format": "pcm",
                                "sample_rate": 24000,
                            },
                        },
                        ensure_ascii=False,
                    )
                )

                updated = False
                while not updated:
                    rem = handshake_deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("等待阿里云百炼 Qwen3-TTS-VC session.updated 超时")
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=min(30.0, rem))
                    if isinstance(raw_msg, (bytes, bytearray)):
                        _append_pcm(bytes(raw_msg))
                        continue
                    try:
                        ev = json.loads(raw_msg)
                    except (ValueError, TypeError) as exc:
                        raise _attach_err_meta(
                            RuntimeError(
                                f"阿里云百炼 {eff_model} 返回了无法解析的控制帧：{str(raw_msg)[:120]}"
                            ),
                            request_id=session_id or last_event_id or None,
                        ) from exc
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("event_id"):
                        last_event_id = str(ev["event_id"]).strip()
                    ev_type = str(ev.get("type") or "").strip()
                    if ev_type == "error" or isinstance(ev.get("error"), dict) or ev.get("code"):
                        _raise_ws_error(ev)
                    if ev_type in ("response.audio.delta", "audio.delta"):
                        _append_b64_delta(
                            ev.get("delta") or ev.get("audio") or "",
                            session_id or last_event_id or None,
                        )
                    elif ev_type == "session.updated":
                        sess_obj = ev.get("session") if isinstance(ev.get("session"), dict) else {}
                        if not session_id and sess_obj.get("id"):
                            session_id = str(sess_obj["id"]).strip()
                        updated = True

                if on_progress:
                    await on_progress(50, f"百炼 {eff_model} 正在流式合成复刻人声...")

                # 3. Stream text in 500-char chunks, commit, and finish session
                chunk_size = 500
                for idx in range(0, len(capped_text), chunk_size):
                    piece = capped_text[idx : idx + chunk_size]
                    await ws.send(
                        json.dumps(
                            {
                                "event_id": uuid.uuid4().hex,
                                "type": "input_text_buffer.append",
                                "text": piece,
                            },
                            ensure_ascii=False,
                        )
                    )
                await ws.send(
                    json.dumps(
                        {"event_id": uuid.uuid4().hex, "type": "input_text_buffer.commit"},
                        ensure_ascii=False,
                    )
                )
                await ws.send(
                    json.dumps(
                        {"event_id": uuid.uuid4().hex, "type": "session.finish"},
                        ensure_ascii=False,
                    )
                )

                # 4. Receive audio deltas until session.finished (or clean close after response.done)
                deadline = time.monotonic() + 180.0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("阿里云百炼 Qwen3-TTS-VC 接收音频流超时")
                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except websockets.exceptions.ConnectionClosedOK:
                        if saw_response_done and pcm_chunks:
                            break
                        raise
                    except websockets.exceptions.ConnectionClosed as closed_exc:
                        if (
                            getattr(closed_exc, "code", None) == 1000
                            and saw_response_done
                            and pcm_chunks
                        ):
                            break
                        raise
                    if isinstance(raw_msg, (bytes, bytearray)):
                        _append_pcm(bytes(raw_msg))
                        continue
                    try:
                        ev = json.loads(raw_msg)
                    except (ValueError, TypeError) as exc:
                        raise _attach_err_meta(
                            RuntimeError(
                                f"阿里云百炼 {eff_model} 返回了无法解析的控制帧：{str(raw_msg)[:120]}"
                            ),
                            request_id=session_id or last_event_id or None,
                        ) from exc
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("event_id"):
                        last_event_id = str(ev["event_id"]).strip()
                    ev_type = str(ev.get("type") or "").strip()
                    if ev_type == "error" or isinstance(ev.get("error"), dict) or ev.get("code"):
                        _raise_ws_error(ev)
                    if ev_type in ("response.audio.delta", "audio.delta"):
                        _append_b64_delta(
                            ev.get("delta") or ev.get("audio") or "",
                            session_id or last_event_id or None,
                        )
                    elif ev_type == "response.done":
                        resp_obj = (
                            ev.get("response") if isinstance(ev.get("response"), dict) else {}
                        )
                        resp_status = str(resp_obj.get("status") or "").strip().lower()
                        st_details = (
                            resp_obj.get("status_details")
                            if isinstance(resp_obj.get("status_details"), dict)
                            else {}
                        )
                        if (
                            resp_status in ("failed", "cancelled", "incomplete")
                            or isinstance(st_details.get("error"), dict)
                            or isinstance(resp_obj.get("error"), dict)
                        ):
                            _raise_ws_error(
                                {
                                    "error": st_details.get("error")
                                    or resp_obj.get("error")
                                    or {
                                        "code": resp_status or "ResponseFailed",
                                        "message": f"Realtime response status={resp_status}",
                                    },
                                    "event_id": ev.get("event_id"),
                                }
                            )
                        saw_response_done = True
                        cand_usage = (
                            resp_obj.get("usage")
                            if isinstance(resp_obj.get("usage"), dict)
                            else (ev.get("usage") if isinstance(ev.get("usage"), dict) else None)
                        )
                        if isinstance(cand_usage, dict):
                            usage_obj = dict(cand_usage)
                    elif ev_type == "session.finished":
                        if not usage_obj and isinstance(ev.get("usage"), dict):
                            usage_obj = dict(ev["usage"])
                        break
        except TimeoutError as exc:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} WebSocket 语音合成超时"),
                request_id=session_id or last_event_id or None,
            ) from exc
        except RuntimeError:
            raise
        except Exception as exc:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} WebSocket 连接或合成失败：{exc}"),
                request_id=session_id or last_event_id or None,
            ) from exc

        req_id = session_id or last_event_id or None
        raw_pcm = b"".join(pcm_chunks)
        if not raw_pcm:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} 合成结束但未返回任何音频帧"),
                request_id=req_id,
            )
        audio_bytes = _wrap_pcm16le_mono_wav(raw_pcm, sample_rate=24000)
        if not audio_bytes or len(audio_bytes) <= 44:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} 合成结束但未返回有效音频数据"),
                request_id=req_id,
            )

        if _safe_positive_usage_chars(usage_obj) <= 0:
            usage_obj = {
                **usage_obj,
                "characters": _estimate_dashscope_tts_characters(capped_text),
            }

        if on_progress:
            await on_progress(85, "音频合成完成，正在转存至对象存储...")

        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=eff_model,
            media_bytes=audio_bytes,
            mime_type="audio/wav",
            vendor_task_id=req_id,
            vendor_request_id=req_id,
            metadata={
                "request_id": req_id,
                "voice_id": clean_voice,
                "sample_rate": 24000,
                "format": "wav",
                "usage": usage_obj,
            },
        )

    async def enroll_cosyvoice(
        self,
        wav_bytes: bytes | None,
        prefix: str,
        *,
        target_model: str = COSYVOICE_V3_PLUS_MODEL_ID,
        audio_url: str | None = None,
        poll_interval_seconds: float = 1.5,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Enroll a CosyVoice v3 voice clone via HTTP POST `voice-enrollment` (`action="create_voice"`)."""
        api_key, base_url = self._resolve_credentials()
        eff_target = normalize_dashscope_audio_model_id(target_model)
        safe_prefix = _sanitize_cosyvoice_prefix(prefix)

        clean_audio_url = (audio_url or "").strip()
        input_obj: dict[str, Any] = {
            "action": "create_voice",
            "target_model": eff_target,
            "prefix": safe_prefix,
        }
        if clean_audio_url and _is_public_http_url(clean_audio_url):
            input_obj["url"] = clean_audio_url
        elif wav_bytes:
            b64_wav = base64.b64encode(wav_bytes).decode("ascii")
            input_obj["audio"] = f"data:audio/wav;base64,{b64_wav}"
        else:
            raise ValueError("CosyVoice v3 音色注册需要提供参考音频字节数据或公网 HTTP(S) 音频地址")

        url = f"{base_url}{DASHSCOPE_CUSTOMIZATION_PATH}"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "model": "voice-enrollment",
            "input": input_obj,
        }

        async with self._borrow_http_client(timeout=120.0) as client:
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接阿里云百炼 CosyVoice 注册接口失败（{base_url}）：{exc}") from exc

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            req_id = _extract_dashscope_audio_request_id(body, resp)
            if resp.status_code >= 400 or (isinstance(body, dict) and body.get("code")):
                err = translate_dashscope_audio_error(
                    resp.status_code, body, model_id="voice-enrollment"
                )
                raise _attach_err_meta(
                    err,
                    request_id=req_id,
                    status_code=resp.status_code,
                    code=str(body.get("code") or "") if isinstance(body, dict) else None,
                )

            output = body.get("output") if isinstance(body, dict) and isinstance(body.get("output"), dict) else {}
            voice_id = str(output.get("voice_id") or output.get("voice") or "").strip()
            if not voice_id:
                err = RuntimeError("阿里云百炼 CosyVoice 音色注册成功但未返回 voice_id")
                raise _attach_err_meta(err, request_id=req_id, status_code=resp.status_code)

            voice_status = str(output.get("status") or "").strip().upper()
            if voice_status in ("UNDEPLOYED", "FAILED", "UNDEPLOYED_FAILED"):
                raise _attach_err_meta(
                    RuntimeError(
                        f"阿里云百炼 CosyVoice 音色审核或部署失败（status={voice_status}），请更换清晰人声素材重试"
                    ),
                    request_id=req_id,
                    code=voice_status,
                )

            ready = voice_status in ("OK", "READY")
            if not ready:
                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    await asyncio.sleep(poll_interval_seconds)
                    try:
                        q_resp = await client.post(
                            url,
                            headers=headers,
                            json={
                                "model": "voice-enrollment",
                                "input": {"action": "query_voice", "voice_id": voice_id},
                            },
                        )
                    except httpx.HTTPError as exc:
                        raise _attach_err_meta(
                            RuntimeError(f"轮询阿里云百炼 CosyVoice 音色状态失败（{base_url}）：{exc}"),
                            request_id=req_id,
                        ) from exc
                    try:
                        q_body: Any = q_resp.json()
                    except ValueError:
                        q_body = q_resp.text
                    q_req_id = _extract_dashscope_audio_request_id(q_body, q_resp) or req_id
                    if q_resp.status_code >= 400 or (isinstance(q_body, dict) and q_body.get("code")):
                        q_err = translate_dashscope_audio_error(
                            q_resp.status_code, q_body, model_id="voice-enrollment"
                        )
                        raise _attach_err_meta(
                            q_err,
                            request_id=q_req_id,
                            status_code=q_resp.status_code,
                            code=str(q_body.get("code") or "") if isinstance(q_body, dict) else None,
                        )
                    q_out = (
                        q_body.get("output")
                        if isinstance(q_body, dict) and isinstance(q_body.get("output"), dict)
                        else {}
                    )
                    q_st = str(q_out.get("status") or "").strip().upper()
                    if q_st in ("OK", "READY"):
                        ready = True
                        break
                    if q_st in ("UNDEPLOYED", "FAILED", "UNDEPLOYED_FAILED"):
                        raise _attach_err_meta(
                            RuntimeError(
                                f"阿里云百炼 CosyVoice 音色审核或部署失败（status={q_st}），请更换清晰人声素材重试"
                            ),
                            request_id=q_req_id,
                            code=q_st,
                        )
                if not ready:
                    raise _attach_err_meta(
                        TimeoutError("阿里云百炼 CosyVoice 音色部署超时，请稍后重试"),
                        request_id=req_id,
                    )

            return {
                "voice_id": voice_id,
                "request_id": req_id,
                "target_model": eff_target,
                "prefix": safe_prefix,
                "raw": body,
            }

    async def synthesize_cosyvoice_ws(
        self,
        text: str,
        voice_id: str,
        *,
        model_id: str = COSYVOICE_V3_PLUS_MODEL_ID,
        format: str = "wav",
        sample_rate: int = 24000,
        rate: float = 1.0,
        pitch: float = 1.0,
        volume: int = 50,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        """Synthesize speech via CosyVoice v3 WebSocket (`run-task` -> `continue-task` -> `finish-task`)."""
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("语音合成文本不能为空")
        if not any(ch.isalnum() for ch in clean_text):
            raise ValueError("语音合成文本需包含有效可发音文字")
        clean_voice = (voice_id or "").strip()
        if not clean_voice:
            raise ValueError("CosyVoice v3 合成需要提供已注册的复刻音色 ID")
        capped_text = clean_text[:5000]

        api_key, base_url = self._resolve_credentials()
        eff_model = normalize_dashscope_audio_model_id(model_id)
        host = urlparse(base_url).hostname or "dashscope.aliyuncs.com"
        ws_url = f"wss://{host}{DASHSCOPE_WS_INFERENCE_PATH}"

        raw_fmt = str(format or "").strip().lower()
        eff_fmt = raw_fmt if raw_fmt in ("wav", "mp3", "pcm") else "wav"
        eff_sr = int(sample_rate) if int(sample_rate) in _COSYVOICE_SAMPLE_RATES else 24000
        eff_rate = round(max(0.5, min(2.0, float(rate))), 3)
        eff_pitch = round(max(0.5, min(2.0, float(pitch))), 3)
        eff_vol = max(0, min(100, int(volume)))
        task_id = uuid.uuid4().hex

        if on_progress:
            await on_progress(25, f"正在建立阿里云百炼 {eff_model} WebSocket 语音合成连接...")

        run_task_msg = {
            "header": {
                "action": "run-task",
                "task_id": task_id,
                "streaming": "duplex",
            },
            "payload": {
                "task_group": "audio",
                "task": "tts",
                "function": "SpeechSynthesizer",
                "model": eff_model,
                "parameters": {
                    "text_type": "PlainText",
                    "voice": clean_voice,
                    "format": eff_fmt,
                    "sample_rate": eff_sr,
                    "volume": eff_vol,
                    "rate": eff_rate,
                    "pitch": eff_pitch,
                },
                "input": {},
            },
        }

        audio_chunks: list[bytes] = []
        total_bytes = 0
        usage_obj: dict[str, Any] = {}
        headers = {"Authorization": f"Bearer {api_key}"}

        try:
            async with websockets.connect(
                ws_url,
                additional_headers=headers,
                open_timeout=15,
                close_timeout=5,
                max_size=16 * 1024 * 1024,
            ) as ws:
                await ws.send(json.dumps(run_task_msg, ensure_ascii=False))

                # Wait for task-started with overall deadline & malformed JSON protection
                started = False
                finished_early = False
                start_deadline = time.monotonic() + 45.0
                while not started:
                    start_rem = start_deadline - time.monotonic()
                    if start_rem <= 0:
                        raise TimeoutError("等待阿里云百炼 CosyVoice task-started 超时")
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=min(30.0, start_rem))
                    if isinstance(raw_msg, (bytes, bytearray)):
                        total_bytes += len(raw_msg)
                        if total_bytes > _MAX_AUDIO_DOWNLOAD_BYTES:
                            raise RuntimeError("百炼 CosyVoice 音频流超出 50MB 限制")
                        audio_chunks.append(bytes(raw_msg))
                        continue
                    try:
                        ev_body = json.loads(raw_msg)
                    except (ValueError, TypeError) as exc:
                        raise _attach_err_meta(
                            RuntimeError(
                                f"阿里云百炼 {eff_model} 返回了无法解析的控制帧：{str(raw_msg)[:120]}"
                            ),
                            request_id=task_id,
                        ) from exc
                    ev_hdr = ev_body.get("header") if isinstance(ev_body, dict) else {}
                    ev_name = str((ev_hdr or {}).get("event") or "").strip().lower()
                    if ev_name == "task-started":
                        started = True
                    elif ev_name == "task-finished":
                        ev_pl = ev_body.get("payload") if isinstance(ev_body, dict) else {}
                        if isinstance(ev_pl, dict) and isinstance(ev_pl.get("usage"), dict):
                            usage_obj = dict(ev_pl["usage"])
                        finished_early = True
                        break
                    elif ev_name == "task-failed":
                        err = translate_dashscope_audio_error(None, ev_body, model_id=eff_model)
                        raise _attach_err_meta(
                            err,
                            request_id=task_id,
                            code=str((ev_hdr or {}).get("error_code") or "") or None,
                        )

                if not finished_early:
                    if on_progress:
                        await on_progress(50, f"百炼 {eff_model} 正在流式合成复刻人声...")

                    # Send text in safe chunks via continue-task
                    chunk_size = 1500
                    for idx in range(0, len(capped_text), chunk_size):
                        piece = capped_text[idx : idx + chunk_size]
                        await ws.send(
                            json.dumps(
                                {
                                    "header": {
                                        "action": "continue-task",
                                        "task_id": task_id,
                                        "streaming": "duplex",
                                    },
                                    "payload": {"input": {"text": piece}},
                                },
                                ensure_ascii=False,
                            )
                        )

                    await ws.send(
                        json.dumps(
                            {
                                "header": {
                                    "action": "finish-task",
                                    "task_id": task_id,
                                    "streaming": "duplex",
                                },
                                "payload": {"input": {}},
                            },
                            ensure_ascii=False,
                        )
                    )

                    # Receive binary audio frames until task-finished
                    deadline = time.monotonic() + 180.0
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("阿里云百炼 CosyVoice 接收音频流超时")
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                        if isinstance(raw_msg, (bytes, bytearray)):
                            total_bytes += len(raw_msg)
                            if total_bytes > _MAX_AUDIO_DOWNLOAD_BYTES:
                                raise RuntimeError("百炼 CosyVoice 音频流超出 50MB 限制")
                            audio_chunks.append(bytes(raw_msg))
                            continue
                        try:
                            ev_body = json.loads(raw_msg)
                        except (ValueError, TypeError) as exc:
                            raise _attach_err_meta(
                                RuntimeError(
                                    f"阿里云百炼 {eff_model} 返回了无法解析的控制帧：{str(raw_msg)[:120]}"
                                ),
                                request_id=task_id,
                            ) from exc
                        ev_hdr = ev_body.get("header") if isinstance(ev_body, dict) else {}
                        ev_pl = ev_body.get("payload") if isinstance(ev_body, dict) else {}
                        ev_name = str((ev_hdr or {}).get("event") or "").strip().lower()
                        if ev_name == "task-finished":
                            if isinstance(ev_pl, dict) and isinstance(ev_pl.get("usage"), dict):
                                usage_obj = dict(ev_pl["usage"])
                            break
                        if ev_name == "task-failed":
                            err = translate_dashscope_audio_error(None, ev_body, model_id=eff_model)
                            raise _attach_err_meta(
                                err,
                                request_id=task_id,
                                code=str((ev_hdr or {}).get("error_code") or "") or None,
                            )
        except TimeoutError as exc:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} WebSocket 语音合成超时"),
                request_id=task_id,
            ) from exc
        except RuntimeError:
            raise
        except Exception as exc:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} WebSocket 连接或合成失败：{exc}"),
                request_id=task_id,
            ) from exc

        audio_bytes = (
            _assemble_streaming_wav_chunks(audio_chunks)
            if eff_fmt == "wav"
            else b"".join(audio_chunks)
        )
        if not audio_bytes:
            raise _attach_err_meta(
                RuntimeError(f"阿里云百炼 {eff_model} 合成结束但未返回任何音频帧"),
                request_id=task_id,
            )

        if _safe_positive_usage_chars(usage_obj) <= 0:
            usage_obj = {
                **usage_obj,
                "characters": _estimate_dashscope_tts_characters(capped_text),
            }

        if on_progress:
            await on_progress(85, "音频合成完成，正在转存至对象存储...")

        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=eff_model,
            media_bytes=audio_bytes,
            mime_type=_AUDIO_MIME_BY_FMT.get(eff_fmt, "audio/wav"),
            vendor_task_id=task_id,
            vendor_request_id=task_id,
            metadata={
                "task_id": task_id,
                "request_id": task_id,
                "voice_id": clean_voice,
                "sample_rate": eff_sr,
                "format": eff_fmt,
                "usage": usage_obj,
            },
        )

    async def delete_voice(self, vendor_voice_id: str, target_model: str) -> bool:
        """Delete an enrolled DashScope voice clone to free cloud quota."""
        clean_vid = (vendor_voice_id or "").strip()
        if not clean_vid:
            return False
        api_key, base_url = self._resolve_credentials()
        url = f"{base_url}{DASHSCOPE_CUSTOMIZATION_PATH}"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if is_qwen_tts_vc_model(target_model):
            payload: dict[str, Any] = {
                "model": "qwen-voice-enrollment",
                "input": {"action": "delete", "voice": clean_vid},
            }
        else:
            payload = {
                "model": "voice-enrollment",
                "input": {"action": "delete_voice", "voice_id": clean_vid},
            }

        async with self._borrow_http_client(timeout=30.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text
            if resp.status_code == 404:
                return False
            if resp.status_code >= 400 or (isinstance(body, dict) and body.get("code")):
                code_str = str(body.get("code") or "").lower() if isinstance(body, dict) else ""
                msg_str = str(body.get("message") or "").lower() if isinstance(body, dict) else ""
                if "notfound" in code_str or "not found" in msg_str or "not exist" in msg_str:
                    return False
                raise translate_dashscope_audio_error(
                    resp.status_code, body, model_id=target_model or QWEN_TTS_VC_MODEL_ID
                )
            return True

    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        eff_model = normalize_dashscope_audio_model_id(req.model_id)
        voice_id = (req.voice_id or "").strip()
        if not voice_id:
            raise ValueError(
                f"阿里云百炼 {eff_model} 需要绑定已复刻的音色 ID 或连接 3~20 秒参考音频节点"
            )
        if is_qwen_tts_vc_model(eff_model):
            lang = str((req.params or {}).get("language_type") or "Chinese").strip() or "Chinese"
            return await self.synthesize_qwen_tts_vc(
                text=req.text,
                voice_id=voice_id,
                model_id=eff_model,
                language_type=lang,
                on_progress=on_progress,
            )
        if is_cosyvoice_model(eff_model):
            rate = max(0.5, min(2.0, 1.0 + float(req.speech_rate) / 100.0))
            pitch = max(0.5, min(2.0, 2.0 ** (float(req.pitch_rate) / 12.0)))
            volume = max(0, min(100, int(round(50.0 * (1.0 + float(req.loudness_rate) / 100.0)))))
            raw_fmt = str(req.audio_format or "").strip().lower()
            fmt = raw_fmt if raw_fmt in ("wav", "mp3", "pcm") else "wav"
            sr = int(req.sample_rate) if int(req.sample_rate) in _COSYVOICE_SAMPLE_RATES else 24000
            return await self.synthesize_cosyvoice_ws(
                text=req.text,
                voice_id=voice_id,
                model_id=eff_model,
                format=fmt,
                sample_rate=sr,
                rate=rate,
                pitch=pitch,
                volume=volume,
                on_progress=on_progress,
            )
        raise ValueError(f"不支持的阿里云百炼音频模型：{req.model_id}")

    def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        raise NotImplementedError(
            "DashScopeAudioProvider 仅支持声音复刻与语音合成，实时流式语音识别请使用 Volcengine SAUC。"
        )
