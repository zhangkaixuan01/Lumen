"""MiniMax Open Platform AudioProvider (Speech 2.8 HD/Turbo TTS + Music 3.0) & shared wire helpers.

Direct domestic endpoints (`https://api.minimaxi.com`):
- Zero-cost probe: `POST /v1/get_voice` (`{"voice_type": "system"}`)
- Speech 2.8 TTS:  `POST /v1/t2a_v2` (`output_format: "hex"` -> direct `ObjectStorage` bytes)
- Music 3.0 BGM:   `POST /v1/music_generation` (`output_format: "hex"` -> direct `ObjectStorage` bytes)
"""

from __future__ import annotations

import binascii
import contextlib
import ipaddress
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.audio_limits import MINIMAX_SPEECH
from app.core.config import Settings
from app.core.pricing import estimate_minimax_speech_characters
from app.providers._async_utils import (
    _close_client_safely,
    _current_loop_id,
    _parse_bool,
    _safe_progress,
    before_submission,
    retire_replaced_client,
)
from app.providers._async_utils import (
    _raise_if_cancelled as _raise_if_cancelled,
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
from app.services.usage_audit import notify_current_audit_vendor_ids

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient

MINIMAX_CONSOLE_URL = "https://platform.minimaxi.com/"
DEFAULT_MINIMAX_BASE_URL = "https://api.minimaxi.com"
MINIMAX_DEFAULT_VOICE_ID = "Chinese (Mandarin)_Warm_Bestie"

MINIMAX_SYSTEM_VOICES: tuple[str, ...] = (
    "Chinese (Mandarin)_Warm_Bestie",
    "Chinese (Mandarin)_News_Anchor",
    "Chinese (Mandarin)_Gentleman",
    "Chinese (Mandarin)_Sweet_Lady",
    "Chinese (Mandarin)_Mature_Woman",
    "Chinese (Mandarin)_Radio_Host",
    "Chinese (Mandarin)_Storyteller",
    "Chinese (Mandarin)_Cute_Spirit",
    "Chinese (Mandarin)_Sincere_Adult",
    "male-qn-qingse",
    "male-qn-jingying",
    "male-qn-badao",
    "male-qn-daxuesheng",
    "female-shaonv",
    "female-yujie",
    "female-chengshu",
    "female-tianmei",
    "presenter_male",
    "presenter_female",
    "audiobook_male_1",
    "audiobook_female_1",
)
_MINIMAX_VOICE_CASE_MAP: dict[str, str] = {v.lower(): v for v in MINIMAX_SYSTEM_VOICES}

MINIMAX_ALLOWED_EMOTIONS = frozenset(
    {
        "happy",
        "sad",
        "angry",
        "fearful",
        "disgusted",
        "surprised",
        "calm",
        "fluent",
        "whisper",
    }
)

_AUDIO_MIME_BY_FMT: dict[str, str] = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "flac": "audio/flac",
    "pcm": "audio/pcm",
}

_LYRIC_SECTION_RE = re.compile(
    r"\[(?:verse|chorus|intro|outro|bridge|pre-chorus|hook|interlude|主歌|副歌|前奏|间奏|尾奏|桥段)[^\]]*\]",
    re.IGNORECASE,
)
_INSTRUMENTAL_KW_RE = re.compile(
    r"(?:纯音乐|纯配乐|无人声|无歌词|\bbgm\b|\binstrumental\b|no\s+vocals?)",
    re.IGNORECASE,
)
_STYLE_ONLY_MUSIC_KW_RE = re.compile(
    r"(?:配乐|背景音乐|纯伴奏|交响|管弦|环境音|节拍|soundtrack|ambient|orchestral|cinematic|beat|synth|lofi|lo-fi)",
    re.IGNORECASE,
)


def _assert_safe_minimax_host(hostname: str) -> str:
    host_low = (hostname or "").strip().lower().rstrip(".")
    if not host_low or host_low in ("localhost", "localhost.localdomain"):
        raise ValueError("MiniMax 接口域名不能指向本机地址")
    try:
        ip = ipaddress.ip_address(host_low)
    except ValueError:
        return host_low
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
        raise ValueError("MiniMax 接口域名不能指向内网或保留 IP 地址")
    return host_low


