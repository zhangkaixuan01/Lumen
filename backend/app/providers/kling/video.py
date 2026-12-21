"""Kuaishou Kling Open Platform VideoGenProvider (`kling-v3`, `kling-v3-omni`, `kling-4.5-preview`).

Direct domestic endpoints (`https://api-beijing.klingai.com`):
- Dual authentication: direct single `API Key` OR local RFC 7519 `HS256` JWT (`AccessKey` + `SecretKey`)
  with automatic 20-minute JWT refresh during long-running video polling.
- Zero-cost read-only probe: `GET /v1/videos/text2video?pageNum=1&pageSize=1`
- V1 routes: `/v1/videos/text2video`, `/v1/videos/image2video`, `/v1/videos/omni-video`
- V2 routes (`kling-4.5-preview`, up to 45s): `/text-to-video/kling-4.5-preview`,
  `/image-to-video/kling-4.5-preview` with automatic V1 fallback on HTTP 404.
- Automatic concurrency queue backoff on HTTP 429 / Kling `code in (1302, 1303)`.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

import httpx
import jwt

from app.core.config import Settings
from app.providers._async_utils import (
    _close_client_safely,
    _current_loop_id,
    _parse_bool,
    _raise_if_cancelled,
    _safe_progress,
    _sleep_with_cancel,
    retire_replaced_client,
)
from app.providers.base import (
    MediaGenerationResult,
    ProgressCallback,
    VendorPollingTimeoutError,
    VideoGenerationRequest,
    VideoGenProvider,
    coerce_enum_str,
)
from app.services.usage_audit import notify_current_audit_vendor_ids

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient

KLING_CONSOLE_URL = "https://app.klingai.com/cn/dev/"
DEFAULT_KLING_BASE_URL = "https://api-beijing.klingai.com"

_MAX_CONSECUTIVE_POLL_ERRORS = 10
_TRANSIENT_POLL_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_KLING_SUBMIT_BACKOFF_SECONDS: tuple[float, ...] = (3.0, 5.0, 8.0, 12.0, 15.0, 20.0)
_JWT_REFRESH_INTERVAL_SECONDS = 1200.0  # Refresh JWT after 20 min (well before 30 min exp)

_DATA_URI_BASE64_PREFIX_RE = re.compile(r"^data:[^,]*;base64,", re.IGNORECASE)

_ALLOWED_KLING_POLL_SUB_ROUTES = frozenset(
    {
        "v1/videos/text2video",
        "v1/videos/image2video",
        "v1/videos/omni-video",
        "tasks",
    }
)

_KLING_ALLOWED_RATIOS = frozenset({"16:9", "9:16", "1:1"})
_KLING_RATIO_MAP: dict[str, str] = {
    "16:9": "16:9",
    "4:3": "16:9",
    "3:2": "16:9",
    "21:9": "16:9",
    "adaptive": "16:9",
    "auto": "16:9",
    "9:16": "9:16",
    "3:4": "9:16",
    "2:3": "9:16",
    "4:5": "9:16",
    "1:1": "1:1",
}


_KLING_LONE_LAST_FRAME_ERR = (
    "可灵 Kling 3.0 / 4.5 使用尾帧（last_frame）时必须同时绑定首帧画面（first_frame），"
    "请补充首帧或改连至首帧槽位"
)


def _assert_safe_kling_host(hostname: str) -> str:
    host_low = (hostname or "").strip().lower().rstrip(".")
    if not host_low or host_low in ("localhost", "localhost.localdomain"):
        raise ValueError("可灵接口域名不能指向本机地址")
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
        raise ValueError("可灵接口域名不能指向内网或保留 IP 地址")
    return host_low


def resolve_kling_base_url(base_url: str | None = None) -> str:
    """Normalize Kling Open Platform root URL (stripping trailing `/` or `/v1`) with SSRF guard."""
    raw = str(base_url or "").strip()
    if not raw:
        raw = DEFAULT_KLING_BASE_URL
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw.lstrip('/')}"
    parsed = urlparse(raw)
    if parsed.scheme != "https":
        raise ValueError("可灵接口域名仅支持 https:// 协议")
    if parsed.username or parsed.password:
        raise ValueError("可灵接口域名不允许包含认证信息")
    if not parsed.hostname:
        raise ValueError("可灵接口域名格式无效")
    host_low = _assert_safe_kling_host(parsed.hostname)
    if parsed.port is not None and parsed.port != 443:
        raise ValueError("可灵接口域名不支持自定义端口")
    clean_path = (parsed.path or "").rstrip("/")
    if clean_path.lower().endswith("/v1"):
        clean_path = clean_path[:-3].rstrip("/")
    return f"https://{host_low}{clean_path}"


def _build_kling_bearer_token(
    *,
    api_key: str = "",
    access_key: str = "",
    secret_key: str = "",
) -> tuple[str, str]:
    """Build Kling `Authorization: Bearer <token>` using single API Key or `HS256` AK/SK JWT."""
    clean_api_key = (api_key or "").strip()
    if clean_api_key.lower().startswith("bearer "):
        clean_api_key = clean_api_key[7:].strip()
    if clean_api_key:
        if not clean_api_key.isascii() or any(ch in clean_api_key for ch in ("\r", "\n")):
            raise ValueError("快手可灵 API Key 格式无效（仅支持 ASCII 字符，请勿包含中文或换行）")
        return clean_api_key, "api_key"

    clean_ak = (access_key or "").strip()
    clean_sk = (secret_key or "").strip()
    if clean_ak and clean_sk:
        if (
            not clean_ak.isascii()
            or not clean_sk.isascii()
            or any(ch in clean_ak or ch in clean_sk for ch in ("\r", "\n"))
        ):
            raise ValueError("快手可灵 AccessKey / SecretKey 格式无效（仅支持 ASCII 字符）")
        now = int(time.time())
        payload = {
            "iss": clean_ak,
            "exp": now + 1800,
            "nbf": now - 5,
        }
        token = jwt.encode(
            payload,
            clean_sk,
            algorithm="HS256",
            headers={"alg": "HS256", "typ": "JWT"},
        )
        token_str = token.decode("ascii") if isinstance(token, bytes) else str(token)
        return token_str, "jwt_ak_sk"

    raise RuntimeError(
        "未配置快手可灵 API Key（或 AccessKey + SecretKey），请先在「个人设置 → 模型服务」中完成配置"
    )


def _normalize_kling_image_input(url_or_data_uri: str) -> str:
    """Strip `data:<mime>;base64,` prefixes so Kling V1 receives raw Base64 or `http(s)://` URLs."""
    clean = (url_or_data_uri or "").strip()
    if not clean:
        return ""
    m = _DATA_URI_BASE64_PREFIX_RE.match(clean)
    if m:
        return "".join(clean[m.end() :].split())
    return clean


def _parse_kling_code(body: Any) -> int | None:
    if not isinstance(body, dict):
        return None
    raw_code = body.get("code")
    if raw_code is None or isinstance(raw_code, bool):
        return None
    try:
        return int(raw_code)
    except (TypeError, ValueError):
        return None


def _extract_kling_request_id(body: Any, resp: Any = None) -> str | None:
    if isinstance(body, dict):
        raw = body.get("request_id")
        if isinstance(raw, (str, int)) and not isinstance(raw, bool) and str(raw).strip():
            return str(raw).strip()
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        for hdr in ("x-request-id", "X-Request-Id"):
            val = headers.get(hdr)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _attach_kling_err_meta(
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


def translate_kling_error(
    status_code: int | None,
    body: Any,
    *,
    model_id: str = "kling-v3",
    resp: Any = None,
) -> RuntimeError:
    """Translate Kling HTTP / envelope codes into classified Chinese guidance."""
    req_id = _extract_kling_request_id(body, resp)
    code = _parse_kling_code(body)
    message = ""
    if isinstance(body, dict):
        message = str(body.get("message") or body.get("error") or "").strip()
    elif isinstance(body, str):
        message = body.strip()[:280]

    if status_code in (401, 403) or code in (1000, 1001, 1002, 1003, 1004):
        c_val = code if code is not None else (status_code or 1001)
        err = RuntimeError(
            f"Kling invalid_api_key ({c_val}): 可灵鉴权失败{f'（{message}）' if message else ''}"
        )
        return _attach_kling_err_meta(err, status_code=401, code=c_val, request_id=req_id)  # type: ignore[return-value]

    if status_code == 402 or code in (1100, 1101, 1102):
        c_val = code if code is not None else 1102
        err = RuntimeError(
            f"Kling insufficient balance ({c_val}): 可灵账户余额或资源包不足{f'（{message}）' if message else ''}"
        )
        return _attach_kling_err_meta(err, status_code=402, code=c_val, request_id=req_id)  # type: ignore[return-value]

    if code == 1301:
        err = RuntimeError(
            f"Kling content_filter moderation (1301): 内容触发可灵安全审核拦截{f'（{message}）' if message else ''}"
        )
        return _attach_kling_err_meta(err, status_code=400, code=1301, request_id=req_id)  # type: ignore[return-value]

    if status_code == 429 or code in (1302, 1303):
        c_val = code if code is not None else 429
        err = RuntimeError(
            f"Kling rate limit ({c_val}): 可灵并发任务或请求频率已达上限，请稍后重试"
        )
        return _attach_kling_err_meta(err, status_code=429, code=c_val, request_id=req_id)  # type: ignore[return-value]

    if code in (1200, 1201, 1202, 1203) or status_code == 400:
        c_val = code if code is not None else 400
        err = RuntimeError(
            f"Kling InvalidParameter ({c_val}): 可灵请求参数校验未通过{f'（{message}）' if message else ''}"
        )
        return _attach_kling_err_meta(err, status_code=400, code=c_val, request_id=req_id)  # type: ignore[return-value]

    if (status_code is not None and status_code >= 500) or (code is not None and code >= 5000):
        c_val = code if code is not None else status_code
        err = RuntimeError(
            f"Kling transient service unavailable ({c_val}): 可灵服务暂时繁忙，请稍后重试"
        )
        return _attach_kling_err_meta(err, status_code=503, code=c_val, request_id=req_id)  # type: ignore[return-value]

    c_label = code if code is not None else status_code
    err = RuntimeError(
        f"可灵 {model_id} 调用失败（{c_label}）{f'：{message}' if message else ''}"
    )
    return _attach_kling_err_meta(
        err,
        status_code=status_code if (status_code and status_code >= 400) else 400,
        code=code,
        request_id=req_id,
    )  # type: ignore[return-value]


async def probe_kling_connection(
    *,
    api_key: str = "",
    access_key: str = "",
    secret_key: str = "",
    base_url: str = DEFAULT_KLING_BASE_URL,
) -> dict[str, Any]:
    """Zero-cost read-only Kling probe via `GET /v1/videos/text2video?pageNum=1&pageSize=1`."""
    checked_at = datetime.now(UTC).isoformat()
    try:
        clean_base = resolve_kling_base_url(base_url)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "invalid_endpoint",
            "auth_mode": "none",
            "detail": str(exc),
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }

    try:
        token, auth_mode = _build_kling_bearer_token(
            api_key=api_key,
            access_key=access_key,
            secret_key=secret_key,
        )
    except (RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "status": "auth_error",
            "auth_mode": "none",
            "detail": str(exc),
            "resolved_base_url": clean_base,
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }

    probe_url = f"{clean_base}/v1/videos/text2video?pageNum=1&pageSize=1"
    try:
        async with httpx.AsyncClient(timeout=12.0, trust_env=False) as client:
            resp = await client.get(
                probe_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status": "unreachable",
            "auth_mode": auth_mode,
            "detail": f"无法连接到快手可灵服务（{clean_base}）：{exc}",
            "resolved_base_url": clean_base,
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }

    try:
        body: Any = resp.json()
    except ValueError:
        body = resp.text

    code = _parse_kling_code(body)
    msg = str(body.get("message") or "").strip() if isinstance(body, dict) else ""

    if resp.status_code in (401, 403) or code in (1000, 1001, 1002, 1003, 1004):
        return {
            "ok": False,
            "status": "auth_error",
            "auth_mode": auth_mode,
            "detail": f"可灵鉴权失败 ({msg or code or f'HTTP {resp.status_code}'})",
            "resolved_base_url": clean_base,
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }
    if resp.status_code == 402 or code in (1100, 1101, 1102):
        return {
            "ok": False,
            "status": "quota_error",
            "auth_mode": auth_mode,
            "detail": "可灵密钥有效，但账户余额或资源包余量不足",
            "resolved_base_url": clean_base,
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }
    if resp.status_code == 429 or code in (1302, 1303):
        return {
            "ok": True,
            "status": "available",
            "auth_mode": auth_mode,
            "detail": "快手可灵 API 连通正常（当前触发并发或频率限制）",
            "resolved_base_url": clean_base,
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }
    if resp.status_code == 200 and code == 0:
        return {
            "ok": True,
            "status": "available",
            "auth_mode": auth_mode,
            "detail": "快手可灵 API 连通正常",
            "resolved_base_url": clean_base,
            "checked_at": checked_at,
            "console_url": KLING_CONSOLE_URL,
        }

    return {
        "ok": False,
        "status": "error",
        "auth_mode": auth_mode,
        "detail": (
            f"可灵探测返回异常（HTTP {resp.status_code}"
            f"{f', code={code}' if code is not None else ''}）"
            f"{f'：{msg}' if msg else ''}"
        ),
        "resolved_base_url": clean_base,
        "checked_at": checked_at,
        "console_url": KLING_CONSOLE_URL,
    }


def normalize_kling_model_id(model_id: str | None) -> str:
    raw = (model_id or "").strip()
    bare = raw.split(":", 1)[1].strip() if ":" in raw else raw
    if not bare:
        return "kling-v3"
    low = bare.lower().replace("_", "-")
    if "omni" in low:
        return "kling-v3-omni"
    if "4.5" in low or "4-5" in low:
        return "kling-4.5-preview"
    if low in ("kling-v3", "kling-3.0", "kling-3"):
        return "kling-v3"
    return bare


def clamp_kling_aspect_ratio(raw_ratio: str | None) -> str:
    clean = str(raw_ratio or "").strip().lower()
    if clean in _KLING_ALLOWED_RATIOS:
        return clean
    return _KLING_RATIO_MAP.get(clean, "16:9")


def _get_ref_images(request: VideoGenerationRequest) -> list[str]:
    vals = (
        getattr(request, "reference_image_urls", None)
        or getattr(request, "reference_images", None)
        or []
    )
    return [str(u).strip() for u in vals if str(u or "").strip()]


def _get_ref_videos(request: VideoGenerationRequest) -> list[str]:
    vals = (
        getattr(request, "reference_video_urls", None)
        or getattr(request, "reference_videos", None)
        or []
    )
    return [str(u).strip() for u in vals if str(u or "").strip()]


class KlingVideoProvider(VideoGenProvider):
    """Kuaishou Kling async video generation provider (`kling-v3`, `kling-v3-omni`, `kling-4.5-preview`)."""

    provider_name = "kling"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop_id: int | None = None

    _current_loop_id = staticmethod(_current_loop_id)

    @contextlib.asynccontextmanager
    async def _borrow_http_client(self) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=20.0), trust_env=False
            ) as temp_client:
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
                timeout=httpx.Timeout(60.0, connect=20.0),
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

    def _read_raw_auth_fields(self) -> tuple[str, str, str, str]:
        api_key = str(getattr(self.settings, "kling_api_key", "") or "").strip()
        access_key = str(getattr(self.settings, "kling_access_key", "") or "").strip()
        secret_key = str(getattr(self.settings, "kling_secret_key", "") or "").strip()
        raw_base = str(
            getattr(self.settings, "kling_base_url", DEFAULT_KLING_BASE_URL)
            or DEFAULT_KLING_BASE_URL
        ).strip()
        base_url = resolve_kling_base_url(raw_base)
        return api_key, access_key, secret_key, base_url

    @staticmethod
    def resolve_mode_and_sound(request: VideoGenerationRequest) -> tuple[str, str]:
        params = dict(request.params or {})
        raw_kmode = str(params.get("kling_mode") or "").strip().lower()
        raw_mode = str(params.get("mode") or "").strip().lower()
        if raw_kmode in ("std", "pro"):
            kling_mode = raw_kmode
        elif raw_mode in ("std", "pro"):
            kling_mode = raw_mode
        else:
            raw_res = str(request.resolution or "").strip().lower()
            kling_mode = (
                "pro" if (not request.draft and raw_res in ("1080p", "2k", "4k")) else "std"
            )

        raw_sound = params.get("sound")
        if raw_sound is not None:
            if raw_sound is True or str(raw_sound).strip().lower() in ("on", "native", "true", "1"):
                sound = "on"
            else:
                sound = "off"
        else:
            sound = "on" if _parse_bool(request.generate_audio, default=True) else "off"
        return kling_mode, sound

    def build_v1_route_and_payload(
        self,
        request: VideoGenerationRequest,
        *,
        override_model_name: str | None = None,
        max_duration_sec: int = 15,
    ) -> tuple[str, dict[str, Any]]:
        """Build Kling V1 `(sub_route, payload)` for `kling-v3`, `kling-v3-omni`, or `kling-4.5-preview` V1 fallback."""
        wire_model = override_model_name or normalize_kling_model_id(request.model_id)
        aspect_ratio = clamp_kling_aspect_ratio(request.ratio)
        kling_mode, sound = self.resolve_mode_and_sound(request)
        params = dict(request.params or {})
        neg_prompt = str(params.get("negative_prompt") or "").strip()
        raw_cfg = params.get("cfg_scale")
        cfg_scale: float | None = None
        if raw_cfg is not None and not isinstance(raw_cfg, bool):
            with contextlib.suppress(TypeError, ValueError):
                cfg_scale = max(0.0, min(1.0, float(raw_cfg)))

        raw_dur = int(request.duration_seconds) if int(request.duration_seconds) > 0 else 5
        dur_str = str(max(3, min(max_duration_sec, raw_dur)))
        ref_imgs = _get_ref_images(request)
        ref_vids = _get_ref_videos(request)

        # 1. Kling 3.0 Omni (`v1/videos/omni-video`)
        if wire_model == "kling-v3-omni":
            for vid_u in ref_vids:
                if vid_u.startswith("data:"):
                    raise ValueError(
                        "可灵 Kling 3.0 Omni 参考视频不支持本地 Base64 内联输入，"
                        "请使用公网可访问的 http(s):// 视频链接或配置对象存储（S3/OSS/TOS）"
                    )
            eff_ref_vids = ref_vids[:1]
            refer_type = (
                "base"
                if str(request.omni_reference_task_type or "").strip().lower() == "edit"
                else "feature"
            )
            max_omni_imgs = 4 if eff_ref_vids else 7
            allow_frame_tags = not (eff_ref_vids and refer_type == "base")
            clean_first = str(request.first_frame_url or "").strip()
            clean_last = str(request.last_frame_url or "").strip()

            image_list: list[dict[str, str]] = []
            if allow_frame_tags:
                first_entry = (
                    {
                        "image_url": _normalize_kling_image_input(clean_first),
                        "type": "first_frame",
                    }
                    if clean_first
                    else None
                )
                if clean_last and clean_first:
                    last_entry: dict[str, str] | None = {
                        "image_url": _normalize_kling_image_input(clean_last),
                        "type": "end_frame",
                    }
                elif clean_last:
                    last_entry = {"image_url": _normalize_kling_image_input(clean_last)}
                else:
                    last_entry = None

                dedup_refs: list[str] = []
                for u in ref_imgs:
                    if u not in (clean_first, clean_last) and u not in dedup_refs:
                        dedup_refs.append(u)

                reserved = (1 if first_entry else 0) + (1 if last_entry else 0)
                kept_refs = dedup_refs[: max(0, max_omni_imgs - reserved)]
                if first_entry is not None:
                    image_list.append(first_entry)
                for u in kept_refs:
                    image_list.append({"image_url": _normalize_kling_image_input(u)})
                if last_entry is not None and len(image_list) < max_omni_imgs:
                    image_list.append(last_entry)
            else:
                dedup_refs = []
                for u in ref_imgs:
                    if u not in dedup_refs:
                        dedup_refs.append(u)
                for u in dedup_refs[:max_omni_imgs]:
                    image_list.append({"image_url": _normalize_kling_image_input(u)})

            payload_omni: dict[str, Any] = {
                "model_name": "kling-v3-omni",
                "prompt": re.sub(
                    r"<{1,3}[A-Za-z0-9_]*>{0,2}$", "", (request.prompt or "").strip()[:2500]
                ).rstrip(),
                "aspect_ratio": aspect_ratio,
                "duration": dur_str,
                "mode": kling_mode,
                "sound": sound,
            }
            if image_list:
                payload_omni["image_list"] = image_list
            if eff_ref_vids:
                payload_omni["video_list"] = [
                    {"video_url": u, "refer_type": refer_type} for u in eff_ref_vids
                ]
            if neg_prompt:
                payload_omni["negative_prompt"] = neg_prompt[:2500]
            return "v1/videos/omni-video", payload_omni

        # 2. Image-to-Video (`v1/videos/image2video`)
        clean_last = str(request.last_frame_url or "").strip()
        non_last_refs = [u for u in ref_imgs if u != clean_last] if clean_last else ref_imgs
        first_img = str(request.first_frame_url or "").strip() or (
            non_last_refs[0] if non_last_refs else ""
        )
        if bool(clean_last) and not bool(first_img):
            raise ValueError(_KLING_LONE_LAST_FRAME_ERR)
        if first_img:
            payload_i2v: dict[str, Any] = {
                "model_name": wire_model,
                "image": _normalize_kling_image_input(first_img),
                "duration": dur_str,
                "mode": kling_mode,
                "sound": sound,
            }
            clean_prompt = (request.prompt or "").strip()[:2500]
            if clean_prompt:
                payload_i2v["prompt"] = clean_prompt
            if clean_last:
                payload_i2v["image_tail"] = _normalize_kling_image_input(clean_last)
            if neg_prompt:
                payload_i2v["negative_prompt"] = neg_prompt[:2500]
            if cfg_scale is not None:
                payload_i2v["cfg_scale"] = cfg_scale
            return "v1/videos/image2video", payload_i2v

        # 3. Pure Text-to-Video (`v1/videos/text2video`)
        payload_t2v: dict[str, Any] = {
            "model_name": wire_model,
            "prompt": (request.prompt or "").strip()[:2500],
            "aspect_ratio": aspect_ratio,
            "duration": dur_str,
            "mode": kling_mode,
            "sound": sound,
        }
        if neg_prompt:
            payload_t2v["negative_prompt"] = neg_prompt[:2500]
        if cfg_scale is not None:
            payload_t2v["cfg_scale"] = cfg_scale
        return "v1/videos/text2video", payload_t2v

    def build_v2_route_and_payload(
        self,
        request: VideoGenerationRequest,
    ) -> tuple[str, str, dict[str, Any]]:
        """Build Kling 4.5 Preview V2 `(create_path, poll_sub_route, payload)`."""
        aspect_ratio = clamp_kling_aspect_ratio(request.ratio)
        kling_mode, sound = self.resolve_mode_and_sound(request)
        raw_dur = int(request.duration_seconds) if int(request.duration_seconds) > 0 else 5
        dur_int = max(3, min(45, raw_dur))

        raw_res = str(request.resolution or "").strip().lower()
        v2_res = "480p" if (request.draft or raw_res == "480p") else "1080p"

        settings_obj: dict[str, Any] = {
            "resolution": v2_res,
            "aspect_ratio": aspect_ratio,
            "duration": dur_int,
            "sound": sound,
        }

        ref_imgs = _get_ref_images(request)
        last_img = str(request.last_frame_url or "").strip()
        non_last_refs = [u for u in ref_imgs if u != last_img] if last_img else ref_imgs
        first_img = str(request.first_frame_url or "").strip() or (
            non_last_refs[0] if non_last_refs else ""
        )
        if bool(last_img) and not bool(first_img):
            raise ValueError(_KLING_LONE_LAST_FRAME_ERR)
        extra_imgs = [u for u in ref_imgs if u and u not in (first_img, last_img)]

        if first_img or last_img or extra_imgs:
            contents: list[dict[str, Any]] = []
            clean_prompt = (request.prompt or "").strip()[:2500]
            if clean_prompt:
                contents.append({"type": "prompt", "text": clean_prompt})
            if first_img:
                contents.append({"type": "first_frame", "url": first_img})
            if last_img:
                contents.append({"type": "last_frame", "url": last_img})
            for extra_u in extra_imgs[:4]:
                contents.append({"type": "reference_image", "url": extra_u})
            return (
                "/image-to-video/kling-4.5-preview",
                "v1/videos/image2video",
                {"contents": contents, "settings": settings_obj},
            )

        return (
            "/text-to-video/kling-4.5-preview",
            "v1/videos/text2video",
            {"prompt": (request.prompt or "").strip()[:2500], "settings": settings_obj},
        )

    async def _post_with_concurrency_backoff(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        payload: dict[str, Any],
        get_bearer_token: Callable[[], str],
        on_progress: ProgressCallback | None,
        cancel_check: Callable[[], Awaitable[bool]] | None,
    ) -> tuple[httpx.Response, Any]:
        """POST to Kling with 6-step backoff on HTTP 429 or Kling concurrency queue codes (1302, 1303)."""
        max_retries = len(_KLING_SUBMIT_BACKOFF_SECONDS)
        for retry_idx in range(max_retries + 1):
            await _raise_if_cancelled(cancel_check)
            token = get_bearer_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接快手可灵视频服务失败：{exc}") from exc

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            code = _parse_kling_code(body)
            is_queue_busy = resp.status_code == 429 or code in (1302, 1303)
            if is_queue_busy and retry_idx < max_retries:
                delay = _KLING_SUBMIT_BACKOFF_SECONDS[retry_idx]
                await _safe_progress(
                    on_progress, 5, "可灵并发队列繁忙，正在自动排队重试..."
                )
                await _sleep_with_cancel(delay, cancel_check)
                continue
            return resp, body

        raise RuntimeError("Kling rate limit (1303): 可灵并发队列重试已达上限")

    async def generate_video(
        self,
        request: VideoGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
        poll_interval_seconds: float = 8.0,
        timeout_seconds: float = 1800.0,
        cancel_check: Callable[[], Awaitable[bool]] | None = None,
        on_task_created: Callable[[str], Awaitable[None]] | None = None,
        resume_task_id: str | None = None,
    ) -> MediaGenerationResult:
        api_key, access_key, secret_key, base_url = self._read_raw_auth_fields()
        current_token, auth_mode = _build_kling_bearer_token(
            api_key=api_key,
            access_key=access_key,
            secret_key=secret_key,
        )
        token_issued_at = time.monotonic()

        def _get_fresh_token() -> str:
            nonlocal current_token, token_issued_at
            if (
                auth_mode == "jwt_ak_sk"
                and (time.monotonic() - token_issued_at) >= _JWT_REFRESH_INTERVAL_SECONDS
            ):
                current_token, _ = _build_kling_bearer_token(
                    api_key=api_key,
                    access_key=access_key,
                    secret_key=secret_key,
                )
                token_issued_at = time.monotonic()
            return current_token

        await _raise_if_cancelled(cancel_check)

        wire_model = normalize_kling_model_id(request.model_id)
        kling_mode, sound = self.resolve_mode_and_sound(request)
        is_45 = wire_model == "kling-4.5-preview"
        max_dur_cap = 45 if is_45 else 15
        requested_dur = max(
            3,
            min(
                max_dur_cap,
                int(request.duration_seconds) if int(request.duration_seconds) > 0 else 5,
            ),
        )

        raw_req_res = str(request.resolution or "").strip().lower()
        served_resolution = (
            ("480p" if (request.draft or raw_req_res == "480p") else "1080p")
            if is_45
            else ("1080p" if kling_mode == "pro" else "720p")
        )

        clean_resume = (resume_task_id or "").strip()
        if clean_resume:
            if ":" in clean_resume:
                route_part, raw_task_id = clean_resume.split(":", 1)
                sub_route = route_part.strip().strip("/")
                if sub_route not in _ALLOWED_KLING_POLL_SUB_ROUTES:
                    raise ValueError(f"无效的可灵视频任务恢复路由：{route_part!r}")
                raw_task_id = raw_task_id.strip()
                if not raw_task_id:
                    raise ValueError("可灵视频恢复任务 ID 不能为空")
            else:
                default_sub, _ = self.build_v1_route_and_payload(
                    request,
                    max_duration_sec=max_dur_cap,
                )
                sub_route = default_sub
                raw_task_id = clean_resume
            vendor_task_id = f"{sub_route}:{raw_task_id}"
        else:
            sub_route = ""
            raw_task_id = ""
            vendor_task_id = ""

        async with self._borrow_http_client() as client:
            submit_req_id: str | None = None
            if clean_resume:
                await _safe_progress(
                    on_progress, 12, f"正在恢复轮询已有快手可灵视频任务 ({vendor_task_id})..."
                )
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(vendor_task_id=vendor_task_id)
            else:
                await _safe_progress(
                    on_progress, 8, f"正在提交快手可灵 {wire_model} 视频异步任务..."
                )
                if is_45:
                    v2_path, poll_sub, v2_payload = self.build_v2_route_and_payload(request)
                    served_resolution = str(
                        (v2_payload.get("settings") or {}).get("resolution") or served_resolution
                    ).lower()
                    create_resp, create_body = await self._post_with_concurrency_backoff(
                        client,
                        f"{base_url}{v2_path}",
                        payload=v2_payload,
                        get_bearer_token=_get_fresh_token,
                        on_progress=on_progress,
                        cancel_check=cancel_check,
                    )
                    v2_code = _parse_kling_code(create_body)
                    if create_resp.status_code == 404 or v2_code == 404:
                        # Dual-route resilience: seamlessly fall back to V1 route with `model_name: "kling-4.5-preview"`
                        v1_sub, v1_payload = self.build_v1_route_and_payload(
                            request,
                            override_model_name="kling-4.5-preview",
                            max_duration_sec=45,
                        )
                        sub_route = v1_sub
                        served_resolution = "1080p" if kling_mode == "pro" else "720p"
                        create_resp, create_body = await self._post_with_concurrency_backoff(
                            client,
                            f"{base_url}/{v1_sub}",
                            payload=v1_payload,
                            get_bearer_token=_get_fresh_token,
                            on_progress=on_progress,
                            cancel_check=cancel_check,
                        )
                    else:
                        sub_route = poll_sub
                else:
                    v1_sub, v1_payload = self.build_v1_route_and_payload(request)
                    sub_route = v1_sub
                    served_resolution = "1080p" if kling_mode == "pro" else "720p"
                    create_resp, create_body = await self._post_with_concurrency_backoff(
                        client,
                        f"{base_url}/{v1_sub}",
                        payload=v1_payload,
                        get_bearer_token=_get_fresh_token,
                        on_progress=on_progress,
                        cancel_check=cancel_check,
                    )

                submit_req_id = _extract_kling_request_id(create_body, create_resp)
                create_code = _parse_kling_code(create_body)
                if create_resp.status_code >= 400 or (
                    create_code is not None and create_code != 0
                ):
                    raise translate_kling_error(
                        create_resp.status_code,
                        create_body,
                        model_id=wire_model,
                        resp=create_resp,
                    )

                data_obj = (
                    create_body.get("data")
                    if isinstance(create_body, dict) and isinstance(create_body.get("data"), dict)
                    else (create_body if isinstance(create_body, dict) else {})
                )
                raw_task_id = str(
                    data_obj.get("task_id")
                    or data_obj.get("id")
                    or (create_body.get("task_id") if isinstance(create_body, dict) else "")
                    or (create_body.get("id") if isinstance(create_body, dict) else "")
                    or ""
                ).strip()
                if not raw_task_id:
                    err_no_tid = RuntimeError(f"快手可灵 {wire_model} 提交成功但未返回 task_id")
                    raise _attach_kling_err_meta(err_no_tid, request_id=submit_req_id)

                vendor_task_id = f"{sub_route}:{raw_task_id}"
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(
                        vendor_task_id=vendor_task_id,
                        vendor_request_id=submit_req_id,
                    )
                if on_task_created is not None:
                    try:
                        await on_task_created(vendor_task_id)
                    except Exception as cb_exc:
                        logger.warning(
                            "on_task_created callback failed for Kling video task %s: %s",
                            vendor_task_id,
                            cb_exc,
                        )

            active_poll_sub = sub_route.strip("/")
            deadline = time.monotonic() + timeout_seconds
            attempt = 0
            running_attempts = 0
            consecutive_poll_errors = 0
            last_req_id: str | None = submit_req_id

            while time.monotonic() < deadline:
                attempt += 1
                await _raise_if_cancelled(cancel_check)
                if not (attempt == 1 and clean_resume):
                    await _sleep_with_cancel(poll_interval_seconds, cancel_check)

                poll_resp: httpx.Response | None = None
                poll_body: Any = None
                while True:
                    await _raise_if_cancelled(cancel_check)
                    poll_headers = {
                        "Authorization": f"Bearer {_get_fresh_token()}",
                        "Accept": "application/json",
                    }
                    poll_url = f"{base_url}/{active_poll_sub}/{quote(raw_task_id, safe='')}"
                    try:
                        poll_resp = await client.get(poll_url, headers=poll_headers)
                        try:
                            poll_body = poll_resp.json()
                        except ValueError:
                            poll_body = poll_resp.text
                        if (
                            is_45
                            and active_poll_sub != "tasks"
                            and (
                                poll_resp.status_code == 404
                                or _parse_kling_code(poll_body) in (404, 1202, 1203)
                            )
                        ):
                            fallback_resp = await client.get(
                                f"{base_url}/tasks/{quote(raw_task_id, safe='')}",
                                headers=poll_headers,
                            )
                            try:
                                fb_body: Any = fallback_resp.json()
                            except ValueError:
                                fb_body = fallback_resp.text
                            if fallback_resp.status_code != 404 and _parse_kling_code(
                                fb_body
                            ) not in (404, 1202, 1203):
                                active_poll_sub = "tasks"
                                poll_resp = fallback_resp
                                poll_body = fb_body
                    except httpx.HTTPError as poll_exc:
                        consecutive_poll_errors += 1
                        if (
                            consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS
                            or time.monotonic() >= deadline
                        ):
                            _attach_kling_err_meta(
                                poll_exc,
                                task_id=vendor_task_id,
                                request_id=last_req_id,
                            )
                            raise
                        backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                        await _sleep_with_cancel(backoff, cancel_check)
                        continue

                    cand_req_id = _extract_kling_request_id(poll_body, poll_resp)
                    if cand_req_id:
                        last_req_id = cand_req_id

                    poll_code = _parse_kling_code(poll_body)
                    if poll_resp.status_code in _TRANSIENT_POLL_HTTP_STATUSES or poll_code in (
                        1302,
                        1303,
                    ):
                        consecutive_poll_errors += 1
                        if (
                            consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS
                            or time.monotonic() >= deadline
                        ):
                            err_trans = translate_kling_error(
                                poll_resp.status_code,
                                poll_body,
                                model_id=wire_model,
                                resp=poll_resp,
                            )
                            raise _attach_kling_err_meta(
                                err_trans,
                                task_id=vendor_task_id,
                                request_id=last_req_id,
                            )
                        backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                        await _sleep_with_cancel(backoff, cancel_check)
                        continue

                    consecutive_poll_errors = 0
                    break
                assert poll_resp is not None

                poll_code = _parse_kling_code(poll_body)
                if poll_resp.status_code >= 400 or (poll_code is not None and poll_code != 0):
                    err_poll = translate_kling_error(
                        poll_resp.status_code,
                        poll_body,
                        model_id=wire_model,
                        resp=poll_resp,
                    )
                    raise _attach_kling_err_meta(
                        err_poll,
                        task_id=vendor_task_id,
                        request_id=last_req_id,
                    )

                data_obj = (
                    poll_body.get("data")
                    if isinstance(poll_body, dict) and isinstance(poll_body.get("data"), dict)
                    else (poll_body if isinstance(poll_body, dict) else {})
                )
                status_str = coerce_enum_str(
                    data_obj.get("task_status") or data_obj.get("status")
                )
                st_low = status_str.lower()

                if st_low in ("succeed", "succeeded", "completed", "success"):
                    task_res = (
                        data_obj.get("task_result")
                        if isinstance(data_obj.get("task_result"), dict)
                        else {}
                    )
                    videos = (
                        task_res.get("videos")
                        if isinstance(task_res.get("videos"), list)
                        else []
                    )
                    first_vid = videos[0] if (videos and isinstance(videos[0], dict)) else {}
                    out_sub = (
                        data_obj.get("output")
                        if isinstance(data_obj.get("output"), dict)
                        else {}
                    )
                    video_url = str(
                        first_vid.get("url")
                        or out_sub.get("video_url")
                        or out_sub.get("url")
                        or data_obj.get("video_url")
                        or ""
                    ).strip()
                    if not video_url:
                        err_no_url = RuntimeError(
                            f"快手可灵 {wire_model} 视频任务 {vendor_task_id} 已成功但未返回视频 URL"
                        )
                        raise _attach_kling_err_meta(
                            err_no_url,
                            task_id=vendor_task_id,
                            request_id=last_req_id,
                        )

                    await _safe_progress(on_progress, 90, "可灵视频生成完成，正在转存至对象存储...")

                    raw_rep_dur = (
                        first_vid.get("duration")
                        or out_sub.get("duration")
                        or data_obj.get("duration")
                        or requested_dur
                    )
                    try:
                        rep_dur = float(raw_rep_dur)
                    except (TypeError, ValueError):
                        rep_dur = float(requested_dur)

                    return MediaGenerationResult(
                        provider=self.provider_name,
                        model_id=request.model_id,
                        media_url=video_url,
                        mime_type="video/mp4",
                        vendor_task_id=vendor_task_id,
                        vendor_request_id=last_req_id,
                        metadata={
                            "vendor_task_id": vendor_task_id,
                            "task_id": raw_task_id,
                            "request_id": last_req_id,
                            "mode": kling_mode,
                            "sound": sound,
                            "resolution": served_resolution,
                            "duration": rep_dur,
                            "duration_seconds": rep_dur,
                            "usage": {
                                "video_duration": rep_dur,
                                "duration": rep_dur,
                                "mode": kling_mode,
                                "sound": sound,
                                "resolution": served_resolution,
                            },
                        },
                    )

                if st_low in ("failed", "fail", "cancelled", "canceled", "expired"):
                    fail_msg = str(
                        data_obj.get("task_status_msg")
                        or data_obj.get("error")
                        or data_obj.get("message")
                        or status_str
                    ).strip()
                    fail_low = fail_msg.lower()
                    if any(
                        kw in fail_low
                        for kw in ("risk", "sensitive", "content", "policy", "审核", "违规", "1301")
                    ):
                        err_term = RuntimeError(
                            "Kling content_filter moderation (1301): "
                            f"可灵视频任务 {vendor_task_id} 触发安全审核（{fail_msg}）"
                        )
                    else:
                        err_term = RuntimeError(
                            f"快手可灵 {wire_model} 视频任务 {vendor_task_id} 失败：{fail_msg}"
                        )
                    err_term._vendor_task_terminal = True  # type: ignore[attr-defined]
                    raise _attach_kling_err_meta(
                        err_term,
                        task_id=vendor_task_id,
                        request_id=last_req_id,
                    )

                if on_progress:
                    if st_low in ("submitted", "queued", "pending", ""):
                        est = min(25, 10 + attempt * 2)
                        await _safe_progress(
                            on_progress, est, f"可灵排队中 ({status_str or 'submitted'})..."
                        )
                    else:
                        running_attempts += 1
                        est = min(85, 25 + running_attempts * 3)
                        await _safe_progress(on_progress, est, "可灵视频渲染中...")

            timeout_err = VendorPollingTimeoutError(
                f"快手可灵 {wire_model} 视频任务 {vendor_task_id} 超时（>{int(timeout_seconds)}s）",
                vendor_task_id=vendor_task_id,
                elapsed_seconds=timeout_seconds,
            )
            raise _attach_kling_err_meta(
                timeout_err,
                task_id=vendor_task_id,
                request_id=last_req_id,
            )
