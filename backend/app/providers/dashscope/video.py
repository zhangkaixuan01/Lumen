"""Alibaba Cloud Bailian (Model Studio) HappyWan Video Generation provider.

Implements HappyWan (`happywan` & `happywan-prime`) async video synthesis over
workspace-specific regional MaaS endpoints:
  - Create: `POST https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis`
  - Poll:   `GET  https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1/tasks/{task_id}`

Supports text-to-video, first/last frame control, omni-modal reference-to-video
(up to 50 reference images, 10 reference videos, 10 reference audios), video edit,
video extend, native audio generation, last-frame extraction, and 2~45s durations.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import ipaddress
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

import httpx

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
from app.providers.dashscope.audio import (
    DEFAULT_DASHSCOPE_AUDIO_BASE_URL,
    resolve_dashscope_audio_base_url,
)
from app.services.usage_audit import notify_current_audit_vendor_ids

BAILIAN_CONSOLE_URL = "https://bailian.console.aliyun.com/"
DEFAULT_DASHSCOPE_REGION = "cn-beijing"
HAPPYWAN_SYNTHESIS_PATH = "/api/v1/services/aigc/video-generation/video-synthesis"
WAN_S2V_SYNTHESIS_PATH = "/api/v1/services/aigc/image2video/video-synthesis"
HAPPYWAN_TASK_PATH_PREFIX = "/api/v1/tasks"
DASHSCOPE_UPLOADS_PATH = "/api/v1/uploads"
_MAX_WAN_S2V_AUDIO_BYTES = 15 * 1024 * 1024
_MAX_WAN_S2V_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_DASHSCOPE_VIDEO_BYTES = 100 * 1024 * 1024
_INLINE_DATA_URI_UPLOAD_THRESHOLD_BYTES = 7 * 1024 * 1024

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_MAX_CONSECUTIVE_POLL_ERRORS = 10
_TRANSIENT_POLL_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


HAPPYWAN_MODELS: tuple[tuple[str, str], ...] = (
    ("happywan", "HappyWan"),
    ("happywan-prime", "HappyWan Prime"),
)

HAPPYWAN_ALLOWED_RATIOS = frozenset({"adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"})
HAPPYWAN_RESOLUTION_MAP: dict[str, str] = {
    "480p": "480P",
    "720p": "720P",
    "1080p": "1080P",
    "4k": "1080P",
}
_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,127}$")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?$")
_GENERIC_DASHSCOPE_HOSTS = frozenset(
    {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com",
    }
)


def _assert_official_maas_host(hostname: str) -> str:
    host_low = (hostname or "").strip().lower().rstrip(".")
    _assert_safe_host(host_low)
    if host_low in _GENERIC_DASHSCOPE_HOSTS:
        raise ValueError(
            "HappyWan 不支持通用 dashscope.aliyuncs.com 域名，请改用百炼业务空间 ID"
            "（如 llm-xxxx）或专属域名（https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
        )
    labels = host_low.split(".")
    if (
        not host_low.endswith(".maas.aliyuncs.com")
        or len(labels) < 5
        or any(not _HOST_LABEL_RE.fullmatch(lbl) for lbl in labels)
    ):
        raise ValueError(
            "阿里云百炼专属域名必须为 *.maas.aliyuncs.com 格式"
            "（如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com），或直接填写业务空间 ID（如 llm-xxxx）"
        )
    return host_low


def _assert_safe_host(hostname: str) -> None:
    host_low = (hostname or "").strip().lower().rstrip(".")
    if not host_low or host_low in ("localhost", "localhost.localdomain"):
        raise ValueError("百炼专属域名不能指向本机地址")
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
        raise ValueError("百炼专属域名不能指向内网或保留 IP 地址")


def resolve_dashscope_base_url(
    raw_endpoint_or_workspace: str | None,
    *,
    default_region: str = DEFAULT_DASHSCOPE_REGION,
) -> str:
    """Normalize a Bailian Workspace ID, hostname, or full endpoint URL into `https://host[:port]`.

    Accepts any of:
    - Workspace ID: `llm-xxxxxxxxxxxx` -> `https://llm-xxxxxxxxxxxx.cn-beijing.maas.aliyuncs.com`
    - Hostname:     `llm-xxxx.cn-beijing.maas.aliyuncs.com` -> `https://llm-xxxx.cn-beijing.maas.aliyuncs.com`
    - Full URL:     `https://llm-xxxx.ap-southeast-1.maas.aliyuncs.com/api/v1/...` -> origin only
    """
    raw = str(raw_endpoint_or_workspace or "").strip()
    if not raw:
        return ""

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.hostname:
            raise ValueError(
                "阿里云百炼专属域名格式无效，请填写业务空间 ID（如 llm-xxxx）"
                "或完整专属域名（如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
            )
        host_low = _assert_official_maas_host(parsed.hostname)
        if parsed.scheme != "https":
            raise ValueError("阿里云百炼专属域名仅支持 https:// 协议")
        if parsed.port is not None and parsed.port != 443:
            raise ValueError("阿里云百炼专属域名不支持自定义端口")
        return f"https://{host_low}"

    if "." in raw or "/" in raw:
        parsed = urlparse(f"https://{raw.lstrip('/')}")
        if not parsed.hostname or "." not in parsed.hostname:
            raise ValueError(
                "阿里云百炼专属域名格式无效，请填写业务空间 ID（如 llm-xxxx）"
                "或完整专属域名（如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
            )
        host_low = _assert_official_maas_host(parsed.hostname)
        if parsed.port is not None and parsed.port != 443:
            raise ValueError("阿里云百炼专属域名不支持自定义端口")
        return f"https://{host_low}"

    if not _WORKSPACE_ID_RE.fullmatch(raw):
        raise ValueError(
            "阿里云百炼业务空间 ID 格式无效（示例：llm-xxxxxxxxxxxx，"
            "或直接填写 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
        )
    region = (default_region or DEFAULT_DASHSCOPE_REGION).strip().lower()
    return f"https://{raw}.{region}.maas.aliyuncs.com"


def is_generic_dashscope_host(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").strip().lower()
    return host in _GENERIC_DASHSCOPE_HOSTS


def _resolve_regional_generic_dashscope_host(base_url: str | None) -> str:
    low = (base_url or "").strip().lower()
    if "ap-southeast" in low or "dashscope-intl" in low:
        return "https://dashscope-intl.aliyuncs.com"
    if ".us-" in low or "dashscope-us" in low:
        return "https://dashscope-us.aliyuncs.com"
    return DEFAULT_DASHSCOPE_AUDIO_BASE_URL


def _decoded_data_uri_exceeds(data_uri: str, max_bytes: int) -> bool:
    clean = (data_uri or "").strip()
    if not clean.startswith("data:") or ";base64," not in clean:
        return False
    _, b64_part = clean.split(";base64,", 1)
    compact = "".join(b64_part.split())
    # Fast upper-bound check before allocating decoded bytes
    if (len(compact) * 3) // 4 <= max_bytes:
        return False
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return True
    return len(decoded) > max_bytes


def _payload_has_oss_url(payload: dict[str, Any]) -> bool:
    inp = payload.get("input")
    if not isinstance(inp, dict):
        return False
    for k in ("image_url", "audio_url", "video_url", "first_frame_url", "last_frame_url"):
        val = inp.get(k)
        if isinstance(val, str) and val.strip().lower().startswith("oss://"):
            return True
    media = inp.get("media")
    if isinstance(media, list):
        for item in media:
            if (
                isinstance(item, dict)
                and str(item.get("url") or "").strip().lower().startswith("oss://")
            ):
                return True
    return False


def _bare_dashscope_model(model_id: str | None) -> str:
    raw = (model_id or "").strip()
    if ":" in raw:
        return raw.split(":", 1)[1].strip()
    return raw


def _is_happywan_model(model_id: str | None) -> bool:
    bare = _bare_dashscope_model(model_id).lower().replace("_", "-")
    return not bare or bare.startswith("happywan") or bare.startswith("happy-wan")


def _is_wan3_video_model(model_id: str | None) -> bool:
    bare = _bare_dashscope_model(model_id).lower().replace("_", "-")
    return bare.startswith(("wan3.0-video", "wan-3.0-video", "wan3-video"))


def _is_wan2_2_s2v_model(model_id: str | None) -> bool:
    bare = _bare_dashscope_model(model_id).lower().replace("_", "-")
    return bare in ("wan2.2-s2v", "wan-2.2-s2v", "wan2-2-s2v") or "s2v" in bare


def _get_req_ref_images(req: VideoGenerationRequest) -> list[str]:
    vals = getattr(req, "reference_image_urls", None) or getattr(req, "reference_images", None) or []
    return [str(u).strip() for u in vals if str(u or "").strip()]


def _get_req_ref_videos(req: VideoGenerationRequest) -> list[str]:
    vals = getattr(req, "reference_video_urls", None) or getattr(req, "reference_videos", None) or []
    return [str(u).strip() for u in vals if str(u or "").strip()]


def _get_req_ref_audios(req: VideoGenerationRequest) -> list[str]:
    vals = getattr(req, "reference_audio_urls", None) or getattr(req, "reference_audios", None) or []
    return [str(u).strip() for u in vals if str(u or "").strip()]


def resolve_dashscope_flexible_base_url(
    raw_endpoint_or_workspace: str | None,
    *,
    default_region: str = DEFAULT_DASHSCOPE_REGION,
) -> str:
    """Resolve Bailian base URL with fallback to `https://dashscope.aliyuncs.com` when blank.

    - Configured Workspace ID / `*.maas.aliyuncs.com` -> `https://{ws}.{region}.maas.aliyuncs.com`
    - Blank / generic `dashscope.aliyuncs.com` -> `https://dashscope.aliyuncs.com` (SSRF-validated)
    """
    raw = str(raw_endpoint_or_workspace or "").strip()
    if not raw:
        return resolve_dashscope_audio_base_url(None, default_region=default_region)
    try:
        cand = resolve_dashscope_audio_base_url(raw, default_region=default_region)
    except ValueError:
        return resolve_dashscope_base_url(raw, default_region=default_region)
    if is_generic_dashscope_host(cand):
        return cand
    return resolve_dashscope_base_url(raw, default_region=default_region)


def translate_dashscope_error(
    status_code: int | None,
    body: Any,
    *,
    model_id: str = "happywan",
    base_url: str = "",
) -> RuntimeError:
    """Translate Bailian / DashScope HTTP or task errors into actionable Chinese guidance."""
    code = ""
    message = ""
    if isinstance(body, dict):
        err_obj = body.get("error") if isinstance(body.get("error"), dict) else {}
        output = body.get("output") if isinstance(body.get("output"), dict) else {}
        code = str(body.get("code") or err_obj.get("code") or output.get("code") or "").strip()
        message = str(body.get("message") or err_obj.get("message") or output.get("message") or "").strip()
    elif isinstance(body, str):
        message = body.strip()[:300]

    code_low = code.lower()
    msg_low = message.lower()
    combined_low = f"{code_low} {msg_low}"
    bare_model = _bare_dashscope_model(model_id) or "happywan"
    detail_suffix = (
        f"（{code}: {message}）"
        if (code and message)
        else (f"（{message or code}）" if (message or code) else "")
    )

    if _is_happywan_model(bare_model):
        if is_generic_dashscope_host(base_url) or "maas.aliyuncs.com" in msg_low or "workspace" in msg_low:
            if status_code in (400, 403, 404) or "not support" in msg_low or "invalid" in code_low:
                return RuntimeError(
                    f"HappyWan（{bare_model}）需使用百炼业务空间专属域名"
                    "（如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com），"
                    f"不支持通用 dashscope.aliyuncs.com 域名，请在「个人设置 → 模型服务」核对配置{detail_suffix}"
                )
    elif _is_wan3_video_model(bare_model):
        is_domain_or_model_err = (
            "maas.aliyuncs.com" in msg_low
            or "workspace" in msg_low
            or (
                is_generic_dashscope_host(base_url)
                and (
                    status_code in (403, 404)
                    or (
                        status_code in (400, None)
                        and any(
                            k in combined_low
                            for k in (
                                "model",
                                "not exist",
                                "not found",
                                "notfound",
                                "not support",
                                "unsupported",
                                "domain",
                                "endpoint",
                                "workspace",
                                "maas",
                                "accessdenied",
                                "invalidurl",
                            )
                        )
                    )
                )
            )
        )
        if is_domain_or_model_err:
            return RuntimeError(
                f"万相 {bare_model} 需要配置阿里云百炼业务空间专属域名"
                "（请在「个人设置 → 模型服务」填写百炼业务空间 ID，"
                "如 llm-xxxx，对应 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
                f"{detail_suffix}"
            )
    elif "maas.aliyuncs.com" in msg_low or "workspace" in msg_low:
        return RuntimeError(
            f"阿里云百炼模型 {bare_model} 需要配置百炼业务空间 ID（如 llm-xxxx），"
            f"请在「个人设置 → 模型服务」补充配置后重试{detail_suffix}"
        )
    if status_code == 401 or "invalidapikey" in code_low or "unauthorized" in code_low:
        return RuntimeError(
            "阿里云百炼 API Key 无效或与当前业务空间地域不匹配，"
            f"请在「个人设置 → 模型服务」核对 API Key 与业务空间域名{detail_suffix}"
        )
    if status_code == 402 or "arrearage" in code_low or "quota" in code_low or "insufficient" in msg_low:
        return RuntimeError(f"阿里云百炼账户余额不足或额度已耗尽{detail_suffix}")
    if "datainspection" in code_low or "inappropriate" in msg_low or "sensitive" in msg_low:
        return RuntimeError(f"提示词或参考素材未通过阿里云内容安全审核，请调整描述后重试{detail_suffix}")
    if "synchronous" in msg_low:
        return RuntimeError(f"阿里云百炼视频接口仅支持异步调用{detail_suffix}")
    if "accessdenied" in code_low or "modelnotfound" in code_low or status_code == 403:
        return RuntimeError(
            f"当前百炼业务空间暂未开通 {model_id} 或无调用权限，"
            f"请前往阿里云百炼控制台确认模型权限与地域一致{detail_suffix}"
        )
    if status_code is not None:
        return RuntimeError(f"阿里云百炼 {model_id} 调用失败（HTTP {status_code}）{detail_suffix}")
    return RuntimeError(f"阿里云百炼 {model_id} 任务失败{detail_suffix}")


def _attach_vendor_ids(
    err: Exception,
    *,
    task_id: str | None = None,
    request_id: str | None = None,
) -> Exception:
    try:
        if task_id:
            err.vendor_task_id = task_id  # type: ignore[attr-defined]
        if request_id:
            err.vendor_request_id = request_id  # type: ignore[attr-defined]
    except Exception:
        pass
    return err


def _extract_dashscope_request_id(body: Any, resp: Any = None) -> str | None:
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


async def upload_data_uri_to_dashscope_oss(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    base_url: str,
    model: str,
    data_uri: str,
    default_ext: str = ".png",
) -> str:
    """Upload a `data:<mime>;base64,...` payload to DashScope temporary OSS (`oss://...`)."""
    clean_uri = (data_uri or "").strip()
    if not clean_uri.startswith("data:") or ";base64," not in clean_uri:
        raise ValueError("DashScope 临时存储上传仅支持标准 Base64 Data URI")
    bare_m = _bare_dashscope_model(model)
    if _is_wan2_2_s2v_model(bare_m):
        model_label = "万相 Wan 2.2 数字人口型"
    elif _is_wan3_video_model(bare_m):
        model_label = f"万相 {bare_m}"
    elif _is_happywan_model(bare_m):
        model_label = f"HappyWan（{bare_m or 'happywan'}）"
    else:
        model_label = f"阿里云百炼 {bare_m or model}"

    header_part, b64_part = clean_uri.split(";base64,", 1)
    mime_type = header_part[5:].split(";", 1)[0].strip().lower() or "application/octet-stream"
    try:
        raw_bytes = base64.b64decode("".join(b64_part.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{model_label}输入素材 Base64 编码无效") from exc
    if not raw_bytes:
        raise ValueError(f"{model_label}输入素材内容为空")

    ext_clean = default_ext if default_ext.startswith(".") else f".{default_ext}"
    is_video_payload = mime_type.startswith("video/") or ext_clean.lower() in (
        ".mp4",
        ".mov",
        ".webm",
        ".avi",
    )
    is_audio_payload = not is_video_payload and (
        mime_type.startswith("audio/")
        or ext_clean.lower()
        in (
            ".mp3",
            ".wav",
            ".m4a",
            ".ogg",
            ".flac",
            ".aac",
        )
    )
    if is_video_payload and len(raw_bytes) > _MAX_DASHSCOPE_VIDEO_BYTES:
        raise ValueError(f"{model_label}参考视频体积超出 100MB 限制，请裁剪或压缩视频后重试")
    if is_audio_payload and len(raw_bytes) >= _MAX_WAN_S2V_AUDIO_BYTES:
        raise ValueError(f"{model_label}参考音频体积必须小于 15MB，请裁剪或压缩音频后重试")
    if not is_video_payload and not is_audio_payload and len(raw_bytes) > _MAX_WAN_S2V_IMAGE_BYTES:
        img_noun = "人像图片" if _is_wan2_2_s2v_model(bare_m) else "参考图片"
        raise ValueError(f"{model_label}{img_noun}体积超出 20MB 限制，请压缩图片后重试")

    mime_ext_map = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
        "image/gif": ".gif",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/wave": ".wav",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/m4a": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/ogg": ".ogg",
        "audio/flac": ".flac",
        "audio/aac": ".aac",
        "video/mp4": ".mp4",
        "video/quicktime": ".mov",
        "video/webm": ".webm",
        "video/x-msvideo": ".avi",
    }
    ext = mime_ext_map.get(mime_type, ext_clean)

    policy_host = (
        base_url
        if is_generic_dashscope_host(base_url)
        else _resolve_regional_generic_dashscope_host(base_url)
    )
    policy_url = (
        f"{policy_host}{DASHSCOPE_UPLOADS_PATH}?action=getPolicy&model={quote(model, safe='-._~')}"
    )
    try:
        policy_resp = await client.get(
            policy_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"获取阿里云百炼临时存储上传凭证失败：{exc}") from exc

    try:
        policy_body: Any = policy_resp.json()
    except ValueError:
        policy_body = policy_resp.text

    if policy_resp.status_code >= 400 or not isinstance(policy_body, dict):
        raise translate_dashscope_error(
            policy_resp.status_code,
            policy_body,
            model_id=model,
            base_url=policy_host,
        )

    data = policy_body.get("data")
    if not isinstance(data, dict) or not data.get("upload_host") or not data.get("upload_dir"):
        raise RuntimeError("阿里云百炼临时存储策略响应缺少 upload_host 或 upload_dir 字段")

    upload_host = str(data["upload_host"]).strip()
    parsed_up = urlparse(upload_host)
    up_host_low = (parsed_up.hostname or "").strip().lower().rstrip(".")
    if (
        parsed_up.scheme != "https"
        or not up_host_low
        or not up_host_low.endswith(".aliyuncs.com")
        or parsed_up.port not in (None, 443)
    ):
        raise RuntimeError(f"阿里云百炼返回了无效的临时上传地址：{upload_host[:120]}")
    _assert_safe_host(up_host_low)

    upload_dir = str(data["upload_dir"]).strip().strip("/")
    key = f"{upload_dir}/{uuid.uuid4().hex}{ext}"
    form_fields = {
        "OSSAccessKeyId": str(data.get("oss_access_key_id") or ""),
        "Signature": str(data.get("signature") or ""),
        "policy": str(data.get("policy") or ""),
        "x-oss-object-acl": str(data.get("x_oss_object_acl") or "private"),
        "x-oss-forbid-overwrite": str(data.get("x_oss_forbid_overwrite") or "true"),
        "key": key,
        "success_action_status": "200",
    }
    try:
        up_resp = await client.post(
            upload_host,
            data=form_fields,
            files={"file": (f"upload{ext}", raw_bytes, mime_type)},
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"上传媒体素材至阿里云百炼临时 OSS 失败：{exc}") from exc

    if up_resp.status_code not in (200, 201, 204):
        raise RuntimeError(
            f"上传媒体素材至阿里云百炼临时 OSS 失败（HTTP {up_resp.status_code}）：{up_resp.text[:240]}"
        )
    return f"oss://{key}"


class DashScopeVideoProvider(VideoGenProvider):
    """Async video generation provider for Alibaba Cloud Bailian HappyWan."""

    provider_name = "dashscope"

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
            or (self._http_client_loop_id is not None and loop_id is not None and self._http_client_loop_id != loop_id)
        ):
            old_cli, old_loop_id = self._http_client, self._http_client_loop_id
            self._http_client = _ORIG_HTTPX_ASYNC_CLIENT(
                timeout=httpx.Timeout(60.0, connect=20.0),
                trust_env=False,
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
        """Close the pooled HTTP client held by this provider instance."""
        cli = self._http_client
        self._http_client = None
        self._http_client_loop_id = None
        await _close_client_safely(cli)

    def _resolve_credentials(self) -> tuple[str, str]:
        api_key = (self.settings.dashscope_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中配置你的百炼 API Key 与业务空间专属域名"
            )
        base_url = resolve_dashscope_base_url(self.settings.dashscope_base_url)
        if not base_url:
            raise RuntimeError(
                "未配置阿里云百炼业务空间 ID 或专属域名（HappyWan 必须使用 "
                "https://{WorkspaceId}.{region}.maas.aliyuncs.com），请先在「个人设置 → 模型服务」中填写"
            )
        if is_generic_dashscope_host(base_url):
            raise RuntimeError(
                "HappyWan 不支持通用 dashscope.aliyuncs.com 域名，请在「个人设置 → 模型服务」填写"
                "百炼业务空间 ID（如 llm-xxxx）或专属域名（https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）"
            )
        return api_key, base_url

    def _resolve_credentials_for_model(self, model_id: str) -> tuple[str, str]:
        if _is_happywan_model(model_id):
            return self._resolve_credentials()
        api_key = (self.settings.dashscope_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中配置你的百炼 API Key"
            )
        base_url = resolve_dashscope_flexible_base_url(self.settings.dashscope_base_url)
        return api_key, base_url

    async def _upload_data_uri_to_dashscope_oss(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str,
        base_url: str,
        model: str,
        data_uri: str,
        default_ext: str = ".png",
    ) -> str:
        """Upload a `data:<mime>;base64,...` payload to DashScope temporary OSS (`oss://...`)."""
        return await upload_data_uri_to_dashscope_oss(
            client,
            api_key=api_key,
            base_url=base_url,
            model=model,
            data_uri=data_uri,
            default_ext=default_ext,
        )

    def build_create_payload(
        self,
        req: VideoGenerationRequest,
        *,
        resolved_s2v_image_url: str | None = None,
        resolved_s2v_audio_url: str | None = None,
        resolved_first_frame_url: str | None = None,
        resolved_last_frame_url: str | None = None,
        resolved_ref_image_urls: list[str] | None = None,
        resolved_ref_video_urls: list[str] | None = None,
        resolved_ref_audio_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Build official Bailian `video-synthesis` JSON request body (`happywan*`, `wan3.0-video*`, `wan2.2-s2v`)."""
        bare_model = _bare_dashscope_model(req.model_id)
        ref_imgs = (
            list(resolved_ref_image_urls)
            if resolved_ref_image_urls is not None
            else _get_req_ref_images(req)
        )
        ref_vids = (
            list(resolved_ref_video_urls)
            if resolved_ref_video_urls is not None
            else _get_req_ref_videos(req)
        )
        ref_auds = (
            list(resolved_ref_audio_urls)
            if resolved_ref_audio_urls is not None
            else _get_req_ref_audios(req)
        )
        eff_first_frame = (
            resolved_first_frame_url
            if resolved_first_frame_url is not None
            else req.first_frame_url
        )
        eff_last_frame = (
            resolved_last_frame_url
            if resolved_last_frame_url is not None
            else req.last_frame_url
        )

        # --- Dedicated Branch: Wan 2.2 S2V (Digital Human Lip-Sync) ---
        if _is_wan2_2_s2v_model(bare_model):
            img_u = str(
                resolved_s2v_image_url
                or req.first_frame_url
                or (ref_imgs[0] if ref_imgs else "")
                or ""
            ).strip()
            aud_u = str(
                resolved_s2v_audio_url or (ref_auds[0] if ref_auds else "") or ""
            ).strip()
            if not img_u or not aud_u:
                raise ValueError("万相 Wan 2.2 数字人口型需要同时连接 1 张人像图片与 1 段人声音频")
            raw_res = "480p" if req.draft else str(req.resolution or "720p").strip().lower()
            s2v_res = "480P" if raw_res == "480p" else "720P"
            return {
                "model": "wan2.2-s2v",
                "input": {
                    "image_url": img_u,
                    "audio_url": aud_u,
                },
                "parameters": {
                    "resolution": s2v_res,
                },
            }

        is_wan3 = _is_wan3_video_model(bare_model)
        if is_wan3:
            wire_model = "wan3.0-video-prime" if "prime" in bare_model.lower() else "wan3.0-video"
            max_imgs, max_vids, max_auds = 10, 5, 5
            max_dur_sec = 30
            max_prompt_chars = 20_000
            model_display = f"万相 {wire_model}"
        else:
            wire_model = bare_model or req.model_id
            max_imgs, max_vids, max_auds = 50, 10, 10
            max_dur_sec = 45
            max_prompt_chars = 25_000
            model_display = "HappyWan"

        media: list[dict[str, str]] = []
        has_frame_roles = bool(eff_first_frame or eff_last_frame)

        if has_frame_roles:
            if eff_first_frame:
                media.append({"type": "first_frame", "url": eff_first_frame})
            if eff_last_frame:
                media.append({"type": "last_frame", "url": eff_last_frame})
        else:
            for img_url in ref_imgs[:max_imgs]:
                if img_url:
                    media.append({"type": "reference_image", "url": img_url})
            for vid_url in ref_vids[:max_vids]:
                if vid_url:
                    media.append({"type": "reference_video", "url": vid_url})
            for aud_url in ref_auds[:max_auds]:
                if aud_url:
                    media.append({"type": "reference_audio", "url": aud_url})

        has_any_refs = bool(
            not has_frame_roles and (ref_imgs or ref_vids or ref_auds)
        )

        # Normalize resolution to uppercase (`480P` / `720P` / `1080P`)
        if req.draft:
            resolution = "480P"
        else:
            raw_res = str(req.resolution or "720p").strip().lower()
            resolution = HAPPYWAN_RESOLUTION_MAP.get(raw_res, "720P")

        ratio = str(req.ratio or "adaptive").strip()
        if ratio not in HAPPYWAN_ALLOWED_RATIOS:
            ratio = "adaptive"

        raw_dur = int(req.duration_seconds)
        duration = -1 if raw_dur == -1 else max(2, min(max_dur_sec, raw_dur))

        req_task_type = req.omni_reference_task_type
        if has_frame_roles:
            # Official Bailian contract: first_frame/last_frame MUST use reference_task_type="auto"
            ref_task_type = "auto"
            ratio = "adaptive"
        elif req_task_type == "edit":
            if not ref_vids:
                raise ValueError(f"{model_display} 视频编辑模式需要至少 1 段参考视频（reference_video）")
            ref_task_type = "edit"
            ratio = "adaptive"
            duration = -1
        elif req_task_type == "extend":
            if not ref_vids:
                raise ValueError(f"{model_display} 视频延长模式需要至少 1 段参考视频（reference_video）")
            ref_task_type = "extend"
            ratio = "adaptive"
        elif req_task_type == "reference" and has_any_refs:
            ref_task_type = "reference"
        else:
            ref_task_type = "auto"

        input_obj: dict[str, Any] = {}
        clean_prompt = (req.prompt or "").strip()[:max_prompt_chars]
        if clean_prompt:
            input_obj["prompt"] = clean_prompt
        if media:
            input_obj["media"] = media
        if not input_obj:
            raise ValueError(f"{model_display} 视频生成需要提供提示词或参考素材")

        parameters: dict[str, Any] = {
            "reference_task_type": ref_task_type,
            "resolution": resolution,
            "ratio": ratio,
            "duration": duration,
            "audio": _parse_bool(req.generate_audio, default=True),
            "watermark": _parse_bool(req.watermark, default=False),
            "return_last_frame": _parse_bool(req.return_last_frame, default=False),
        }

        raw_seed = req.params.get("seed")
        if raw_seed is not None and not isinstance(raw_seed, bool):
            try:
                parameters["seed"] = int(raw_seed)
            except (TypeError, ValueError):
                pass
        if req.params.get("prompt_extend") is not None:
            parameters["prompt_extend"] = _parse_bool(req.params["prompt_extend"], default=True)
        neg_prompt = str(req.params.get("negative_prompt") or "").strip()[:500]
        if neg_prompt:
            parameters["negative_prompt"] = neg_prompt
        shot_type = str(req.params.get("shot_type") or "").strip().lower()
        if shot_type in ("single", "multi"):
            parameters["shot_type"] = shot_type

        return {
            "model": wire_model,
            "input": input_obj,
            "parameters": parameters,
        }

    async def generate_video(
        self,
        req: VideoGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
        poll_interval_seconds: float = 10.0,
        timeout_seconds: float = 1800.0,
        cancel_check: Callable[[], Awaitable[bool]] | None = None,
        on_task_created: Callable[[str], Awaitable[None]] | None = None,
        resume_task_id: str | None = None,
    ) -> MediaGenerationResult:
        api_key, base_url = self._resolve_credentials_for_model(req.model_id)
        await _raise_if_cancelled(cancel_check)

        is_s2v = _is_wan2_2_s2v_model(req.model_id)
        synthesis_path = WAN_S2V_SYNTHESIS_PATH if is_s2v else HAPPYWAN_SYNTHESIS_PATH
        create_url = f"{base_url}{synthesis_path}"
        clean_resume_id = (resume_task_id or "").strip()
        poll_base_url = base_url

        if clean_resume_id and "|" in clean_resume_id:
            host_part, raw_tid_part = clean_resume_id.split("|", 1)
            if raw_tid_part.strip():
                try:
                    poll_base_url = resolve_dashscope_flexible_base_url(host_part)
                    clean_resume_id = raw_tid_part.strip()
                except ValueError:
                    clean_resume_id = raw_tid_part.strip()

        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-DashScope-Async": "enable",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        async with self._borrow_http_client() as client:
            submit_request_id: str | None = None
            if clean_resume_id:
                task_id = clean_resume_id
                await _safe_progress(
                    on_progress, 12, f"正在恢复轮询已有阿里云百炼视频任务 ({task_id})..."
                )
                try:
                    await notify_current_audit_vendor_ids(vendor_task_id=task_id)
                except Exception as audit_exc:
                    logger.debug(
                        "Audit vendor ID notification skipped for resumed DashScope video task %s: %s",
                        task_id,
                        audit_exc,
                    )
            else:
                resolved_s2v_img: str | None = None
                resolved_s2v_aud: str | None = None
                resolved_first_frame: str | None = None
                resolved_last_frame: str | None = None
                resolved_ref_imgs: list[str] | None = None
                resolved_ref_vids: list[str] | None = None
                resolved_ref_auds: list[str] | None = None
                if is_s2v:
                    ref_imgs = _get_req_ref_images(req)
                    ref_auds = _get_req_ref_audios(req)
                    raw_img_u = str(
                        req.first_frame_url or (ref_imgs[0] if ref_imgs else "") or ""
                    ).strip()
                    raw_aud_u = str((ref_auds[0] if ref_auds else "") or "").strip()
                    if not raw_img_u or not raw_aud_u:
                        raise ValueError("万相 Wan 2.2 数字人口型需要同时连接 1 张人像图片与 1 段人声音频")
                    if raw_img_u.startswith("data:"):
                        await _safe_progress(
                            on_progress, 5, "正在上传人像图片至阿里云百炼临时存储..."
                        )
                        resolved_s2v_img = await self._upload_data_uri_to_dashscope_oss(
                            client,
                            api_key=api_key,
                            base_url=base_url,
                            model="wan2.2-s2v",
                            data_uri=raw_img_u,
                            default_ext=".png",
                        )
                    else:
                        resolved_s2v_img = raw_img_u
                    if raw_aud_u.startswith("data:"):
                        await _safe_progress(
                            on_progress, 6, "正在上传驱动音频至阿里云百炼临时存储..."
                        )
                        resolved_s2v_aud = await self._upload_data_uri_to_dashscope_oss(
                            client,
                            api_key=api_key,
                            base_url=base_url,
                            model="wan2.2-s2v",
                            data_uri=raw_aud_u,
                            default_ext=".wav",
                        )
                    else:
                        resolved_s2v_aud = raw_aud_u
                else:
                    bare_non_s2v = _bare_dashscope_model(req.model_id)
                    is_wan3_ns = _is_wan3_video_model(bare_non_s2v)
                    upload_wire_model = (
                        ("wan3.0-video-prime" if "prime" in bare_non_s2v.lower() else "wan3.0-video")
                        if is_wan3_ns
                        else (bare_non_s2v or "happywan")
                    )
                    max_imgs_ns, max_vids_ns, max_auds_ns = (
                        (10, 5, 5) if is_wan3_ns else (50, 10, 10)
                    )
                    uploaded_cache: dict[str, str] = {}

                    async def _maybe_upload_non_s2v(
                        raw_u: str | None,
                        *,
                        default_ext: str,
                        always_if_data: bool = False,
                    ) -> str | None:
                        if raw_u is None:
                            return None
                        clean_u = str(raw_u).strip()
                        if not clean_u or not clean_u.startswith("data:"):
                            return clean_u
                        need_upload = (
                            always_if_data
                            or clean_u[:16].lower().startswith("data:video/")
                            or _decoded_data_uri_exceeds(
                                clean_u, _INLINE_DATA_URI_UPLOAD_THRESHOLD_BYTES
                            )
                        )
                        if not need_upload:
                            return clean_u
                        cached_oss = uploaded_cache.get(clean_u)
                        if cached_oss is not None:
                            return cached_oss
                        await _safe_progress(
                            on_progress, 5, "正在上传本地参考媒体至阿里云百炼临时存储..."
                        )
                        oss_u = await self._upload_data_uri_to_dashscope_oss(
                            client,
                            api_key=api_key,
                            base_url=base_url,
                            model=upload_wire_model,
                            data_uri=clean_u,
                            default_ext=default_ext,
                        )
                        uploaded_cache[clean_u] = oss_u
                        return oss_u

                    if req.first_frame_url or req.last_frame_url:
                        resolved_first_frame = await _maybe_upload_non_s2v(
                            req.first_frame_url, default_ext=".png"
                        )
                        resolved_last_frame = await _maybe_upload_non_s2v(
                            req.last_frame_url, default_ext=".png"
                        )
                    else:
                        resolved_ref_imgs = []
                        for img_u in _get_req_ref_images(req)[:max_imgs_ns]:
                            up_img = await _maybe_upload_non_s2v(img_u, default_ext=".png")
                            if up_img:
                                resolved_ref_imgs.append(up_img)
                        resolved_ref_vids = []
                        for vid_u in _get_req_ref_videos(req)[:max_vids_ns]:
                            up_vid = await _maybe_upload_non_s2v(
                                vid_u, default_ext=".mp4", always_if_data=True
                            )
                            if up_vid:
                                resolved_ref_vids.append(up_vid)
                        resolved_ref_auds = []
                        for aud_u in _get_req_ref_audios(req)[:max_auds_ns]:
                            up_aud = await _maybe_upload_non_s2v(aud_u, default_ext=".wav")
                            if up_aud:
                                resolved_ref_auds.append(up_aud)

                payload = self.build_create_payload(
                    req,
                    resolved_s2v_image_url=resolved_s2v_img,
                    resolved_s2v_audio_url=resolved_s2v_aud,
                    resolved_first_frame_url=resolved_first_frame,
                    resolved_last_frame_url=resolved_last_frame,
                    resolved_ref_image_urls=resolved_ref_imgs,
                    resolved_ref_video_urls=resolved_ref_vids,
                    resolved_ref_audio_urls=resolved_ref_auds,
                )
                if _payload_has_oss_url(payload):
                    headers["X-DashScope-OssResourceResolve"] = "enable"
                await _safe_progress(
                    on_progress, 8, f"正在提交阿里云百炼 {req.model_id} 视频异步任务..."
                )
                try:
                    create_resp = await client.post(create_url, headers=headers, json=payload)
                except httpx.HTTPError as exc:
                    raise RuntimeError(
                        f"连接阿里云百炼服务失败（{base_url}）：{exc}"
                    ) from exc

                try:
                    create_body: Any = create_resp.json()
                except ValueError:
                    create_body = create_resp.text

                submit_request_id = _extract_dashscope_request_id(create_body, create_resp)

                if create_resp.status_code >= 400:
                    err_create = translate_dashscope_error(
                        create_resp.status_code,
                        create_body,
                        model_id=req.model_id,
                        base_url=base_url,
                    )
                    raise _attach_vendor_ids(err_create, request_id=submit_request_id)

                output_obj = create_body.get("output") if isinstance(create_body, dict) else None
                task_id = str((output_obj or {}).get("task_id") or "").strip()
                if not task_id:
                    err_no_tid = translate_dashscope_error(
                        create_resp.status_code,
                        create_body,
                        model_id=req.model_id,
                        base_url=base_url,
                    )
                    raise _attach_vendor_ids(err_no_tid, request_id=submit_request_id)
                try:
                    await notify_current_audit_vendor_ids(
                        vendor_task_id=task_id,
                        vendor_request_id=submit_request_id,
                    )
                except Exception as audit_exc:
                    logger.debug(
                        "Audit vendor ID notification skipped for DashScope video task %s: %s",
                        task_id,
                        audit_exc,
                    )
                if on_task_created is not None:
                    try:
                        await on_task_created(task_id)
                    except Exception as cb_exc:
                        logger.warning(
                            "on_task_created callback failed for DashScope video task %s: %s",
                            task_id,
                            cb_exc,
                        )

            poll_url = f"{poll_base_url}{HAPPYWAN_TASK_PATH_PREFIX}/{quote(task_id, safe='')}"
            tried_generic_resume_fallback = False
            poll_headers = {
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            }

            deadline = time.monotonic() + timeout_seconds
            attempt = 0
            running_attempts = 0
            consecutive_poll_errors = 0
            last_request_id: str | None = submit_request_id
            while time.monotonic() < deadline:
                attempt += 1
                await _raise_if_cancelled(cancel_check)
                if not (attempt == 1 and clean_resume_id):
                    await _sleep_with_cancel(poll_interval_seconds, cancel_check)

                poll_resp: httpx.Response | None = None
                poll_body: Any = None
                poll_request_id: str | None = None
                while True:
                    await _raise_if_cancelled(cancel_check)
                    try:
                        poll_resp = await client.get(poll_url, headers=poll_headers)
                    except httpx.HTTPError as poll_exc:
                        consecutive_poll_errors += 1
                        if (
                            consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS
                            or time.monotonic() >= deadline
                        ):
                            _attach_vendor_ids(
                                poll_exc,
                                task_id=task_id,
                                request_id=last_request_id or submit_request_id,
                            )
                            raise
                        backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                        logger.warning(
                            "Transient poll error (%d/%d) for DashScope video task %s: %s; retrying in %.1fs",
                            consecutive_poll_errors,
                            _MAX_CONSECUTIVE_POLL_ERRORS,
                            task_id,
                            poll_exc,
                            backoff,
                        )
                        await _sleep_with_cancel(backoff, cancel_check)
                        continue

                    try:
                        poll_body = poll_resp.json()
                    except ValueError:
                        poll_body = poll_resp.text

                    poll_request_id = _extract_dashscope_request_id(poll_body, poll_resp)
                    if poll_request_id:
                        last_request_id = poll_request_id

                    if poll_resp.status_code in _TRANSIENT_POLL_HTTP_STATUSES:
                        consecutive_poll_errors += 1
                        if (
                            consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS
                            or time.monotonic() >= deadline
                        ):
                            err_trans = translate_dashscope_error(
                                poll_resp.status_code,
                                poll_body,
                                model_id=req.model_id,
                                base_url=base_url,
                            )
                            raise _attach_vendor_ids(
                                err_trans,
                                task_id=task_id,
                                request_id=poll_request_id or submit_request_id,
                            )
                        backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                        logger.warning(
                            "Transient HTTP %s poll status (%d/%d) for DashScope video task %s; retrying in %.1fs",
                            poll_resp.status_code,
                            consecutive_poll_errors,
                            _MAX_CONSECUTIVE_POLL_ERRORS,
                            task_id,
                            backoff,
                        )
                        await _sleep_with_cancel(backoff, cancel_check)
                        continue

                    consecutive_poll_errors = 0
                    break
                assert poll_resp is not None

                eff_poll_req_id = poll_request_id or submit_request_id

                if poll_resp.status_code >= 400:
                    if (
                        clean_resume_id
                        and not tried_generic_resume_fallback
                        and not _is_happywan_model(req.model_id)
                        and not is_generic_dashscope_host(poll_base_url)
                        and poll_resp.status_code in (400, 404)
                    ):
                        tried_generic_resume_fallback = True
                        poll_base_url = _resolve_regional_generic_dashscope_host(base_url)
                        poll_url = f"{poll_base_url}{HAPPYWAN_TASK_PATH_PREFIX}/{quote(task_id, safe='')}"
                        continue
                    err_http = translate_dashscope_error(
                        poll_resp.status_code,
                        poll_body,
                        model_id=req.model_id,
                        base_url=poll_base_url,
                    )
                    raise _attach_vendor_ids(err_http, task_id=task_id, request_id=eff_poll_req_id)

                out = poll_body.get("output") if isinstance(poll_body, dict) else {}
                if not isinstance(out, dict):
                    out = {}
                status = coerce_enum_str(out.get("task_status")).upper()

                if status == "SUCCEEDED":
                    results_obj = out.get("results") if isinstance(out.get("results"), dict) else {}
                    video_url = str(
                        out.get("video_url") or results_obj.get("video_url") or ""
                    ).strip()
                    if not video_url:
                        err_no_url = RuntimeError(
                            f"阿里云百炼 {req.model_id} 任务 {task_id} 已成功但未返回 video_url"
                        )
                        raise _attach_vendor_ids(
                            err_no_url, task_id=task_id, request_id=eff_poll_req_id
                        )
                    await _safe_progress(on_progress, 90, "视频生成完成，正在转存至对象存储...")

                    last_frame_url = str(out.get("last_frame_url") or "").strip() or None
                    raw_meta: dict[str, Any] = {
                        "task_id": task_id,
                        "vendor_task_id": task_id,
                        "task_status": status,
                        "provider": self.provider_name,
                    }
                    if eff_poll_req_id:
                        raw_meta["request_id"] = eff_poll_req_id
                    usage_dict: dict[str, Any] = {}
                    if isinstance(poll_body, dict) and isinstance(poll_body.get("usage"), dict):
                        usage_dict = dict(poll_body["usage"])
                    served_model_raw = (
                        usage_dict.get("served_model")
                        or out.get("served_model")
                        or (poll_body.get("served_model") if isinstance(poll_body, dict) else None)
                    )
                    if served_model_raw and str(served_model_raw).strip():
                        served_model_str = str(served_model_raw).strip()
                        raw_meta["served_model"] = served_model_str
                        usage_dict["served_model"] = served_model_str
                    if usage_dict:
                        raw_meta["usage"] = usage_dict
                    if last_frame_url:
                        raw_meta["last_frame_url"] = last_frame_url
                    if out.get("orig_prompt"):
                        raw_meta["orig_prompt"] = out["orig_prompt"]
                    if out.get("actual_prompt"):
                        raw_meta["actual_prompt"] = out["actual_prompt"]

                    return MediaGenerationResult(
                        provider=self.provider_name,
                        model_id=req.model_id,
                        media_url=video_url,
                        mime_type="video/mp4",
                        vendor_task_id=task_id,
                        vendor_request_id=eff_poll_req_id,
                        extra_media_urls=[last_frame_url] if last_frame_url else [],
                        metadata=raw_meta,
                    )

                if status in ("FAILED", "CANCELED", "CANCELLED", "EXPIRED", "UNKNOWN"):
                    err = translate_dashscope_error(
                        None,
                        poll_body,
                        model_id=req.model_id,
                        base_url=base_url,
                    )
                    err._vendor_task_terminal = True  # type: ignore[attr-defined]
                    raise _attach_vendor_ids(err, task_id=task_id, request_id=eff_poll_req_id)

                if on_progress:
                    if status in ("PENDING", "QUEUED", "SUBMITTED", ""):
                        est_progress = min(25, 10 + attempt * 2)
                        await _safe_progress(
                            on_progress,
                            est_progress,
                            f"百炼排队中 ({status or 'PENDING'})...",
                        )
                    elif status == "RUNNING":
                        running_attempts += 1
                        est_progress = min(85, 25 + running_attempts * 3)
                        await _safe_progress(on_progress, est_progress, "百炼渲染中...")
                    else:
                        est_progress = min(25, 10 + attempt * 2)
                        await _safe_progress(
                            on_progress, est_progress, f"百炼处理中 ({status})..."
                        )

            timeout_err = VendorPollingTimeoutError(
                f"阿里云百炼 {req.model_id} 任务 {task_id} 超时（>{int(timeout_seconds)}s）",
                vendor_task_id=task_id,
                elapsed_seconds=timeout_seconds,
            )
            raise _attach_vendor_ids(
                timeout_err,
                task_id=task_id,
                request_id=last_request_id or submit_request_id,
            )