def resolve_minimax_root_url(base_url: str | None = None) -> str:
    """Normalize MiniMax root URL (stripping trailing `/` or `/v1`/`/v2`) with SSRF host validation."""
    raw = str(base_url or "").strip()
    if not raw:
        raw = DEFAULT_MINIMAX_BASE_URL
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw.lstrip('/')}"
    parsed = urlparse(raw)
    if parsed.scheme != "https":
        raise ValueError("MiniMax 接口域名仅支持 https:// 协议")
    if parsed.username or parsed.password:
        raise ValueError("MiniMax 接口域名不允许包含认证信息")
    if not parsed.hostname:
        raise ValueError("MiniMax 接口域名格式无效")
    host_low = _assert_safe_minimax_host(parsed.hostname)
    if parsed.port is not None and parsed.port != 443:
        raise ValueError("MiniMax 接口域名不支持自定义端口")
    clean_path = (parsed.path or "").rstrip("/")
    for suffix in ("/v1", "/v2"):
        if clean_path.lower().endswith(suffix):
            clean_path = clean_path[: -len(suffix)].rstrip("/")
            break
    return f"https://{host_low}{clean_path}"


def _attach_minimax_err_meta(
    err: Exception,
    *,
    status_code: int | None = None,
    code: Any = None,
    request_id: str | None = None,
    task_id: str | None = None,
) -> Exception:
    with contextlib.suppress(Exception):
        if status_code is not None:
            err.status_code = status_code  # type: ignore[attr-defined]
        if code is not None and not isinstance(code, bool) and str(code).strip():
            err.code = str(code).strip()  # type: ignore[attr-defined]
        if request_id and str(request_id).strip():
            err.vendor_request_id = str(request_id).strip()  # type: ignore[attr-defined]
        if task_id and str(task_id).strip():
            err.vendor_task_id = str(task_id).strip()  # type: ignore[attr-defined]
    return err


def _extract_minimax_trace_id(data: Any, resp: Any = None) -> str | None:
    if isinstance(data, dict):
        base_resp = data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}
        for cand in (data.get("trace_id"), base_resp.get("trace_id"), data.get("id")):
            if isinstance(cand, (str, int)) and not isinstance(cand, bool) and str(cand).strip():
                return str(cand).strip()
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        for hdr in ("Trace-Id", "trace-id", "x-request-id", "X-Request-Id"):
            val = headers.get(hdr)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _check_minimax_base_resp(
    data: Any,
    *,
    http_status: int | None = None,
    resp: Any = None,
) -> None:
    """Inspect MiniMax `base_resp.status_code` (even on HTTP 200) and raise classified errors."""
    trace_id = _extract_minimax_trace_id(data, resp)
    base_resp = data.get("base_resp") if isinstance(data, dict) and isinstance(data.get("base_resp"), dict) else {}
    err_sub = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), dict) else {}
    raw_sc = base_resp.get("status_code") if base_resp.get("status_code") is not None else err_sub.get("code")
    status_msg = str(
        base_resp.get("status_msg")
        or (data.get("message") if isinstance(data, dict) else "")
        or err_sub.get("message")
        or ""
    ).strip()

    sc: int | None = None
    if raw_sc is not None and not isinstance(raw_sc, bool):
        try:
            sc = int(raw_sc)
        except (TypeError, ValueError):
            sc = None

    if http_status in (401, 403) or sc in (1004, 2049):
        code_val = sc if sc is not None else (http_status or 1004)
        err = RuntimeError(
            f"MiniMax invalid_api_key ({code_val}): API Key 无效{f'（{status_msg}）' if status_msg else ''}"
        )
        raise _attach_minimax_err_meta(err, status_code=401, code=code_val, request_id=trace_id)

    if http_status == 402 or sc == 1008:
        err = RuntimeError(
            f"MiniMax insufficient balance (1008): 账户余额不足{f'（{status_msg}）' if status_msg else ''}"
        )
        raise _attach_minimax_err_meta(err, status_code=402, code=sc or 1008, request_id=trace_id)

    if http_status == 429 or sc == 1002:
        err = RuntimeError("MiniMax rate limit (1002): 请求过于频繁，稍后重试")
        raise _attach_minimax_err_meta(err, status_code=429, code=sc or 1002, request_id=trace_id)

    if sc in (1026, 1027):
        err = RuntimeError(
            f"MiniMax content_filter sensitive ({sc}): 内容触发安全审核{f'（{status_msg}）' if status_msg else ''}"
        )
        raise _attach_minimax_err_meta(err, status_code=400, code=sc, request_id=trace_id)

    if sc == 2013:
        err = RuntimeError(f"MiniMax InvalidParameter (2013): {status_msg or '请求参数校验未通过'}")
        raise _attach_minimax_err_meta(err, status_code=400, code=2013, request_id=trace_id)

    if sc == 2153 or http_status == 410:
        err = RuntimeError(
            "MiniMax 音乐接口对新开通账号已停止开放（HTTP 410 / 错误码 2153，仅 MiniMax 存量老付费账号可用）。"
            "建议切换为火山方舟「Seed Audio 1.5」或「Seed Audio 1.0」生成歌曲与配乐。"
        )
        raise _attach_minimax_err_meta(err, status_code=410, code=sc or 2153, request_id=trace_id)

    if sc in (1000, 1001, 1024) or (http_status is not None and http_status >= 500):
        code_val = sc if sc is not None else http_status
        err = RuntimeError(f"MiniMax transient service unavailable ({code_val}): 服务暂时繁忙或超时，稍后重试")
        raise _attach_minimax_err_meta(err, status_code=503, code=code_val, request_id=trace_id)

    if sc is not None and sc != 0:
        err = RuntimeError(f"MiniMax 调用失败 ({sc}): {status_msg or '未知错误'}")
        raise _attach_minimax_err_meta(
            err,
            status_code=http_status if (http_status and http_status >= 400) else 400,
            code=sc,
            request_id=trace_id,
        )

    if http_status is not None and http_status >= 400:
        body_preview = data if isinstance(data, str) else status_msg
        err = RuntimeError(
            f"MiniMax HTTP {http_status} 调用失败{f'：{str(body_preview)[:240]}' if body_preview else ''}"
        )
        raise _attach_minimax_err_meta(err, status_code=http_status, request_id=trace_id)


