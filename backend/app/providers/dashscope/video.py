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

import asyncio
import contextlib
import ipaddress
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import Settings
from app.providers.base import (
    MediaGenerationResult,
    ProgressCallback,
    VendorPollingTimeoutError,
    VideoGenerationRequest,
    VideoGenProvider,
    coerce_enum_str,
)
from app.services.usage_audit import notify_current_audit_vendor_ids

BAILIAN_CONSOLE_URL = "https://bailian.console.aliyun.com/"
DEFAULT_DASHSCOPE_REGION = "cn-beijing"
HAPPYWAN_SYNTHESIS_PATH = "/api/v1/services/aigc/video-generation/video-synthesis"
HAPPYWAN_TASK_PATH_PREFIX = "/api/v1/tasks"

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_MAX_CONSECUTIVE_POLL_ERRORS = 10
_TRANSIENT_POLL_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


async def _raise_if_cancelled(cancel_check: Callable[[], Awaitable[bool]] | None) -> None:
    if cancel_check is not None and await cancel_check():
        from app.orchestration.direct_runner import ExecutionCancelledError

        raise ExecutionCancelledError("任务已手动停止，中止视频生成轮询")


async def _safe_progress(
    on_progress: ProgressCallback | None,
    progress: int,
    message: str,
) -> None:
    if on_progress is None:
        return
    try:
        await on_progress(progress, message)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if any(cls.__name__ == "ExecutionCancelledError" for cls in type(exc).__mro__):
            raise
        logger.debug("on_progress callback failed (%s%% %s): %s", progress, message, exc)