async def probe_dashscope_connection(
    api_key: str,
    endpoint_or_workspace: str,
) -> dict[str, Any]:
    """Zero-cost connectivity & auth check against the user's Bailian workspace endpoint."""
    checked_at = datetime.now(UTC).isoformat()
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {
            "ok": False,
            "status": "auth_error",
            "detail": "请先填写阿里云百炼 API Key",
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }
    if not clean_key.isascii() or any(ch in clean_key for ch in ("\r", "\n")):
        return {
            "ok": False,
            "status": "auth_error",
            "detail": "阿里云百炼 API Key 无效（仅支持 ASCII 字符，请勿包含中文或换行）",
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }
    try:
        base_url = resolve_dashscope_base_url(endpoint_or_workspace)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "invalid_endpoint",
            "detail": str(exc),
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }
    if not base_url:
        return {
            "ok": False,
            "status": "invalid_endpoint",
            "detail": "请填写百炼业务空间 ID（如 llm-xxxx）或专属域名（https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com）",
            "resolved_base_url": "",
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }
    if is_generic_dashscope_host(base_url):
        return {
            "ok": False,
            "status": "invalid_endpoint",
            "detail": (
                "HappyWan 不支持通用 dashscope.aliyuncs.com 域名，"
                "请改用百炼业务空间 ID 或专属域名（*.maas.aliyuncs.com）"
            ),
            "resolved_base_url": base_url,
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }

    probe_url = f"{base_url}{HAPPYWAN_TASK_PATH_PREFIX}/00000000-0000-0000-0000-000000000000"
    try:
        async with httpx.AsyncClient(timeout=12.0, trust_env=False) as client:
            res = await client.get(
                probe_url,
                headers={
                    "Authorization": f"Bearer {clean_key}",
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status": "unreachable",
            "detail": f"无法连接到专属域名 {base_url}，请检查业务空间 ID 与地域是否正确（{exc}）",
            "resolved_base_url": base_url,
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }

    try:
        body: Any = res.json()
    except ValueError:
        body = res.text

    code = str(body.get("code") or "").strip() if isinstance(body, dict) else ""
    msg = str(body.get("message") or "").strip() if isinstance(body, dict) else ""
    code_low = code.lower()

    if res.status_code in (401, 403) or "invalidapikey" in code_low or "unauthorized" in code_low:
        return {
            "ok": False,
            "status": "auth_error",
            "detail": (
                "API Key 无效或与当前地域/业务空间不匹配"
                f"（{code or f'HTTP {res.status_code}'}{f': {msg}' if msg else ''}）"
            ),
            "resolved_base_url": base_url,
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }

    # For a dummy task_id, DashScope responds with 200 (output.task_status=UNKNOWN)
    # or 400/404 with a JSON request_id/code
    if res.status_code == 200 or (
        res.status_code in (400, 404)
        and isinstance(body, dict)
        and (body.get("request_id") or code_low in ("invalidparameter", "tasknotfound", "invalidtaskid", "invalidurl"))
    ):
        return {
            "ok": True,
            "status": "available",
            "detail": f"认证通过，专属域名 {base_url} 连通正常（支持 HappyWan / HappyWan Prime）",
            "resolved_base_url": base_url,
            "checked_at": checked_at,
            "console_url": BAILIAN_CONSOLE_URL,
        }

    return {
        "ok": False,
        "status": "error",
        "detail": f"检测到异常响应（HTTP {res.status_code}）：{code or msg or '请核对专属域名与 API Key'}",
        "resolved_base_url": base_url,
        "checked_at": checked_at,
        "console_url": BAILIAN_CONSOLE_URL,
    }