async def probe_minimax_connection(
    *,
    api_key: str,
    base_url: str = DEFAULT_MINIMAX_BASE_URL,
) -> dict[str, Any]:
    """Zero-cost read-only MiniMax connectivity probe via `POST /v1/get_voice`."""
    checked_at = datetime.now(UTC).isoformat()
    clean_key = (api_key or "").strip()
    if clean_key.lower().startswith("bearer "):
        clean_key = clean_key[7:].strip()

    if not clean_key:
        return {
            "ok": False,
            "status": "auth_error",
            "detail": "请先填写 MiniMax API Key",
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }
    if not clean_key.isascii() or any(ch in clean_key for ch in ("\r", "\n")):
        return {
            "ok": False,
            "status": "auth_error",
            "detail": "MiniMax API Key 无效（仅支持 ASCII 字符，请勿包含中文或换行）",
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }

    try:
        root_url = resolve_minimax_root_url(base_url)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "invalid_endpoint",
            "detail": str(exc),
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }

    probe_url = f"{root_url}/v1/get_voice"
    try:
        async with httpx.AsyncClient(timeout=12.0, trust_env=False) as client:
            resp = await client.post(
                probe_url,
                headers={
                    "Authorization": f"Bearer {clean_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={"voice_type": "system"},
            )
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status": "unreachable",
            "detail": f"无法连接到 MiniMax 服务（{root_url}）：{exc}",
            "resolved_base_url": root_url,
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }

    try:
        body: Any = resp.json()
    except ValueError:
        body = resp.text

    base_resp = body.get("base_resp") if isinstance(body, dict) and isinstance(body.get("base_resp"), dict) else {}
    raw_sc = base_resp.get("status_code")
    status_msg = str(base_resp.get("status_msg") or "").strip()
    sc: int | None = None
    if raw_sc is not None and not isinstance(raw_sc, bool):
        try:
            sc = int(raw_sc)
        except (TypeError, ValueError):
            sc = None

    if resp.status_code in (401, 403) or sc in (1004, 2049):
        return {
            "ok": False,
            "status": "auth_error",
            "detail": "MiniMax API Key 无效或鉴权失败",
            "resolved_base_url": root_url,
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }
    if resp.status_code == 402 or sc == 1008:
        return {
            "ok": False,
            "status": "quota_error",
            "detail": "API Key 有效，但 MiniMax 账户余额不足",
            "resolved_base_url": root_url,
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }
    if resp.status_code == 429 or sc == 1002:
        return {
            "ok": True,
            "status": "available",
            "detail": "API Key 有效（当前触发频率限制）",
            "resolved_base_url": root_url,
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }
    if resp.status_code == 200 and sc == 0:
        return {
            "ok": True,
            "status": "available",
            "detail": "MiniMax API 连通正常（Speech 2.8 / Music 3.0 / 海螺视频 / M4 可用）",
            "resolved_base_url": root_url,
            "checked_at": checked_at,
            "console_url": MINIMAX_CONSOLE_URL,
        }

    return {
        "ok": False,
        "status": "error",
        "detail": (
            f"MiniMax 探测返回异常（HTTP {resp.status_code}"
            f"{f', code={sc}' if sc is not None else ''}）"
            f"{f'：{status_msg}' if status_msg else ''}"
        ),
        "resolved_base_url": root_url,
        "checked_at": checked_at,
        "console_url": MINIMAX_CONSOLE_URL,
    }