async def _sleep_with_cancel(
    delay_seconds: float,
    cancel_check: Callable[[], Awaitable[bool]] | None,
) -> None:
    if delay_seconds <= 0:
        await _raise_if_cancelled(cancel_check)
        return
    if cancel_check is None or delay_seconds <= 1.0:
        await asyncio.sleep(delay_seconds)
        await _raise_if_cancelled(cancel_check)
        return
    remaining = delay_seconds
    while remaining > 0:
        step = min(1.0, remaining)
        await asyncio.sleep(step)
        remaining -= step
        await _raise_if_cancelled(cancel_check)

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


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("false", "0", "no", "off", "none", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
        return bool(s)
    return bool(val)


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
        output = body.get("output") if isinstance(body.get("output"), dict) else {}
        code = str(body.get("code") or output.get("code") or "").strip()
        message = str(body.get("message") or output.get("message") or "").strip()
    elif isinstance(body, str):
        message = body.strip()[:300]

    code_low = code.lower()
    msg_low = message.lower()
    detail_suffix = (
        f"（{code}: {message}）"
        if (code and message)
        else (f"（{message or code}）" if (message or code) else "")
    )

    if is_generic_dashscope_host(base_url) or "maas.aliyuncs.com" in msg_low or "workspace" in msg_low:
        if status_code in (400, 403, 404) or "not support" in msg_low or "invalid" in code_low:
            return RuntimeError(
                f"HappyWan（{model_id}）需使用百炼业务空间专属域名"
                "（如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com），"
                f"不支持通用 dashscope.aliyuncs.com 域名，请在「个人设置 → 模型服务」核对配置{detail_suffix}"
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


class DashScopeVideoProvider(VideoGenProvider):
    """Async video generation provider for Alibaba Cloud Bailian HappyWan."""

    provider_name = "dashscope"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop_id: int | None = None

    @staticmethod
    def _current_loop_id() -> int | None:
        try:
            return id(asyncio.get_running_loop())
        except RuntimeError:
            return None

    @contextlib.asynccontextmanager
    async def _borrow_http_client(self) -> AsyncIterator[httpx.AsyncClient]:
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=20.0), trust_env=False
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
                timeout=httpx.Timeout(60.0, connect=20.0),
                trust_env=False,
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=12,
                    keepalive_expiry=30.0,
                ),
            )
            self._http_client_loop_id = loop_id
        yield self._http_client

    async def aclose(self) -> None:
        """Close the pooled HTTP client held by this provider instance."""
        cli = self._http_client
        self._http_client = None
        self._http_client_loop_id = None
        if cli is not None and not cli.is_closed:
            with contextlib.suppress(Exception):
                await cli.aclose()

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

    def build_create_payload(self, req: VideoGenerationRequest) -> dict[str, Any]:
        """Build official HappyWan `video-synthesis` JSON request body with strict contract guardrails."""
        media: list[dict[str, str]] = []
        has_frame_roles = bool(req.first_frame_url or req.last_frame_url)

        if has_frame_roles:
            if req.first_frame_url:
                media.append({"type": "first_frame", "url": req.first_frame_url})
            if req.last_frame_url:
                media.append({"type": "last_frame", "url": req.last_frame_url})
        else:
            for img_url in req.reference_image_urls[:50]:
                if img_url:
                    media.append({"type": "reference_image", "url": img_url})
            for vid_url in req.reference_video_urls[:10]:
                if vid_url:
                    media.append({"type": "reference_video", "url": vid_url})
            for aud_url in req.reference_audio_urls[:10]:
                if aud_url:
                    media.append({"type": "reference_audio", "url": aud_url})

        has_any_refs = bool(
            not has_frame_roles
            and (req.reference_image_urls or req.reference_video_urls or req.reference_audio_urls)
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
        duration = -1 if raw_dur == -1 else max(2, min(45, raw_dur))

        req_task_type = req.omni_reference_task_type
        if has_frame_roles:
            # Official HappyWan contract: first_frame/last_frame MUST use reference_task_type="auto"
            ref_task_type = "auto"
            ratio = "adaptive"
        elif req_task_type == "edit":
            if not req.reference_video_urls:
                raise ValueError("HappyWan 视频编辑模式需要至少 1 段参考视频（reference_video）")
            ref_task_type = "edit"
            ratio = "adaptive"
            duration = -1
        elif req_task_type == "extend":
            if not req.reference_video_urls:
                raise ValueError("HappyWan 视频延长模式需要至少 1 段参考视频（reference_video）")
            ref_task_type = "extend"
            ratio = "adaptive"
        elif req_task_type == "reference" and has_any_refs:
            ref_task_type = "reference"
        else:
            ref_task_type = "auto"

        input_obj: dict[str, Any] = {}
        clean_prompt = (req.prompt or "").strip()[:25_000]
        if clean_prompt:
            input_obj["prompt"] = clean_prompt
        if media:
            input_obj["media"] = media
        if not input_obj:
            raise ValueError("HappyWan 视频生成需要提供提示词或参考素材")

        parameters: dict[str, Any] = {
            "reference_task_type": ref_task_type,
            "resolution": resolution,
            "ratio": ratio,
            "duration": duration,
            "audio": _parse_bool(req.generate_audio, default=True),
            "watermark": _parse_bool(req.watermark, default=False),
            "return_last_frame": _parse_bool(req.return_last_frame, default=False),
        }

        if req.params.get("seed") is not None:
            try:
                parameters["seed"] = int(req.params["seed"])
            except (TypeError, ValueError):
                pass
        if req.params.get("prompt_extend") is not None:
            parameters["prompt_extend"] = _parse_bool(req.params["prompt_extend"], default=True)

        return {
            "model": req.model_id,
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
        api_key, base_url = self._resolve_credentials()
        await _raise_if_cancelled(cancel_check)

        create_url = f"{base_url}{HAPPYWAN_SYNTHESIS_PATH}"
        clean_resume_id = (resume_task_id or "").strip()
        payload = self.build_create_payload(req)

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

            poll_url = f"{base_url}{HAPPYWAN_TASK_PATH_PREFIX}/{task_id}"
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
                    err_http = translate_dashscope_error(
                        poll_resp.status_code,
                        poll_body,
                        model_id=req.model_id,
                        base_url=base_url,
                    )
                    raise _attach_vendor_ids(err_http, task_id=task_id, request_id=eff_poll_req_id)

                out = poll_body.get("output") if isinstance(poll_body, dict) else {}
                if not isinstance(out, dict):
                    out = {}
                status = coerce_enum_str(out.get("task_status")).upper()

                if status == "SUCCEEDED":
                    video_url = str(out.get("video_url") or "").strip()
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
                    if isinstance(poll_body, dict) and isinstance(poll_body.get("usage"), dict):
                        raw_meta["usage"] = poll_body["usage"]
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