def _is_foreign_non_minimax_voice(voice_id: str) -> bool:
    v = (voice_id or "").strip()
    if not v or v.lower() in ("auto", "default", "none", "null"):
        return True
    v_low = v.lower()
    if v_low.startswith(
        (
            "speaker://",
            "file://",
            "asset://",
            "tos://",
            "http://",
            "https://",
            "data:",
            "zh_female_",
            "zh_male_",
            "en_female_",
            "en_male_",
            "multi_female_",
            "multi_male_",
            "icl_",
            "vcl_",
            "cosyvoice-",
            "qwen-tts-vc-",
            "qwen3-tts-vc",
        )
    ):
        return True
    if v.startswith("S_"):
        return True
    if v_low.endswith(("_bigtts", "_mars_bigtts", "_uranus_bigtts", "_moon_bigtts")):
        return True
    return False


def resolve_minimax_voice_id(raw_voice_id: str | None) -> str:
    """Resolve `voice_id` for MiniMax Speech 2.8, filtering out Volcengine/DashScope foreign IDs."""
    clean = (raw_voice_id or "").strip()
    if _is_foreign_non_minimax_voice(clean):
        return MINIMAX_DEFAULT_VOICE_ID
    return _MINIMAX_VOICE_CASE_MAP.get(clean.lower(), clean)


def _decode_minimax_audio_data(audio_val: Any) -> tuple[bytes | None, str | None]:
    """Decode MiniMax `data.audio` supporting BOTH hex strings (`bytes.fromhex`) and `http(s)://` URLs."""
    raw = str(audio_val or "").strip()
    if not raw:
        raise RuntimeError("MiniMax 音频合成响应缺少 data.audio 内容")
    if raw.startswith(("http://", "https://")):
        return None, raw
    compact_hex = "".join(raw.split())
    try:
        decoded = bytes.fromhex(compact_hex)
    except (ValueError, binascii.Error) as exc:
        raise RuntimeError("MiniMax 返回的音频 Hex 数据解码失败") from exc
    if not decoded:
        raise RuntimeError("MiniMax 返回的音频 Hex 数据为空")
    return decoded, None


class MiniMaxAudioProvider(AudioProvider):
    """MiniMax Open Platform AudioProvider (`speech-2.8-hd`, `speech-2.8-turbo`, `music-3.0`)."""

    provider_name = "minimax"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop_id: int | None = None

    _current_loop_id = staticmethod(_current_loop_id)

    @contextlib.asynccontextmanager
    async def _borrow_http_client(
        self,
        *,
        timeout: float | httpx.Timeout = 300.0,
    ) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as temp_client:
                yield temp_client
            return
        loop_id = _current_loop_id()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or (self._http_client_loop_id is not None and loop_id is not None and self._http_client_loop_id != loop_id)
        ):
            old_cli, old_loop_id = self._http_client, self._http_client_loop_id
            self._http_client = _ORIG_HTTPX_ASYNC_CLIENT(
                timeout=httpx.Timeout(300.0, connect=20.0),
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

    async def aclose(self) -> None:
        cli = self._http_client
        self._http_client = None
        self._http_client_loop_id = None
        await _close_client_safely(cli)

    def _resolve_credentials(self) -> tuple[str, str]:
        api_key = str(getattr(self.settings, "minimax_api_key", "") or "").strip()
        if api_key.lower().startswith("bearer "):
            api_key = api_key[7:].strip()
        if not api_key:
            raise RuntimeError("未配置 MiniMax API Key，请先在「个人设置 → 模型服务」中配置你的 MiniMax API Key")
        raw_base = str(
            getattr(self.settings, "minimax_base_url", DEFAULT_MINIMAX_BASE_URL) or DEFAULT_MINIMAX_BASE_URL
        ).strip()
        root_url = resolve_minimax_root_url(raw_base)
        return api_key, root_url

    @staticmethod
    def _bare_model_id(model_id: str | None) -> str:
        raw = (model_id or "").strip()
        return raw.split(":", 1)[1].strip() if ":" in raw else raw

    def build_music_payload(self, req: AudioGenerationRequest) -> dict[str, Any]:
        """Build official MiniMax `POST /v1/music_generation` JSON payload."""
        bare = self._bare_model_id(req.model_id)
        wire_model = bare if bare.lower().startswith("music-") else "music-3.0"
        if wire_model.lower() in ("music-3", "music-3.0", "minimax-music-3.0"):
            wire_model = "music-3.0"

        params = dict(req.params or {})
        is_instrumental = _parse_bool(params.get("is_instrumental"), default=False)
        lyrics = str(params.get("lyrics") or "").strip()[:3000]
        raw_text = str(req.text or "").strip()
        style_prompt = raw_text

        if not is_instrumental and not lyrics:
            m_tag = _LYRIC_SECTION_RE.search(raw_text)
            if m_tag:
                style_prompt = raw_text[: m_tag.start()].strip(" \t\r\n:：-—")
                lyrics = raw_text[m_tag.start() :].strip()[:3000]
            elif _INSTRUMENTAL_KW_RE.search(raw_text) or _STYLE_ONLY_MUSIC_KW_RE.search(raw_text):
                is_instrumental = True
            elif len(raw_text) >= 12 and any(sep in raw_text for sep in ("\n", "，", "。", ",", ";")):
                lyrics = f"[Verse]\n{raw_text[:2800]}"
                style_prompt = "Cinematic atmospheric pop arrangement, high fidelity"
            else:
                is_instrumental = True

        if not style_prompt:
            style_prompt = "Cinematic atmospheric soundtrack, high fidelity"
        elif len(style_prompt) < 10:
            style_prompt = f"{style_prompt}, high fidelity studio arrangement"
        style_prompt = style_prompt[:2000]

        raw_fmt = str(req.audio_format or "mp3").strip().lower()
        eff_fmt = raw_fmt if raw_fmt in ("mp3", "wav", "pcm") else "mp3"

        payload: dict[str, Any] = {
            "model": wire_model,
            "prompt": style_prompt,
            "output_format": "hex",
            "audio_setting": {
                "sample_rate": 44100,
                "bitrate": 256000,
                "format": eff_fmt,
            },
        }
        if is_instrumental:
            payload["is_instrumental"] = True
        else:
            payload["lyrics"] = lyrics
            if "is_instrumental" in params:
                payload["is_instrumental"] = False
        return payload

    def build_voice_payload(self, req: AudioGenerationRequest) -> dict[str, Any]:
        """Build official MiniMax `POST /v1/t2a_v2` JSON payload."""
        bare = self._bare_model_id(req.model_id)
        low = bare.lower()
        if "turbo" in low:
            wire_model = "speech-2.8-turbo"
        elif low.startswith("speech-"):
            wire_model = low
        else:
            wire_model = "speech-2.8-hd"

        clean_text = str(req.text or "").strip()
        if not clean_text:
            raise ValueError("MiniMax Speech 2.8 语音合成文本不能为空")
        MINIMAX_SPEECH.check(clean_text)

        params = dict(req.params or {})
        eff_voice_id = resolve_minimax_voice_id(req.voice_id or str(params.get("voice_id") or ""))

        if params.get("speed") is not None and not isinstance(params.get("speed"), bool):
            raw_speed = float(params["speed"])
        else:
            raw_speed = 1.0 + float(req.speech_rate) / 100.0
        speed = round(max(0.5, min(2.0, raw_speed)), 3)

        raw_vol_param = params.get("vol") if params.get("vol") is not None else params.get("volume")
        if raw_vol_param is not None and not isinstance(raw_vol_param, bool):
            raw_vol = float(raw_vol_param)
        else:
            raw_vol = 1.0 + float(req.loudness_rate) / 100.0
        vol = round(max(0.1, min(10.0, raw_vol)), 3)

        if params.get("pitch") is not None and not isinstance(params.get("pitch"), bool):
            raw_pitch = int(round(float(params["pitch"])))
        else:
            raw_pitch = int(req.pitch_rate)
        pitch = max(-12, min(12, raw_pitch))

        voice_setting: dict[str, Any] = {
            "voice_id": eff_voice_id,
            "speed": speed,
            "vol": vol,
            "pitch": pitch,
        }
        emotion = str(params.get("emotion") or "").strip().lower()
        if emotion in MINIMAX_ALLOWED_EMOTIONS:
            voice_setting["emotion"] = emotion

        raw_fmt = str(req.audio_format or "mp3").strip().lower()
        eff_fmt = raw_fmt if raw_fmt in ("mp3", "wav", "flac", "pcm") else "mp3"
        audio_setting: dict[str, Any] = {
            "sample_rate": 32000,
            "bitrate": 128000,
            "format": eff_fmt,
            "channel": 1,
        }

        payload: dict[str, Any] = {
            "model": wire_model,
            "text": clean_text,
            "stream": False,
            "output_format": "hex",
            "voice_setting": voice_setting,
            "audio_setting": audio_setting,
        }
        lang_boost = str(params.get("language_boost") or "").strip()
        if lang_boost:
            payload["language_boost"] = lang_boost
        return payload

    async def _generate_music(
        self,
        req: AudioGenerationRequest,
        *,
        api_key: str,
        root_url: str,
        on_progress: ProgressCallback | None,
    ) -> MediaGenerationResult:
        payload = self.build_music_payload(req)
        wire_model = payload["model"]
        url = f"{root_url}/v1/music_generation"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        await _safe_progress(on_progress, 20, f"正在调用 MiniMax {wire_model} 生成完整音乐...")

        async with self._borrow_http_client(timeout=300.0) as client:
            try:
                await before_submission()
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接 MiniMax 音乐生成服务失败（{root_url}）：{exc}") from exc

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            served_model: str | None = None
            fallback_from: str | None = None
            # Resilient fallback if account sub-region rejects `music-3.0` model name with 2013
            if isinstance(body, dict):
                br = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
                if (
                    br.get("status_code") == 2013
                    and "model" in str(br.get("status_msg") or "").lower()
                    and wire_model == "music-3.0"
                ):
                    fallback_payload = {**payload, "model": "music-2.5"}
                    try:
                        await before_submission()
                        resp = await client.post(url, headers=headers, json=fallback_payload)
                    except httpx.HTTPError as exc:
                        raise RuntimeError(f"连接 MiniMax 音乐生成服务失败（{root_url}）：{exc}") from exc
                    try:
                        body = resp.json()
                    except ValueError:
                        body = resp.text
                    served_model = "music-2.5"
                    fallback_from = "music-3.0"

            _check_minimax_base_resp(body, http_status=resp.status_code, resp=resp)

            trace_id = _extract_minimax_trace_id(body, resp)
            if trace_id:
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(vendor_request_id=trace_id)

            data_obj = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
            audio_bytes, audio_url = _decode_minimax_audio_data(data_obj.get("audio"))
            extra_info = (
                body.get("extra_info") if isinstance(body, dict) and isinstance(body.get("extra_info"), dict) else {}
            )
            raw_dur_ms = extra_info.get("music_duration") or extra_info.get("audio_length") or 0
            duration_sec = round(float(raw_dur_ms) / 1000.0, 2) if raw_dur_ms else None
            eff_fmt = payload["audio_setting"]["format"]

            await _safe_progress(on_progress, 85, "MiniMax 音乐合成完成，正在转存至对象存储...")

            usage_obj: dict[str, Any] = {
                "songs": 1,
                "music_count": 1,
                **extra_info,
            }
            if duration_sec is not None:
                usage_obj["duration"] = duration_sec
            if served_model:
                usage_obj["served_model"] = served_model
            if fallback_from:
                usage_obj["fallback_from"] = fallback_from

            meta_out: dict[str, Any] = {
                "trace_id": trace_id,
                "request_id": trace_id,
                "duration": duration_sec,
                "duration_seconds": duration_sec,
                "format": eff_fmt,
                "is_instrumental": bool(payload.get("is_instrumental", False)),
                "usage": usage_obj,
            }
            if served_model:
                meta_out["served_model"] = served_model
            if fallback_from:
                meta_out["fallback_from"] = fallback_from

            return MediaGenerationResult(
                provider=self.provider_name,
                model_id=req.model_id,
                media_url=audio_url,
                media_bytes=audio_bytes,
                mime_type=_AUDIO_MIME_BY_FMT.get(eff_fmt, "audio/mpeg"),
                vendor_request_id=trace_id,
                metadata=meta_out,
            )

    async def _generate_voice(
        self,
        req: AudioGenerationRequest,
        *,
        api_key: str,
        root_url: str,
        on_progress: ProgressCallback | None,
    ) -> MediaGenerationResult:
        payload = self.build_voice_payload(req)
        wire_model = payload["model"]
        url = f"{root_url}/v1/t2a_v2"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        await _safe_progress(on_progress, 20, f"正在调用 MiniMax {wire_model} 合成语音...")

        async with self._borrow_http_client(timeout=180.0) as client:
            try:
                await before_submission()
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接 MiniMax 语音合成服务失败（{root_url}）：{exc}") from exc

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            _check_minimax_base_resp(body, http_status=resp.status_code, resp=resp)

            trace_id = _extract_minimax_trace_id(body, resp)
            if trace_id:
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(vendor_request_id=trace_id)

            data_obj = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
            audio_bytes, audio_url = _decode_minimax_audio_data(data_obj.get("audio"))
            extra_info = (
                body.get("extra_info") if isinstance(body, dict) and isinstance(body.get("extra_info"), dict) else {}
            )
            raw_dur_ms = extra_info.get("audio_length") or 0
            duration_sec = round(float(raw_dur_ms) / 1000.0, 2) if raw_dur_ms else None
            eff_fmt = payload["audio_setting"]["format"]
            raw_vendor_chars = extra_info.get("usage_characters")
            if raw_vendor_chars is None or isinstance(raw_vendor_chars, bool):
                raw_vendor_chars = extra_info.get("word_count")
            char_count = 0
            if raw_vendor_chars is not None and not isinstance(raw_vendor_chars, bool):
                with contextlib.suppress(TypeError, ValueError):
                    char_count = max(0, int(raw_vendor_chars))
            if (
                char_count <= 0
                and extra_info.get("word_count") is not None
                and not isinstance(extra_info.get("word_count"), bool)
            ):
                with contextlib.suppress(TypeError, ValueError):
                    char_count = max(0, int(extra_info["word_count"]))

            await _safe_progress(on_progress, 85, "MiniMax 语音合成完成，正在转存至对象存储...")

            usage_obj = dict(extra_info)
            if char_count > 0:
                usage_obj["characters"] = char_count
            else:
                # Keep local estimates distinguishable from metered usage.
                usage_obj["estimated_characters"] = estimate_minimax_speech_characters(payload["text"])
            if duration_sec is not None:
                usage_obj["duration"] = duration_sec

            return MediaGenerationResult(
                provider=self.provider_name,
                model_id=req.model_id,
                media_url=audio_url,
                media_bytes=audio_bytes,
                mime_type=_AUDIO_MIME_BY_FMT.get(eff_fmt, "audio/mpeg"),
                vendor_request_id=trace_id,
                metadata={
                    "trace_id": trace_id,
                    "request_id": trace_id,
                    "voice_id": payload["voice_setting"]["voice_id"],
                    "duration": duration_sec,
                    "duration_seconds": duration_sec,
                    "format": eff_fmt,
                    "usage": usage_obj,
                },
            )

    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        api_key, root_url = self._resolve_credentials()
        bare = self._bare_model_id(req.model_id).lower()
        purpose = str((req.params or {}).get("purpose") or "").strip().lower()
        is_music = "music" in bare or (purpose == "music" and not bare.startswith("speech-"))
        if is_music:
            return await self._generate_music(
                req,
                api_key=api_key,
                root_url=root_url,
                on_progress=on_progress,
            )
        return await self._generate_voice(
            req,
            api_key=api_key,
            root_url=root_url,
            on_progress=on_progress,
        )

    async def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        if False:
            yield ASRTranscriptChunk(text="")
        raise NotImplementedError("MiniMaxAudioProvider 仅支持语音与音乐合成，实时流式语音识别请使用 Volcengine SAUC。")
