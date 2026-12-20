"""Volcengine Ark Video Generation provider (Seedance 2.5 / 2.5 flash / 2.0) via `AsyncArk`.

Implements Seedance 2.5 multimodal reference, edit, extend, first/last frame generation,
and enforces documented parameter constraints upfront to avoid async task rejections.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.config import Settings
from app.providers._async_utils import (
    _close_client_safely,
    _parse_bool,
    _raise_if_cancelled,
    _safe_progress,
    _sleep_with_cancel,
)
from app.providers.base import (
    MediaGenerationResult,
    ProgressCallback,
    VendorPollingTimeoutError,
    VideoGenerationRequest,
    VideoGenProvider,
    coerce_enum_str,
)
from app.providers.volcengine.client import (
    build_volcengine_ark_client,
    build_volcengine_http_client,
    translate_volcengine_error,
)
from app.services.usage_audit import notify_current_audit_vendor_ids

logger = logging.getLogger(__name__)
_MAX_CONSECUTIVE_POLL_ERRORS = 10
_NON_RETRYABLE_POLL_STATUSES = frozenset({400, 401, 402, 403, 404, 412, 413, 422})


def _is_non_retryable_poll_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
    return isinstance(status_code, int) and status_code in _NON_RETRYABLE_POLL_STATUSES

_ARK_VIDEO_WIRE_MODEL_ALIASES: dict[str, str] = {
    "doubao-seedance-2-6": "doubao-seedance-2-6-261215",
    "doubao-seedance-2.6": "doubao-seedance-2-6-261215",
    "seedance-2-6": "doubao-seedance-2-6-261215",
    "seedance-2.6": "doubao-seedance-2-6-261215",
    "seedance2-6": "doubao-seedance-2-6-261215",
    "seedance2.6": "doubao-seedance-2-6-261215",
    "doubao-seedance-2-5-flash": "doubao-seedance-2-5-flash-261115",
    "doubao-seedance-2-0": "doubao-seedance-2-0-260128",
}

_SUPPORTED_VIDEO_EXTRA_PARAMS: frozenset[str] = frozenset(
    {
        "callback_url",
        "execution_expires_after",
        "priority",
        "safety_identifier",
        "service_tier",
        "watermark",
        "tools",
    }
)
_SUPPORTED_DRAFT_UPSCALE_EXTRA_PARAMS: frozenset[str] = frozenset(
    {
        "callback_url",
        "execution_expires_after",
        "priority",
        "safety_identifier",
        "service_tier",
        "watermark",
    }
)
_FORBIDDEN_VIDEO_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "camera_fixed",
        "seed",
        "frames",
        "prompt_extend",
    }
)


def _resolve_ark_video_model_id(model_id: str) -> str:
    """Resolve legacy bare Seedance aliases to official versioned Ark Model IDs on the wire."""
    raw = (model_id or "").strip()
    if not raw:
        return raw
    bare = raw.split(":", 1)[1].strip() if ":" in raw else raw
    return _ARK_VIDEO_WIRE_MODEL_ALIASES.get(bare.lower(), bare)


def _is_seedance_2_0(model_id: str) -> bool:
    low = _resolve_ark_video_model_id(model_id).lower().replace("_", "-")
    return (
        "seedance-2-0" in low
        or "seedance-2.0" in low
        or "seedance2.0" in low
        or "seedance2-0" in low
    )


def _is_seedance_2_0_fast_or_mini(model_id: str) -> bool:
    low = _resolve_ark_video_model_id(model_id).lower().replace("_", "-")
    return _is_seedance_2_0(low) and ("fast" in low or "mini" in low)


def _is_seedance_2_5_flash(model_id: str) -> bool:
    low = _resolve_ark_video_model_id(model_id).lower().replace("_", "-")
    return not _is_seedance_2_0(low) and "flash" in low


def _is_seedance_2_6(model_id: str) -> bool:
    low = _resolve_ark_video_model_id(model_id).lower().replace("_", "-")
    return (
        "seedance-2-6" in low
        or "seedance-2.6" in low
        or "seedance2.6" in low
        or "seedance2-6" in low
    )


is_seedance_2_6 = _is_seedance_2_6


def _clamp_seedance_duration(raw_duration: int, *, max_sec: int) -> int:
    iv = int(raw_duration)
    if iv == -1:
        return -1
    return max(4, min(max_sec, iv))


def _sanitize_extra_body(
    raw_extra: Any,
    *,
    is_2_0: bool,
    is_2_5_flash: bool,
    is_draft_upscale: bool,
    is_2_6: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw_extra, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for k, v in raw_extra.items():
        if k in _FORBIDDEN_VIDEO_EXTRA_BODY_KEYS:
            continue
        if k == "service_tier" and str(v or "").strip().lower() != "default":
            continue
        if is_2_0 and k in ("omni_reference_task_type", "output_format", "draft"):
            continue
        if (is_2_5_flash or is_2_6) and k == "draft":
            continue
        if is_draft_upscale and k in (
            "omni_reference_task_type",
            "draft",
            "duration",
            "ratio",
            "generate_audio",
            "tools",
        ):
            continue
        cleaned[k] = v
    return cleaned


def _format_task_error(err_obj: Any, status: str) -> str:
    if err_obj is None:
        return status
    if isinstance(err_obj, dict):
        e_code = str(err_obj.get("code") or "").strip()
        e_msg = str(err_obj.get("message") or "").strip()
        return f"{e_code}: {e_msg}".strip(": ") or str(err_obj)
    e_code = str(getattr(err_obj, "code", "") or "").strip()
    e_msg = str(getattr(err_obj, "message", "") or "").strip()
    if e_code or e_msg:
        return f"{e_code}: {e_msg}".strip(": ")
    return str(err_obj)


def _extract_request_id(obj: Any) -> str | None:
    if obj is None:
        return None
    raw = (
        obj.get("request_id")
        if isinstance(obj, dict)
        else (
            getattr(obj, "vendor_request_id", None)
            or getattr(obj, "request_id", None)
            or getattr(obj, "_request_id", None)
        )
    )
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        clean = str(raw).strip()
        if clean:
            return clean
    headers = getattr(obj, "headers", None)
    if headers is None:
        http_resp = getattr(obj, "response", None)
        headers = getattr(http_resp, "headers", None) if http_resp is not None else None
    if headers is not None and hasattr(headers, "get"):
        h = (
            headers.get("x-request-id")
            or headers.get("X-Request-Id")
            or headers.get("x-tt-logid")
            or headers.get("X-Tt-Logid")
        )
        if isinstance(h, str) and h.strip():
            return h.strip()
    return None


def _attach_video_err_ids(
    exc: Exception,
    *,
    task_id: str | None = None,
    request_id: str | None = None,
    code: Any = None,
) -> Exception:
    if task_id:
        try:
            exc.vendor_task_id = task_id  # type: ignore[attr-defined]
        except Exception:
            pass
    if request_id:
        try:
            if not getattr(exc, "vendor_request_id", None):
                exc.vendor_request_id = request_id  # type: ignore[attr-defined]
        except Exception:
            pass
    if code is not None and not isinstance(code, bool) and str(code).strip():
        try:
            if not getattr(exc, "code", None):
                exc.code = str(code).strip()  # type: ignore[attr-defined]
        except Exception:
            pass
    return exc


class VolcengineVideoProvider(VideoGenProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ark: Any = None
        self._ark_http_client: Any = None

    def _get_ark(self) -> Any:
        if self._ark is None:
            self._ark_http_client = build_volcengine_http_client()
            self._ark = build_volcengine_ark_client(
                self.settings, http_client=self._ark_http_client
            )
        return self._ark

    async def aclose(self) -> None:
        ark = self._ark
        ark_http = self._ark_http_client
        self._ark = None
        self._ark_http_client = None
        await _close_client_safely(ark, ark_http)

    def build_create_kwargs(self, req: VideoGenerationRequest) -> dict[str, Any]:
        """Build `AsyncArk.content_generation.tasks.create` kwargs with per-model protocol isolation."""
        wire_model_id = _resolve_ark_video_model_id(req.model_id)
        is_2_0 = _is_seedance_2_0(wire_model_id)
        is_2_5_flash = _is_seedance_2_5_flash(wire_model_id)
        is_2_6 = _is_seedance_2_6(wire_model_id)

        # --- Two-Step Draft Upscale (Step 2: `draft_task`, Seedance 2.5 flagship ONLY) ---
        draft_tid = str(req.draft_task_id or "").strip()
        if draft_tid:
            if is_2_0 or is_2_5_flash or is_2_6:
                raise ValueError(
                    "Seedance 样片升清（draft_task）仅支持 Seedance 2.5 旗舰版，"
                    "Seedance 2.6、Seedance 2.5 Flash 与 Seedance 2.0 不支持样片模式。"
                )
            raw_res = str(req.resolution or "").strip().lower()
            upscale_res = raw_res if raw_res in ("1080p", "4k") else "1080p"
            extra_body = _sanitize_extra_body(
                req.params.get("extra_body"),
                is_2_0=False,
                is_2_5_flash=False,
                is_draft_upscale=True,
            )
            if req.output_format == "mov":
                extra_body["output_format"] = "mov"

            kwargs: dict[str, Any] = {
                "model": wire_model_id,
                "content": [{"type": "draft_task", "draft_task": {"id": draft_tid}}],
                "resolution": upscale_res,
                "watermark": _parse_bool(req.watermark),
                "return_last_frame": req.return_last_frame,
            }
            if extra_body:
                kwargs["extra_body"] = extra_body

            for k, v in req.params.items():
                if k not in _SUPPORTED_DRAFT_UPSCALE_EXTRA_PARAMS:
                    continue
                if k == "watermark":
                    if v is not None:
                        kwargs["watermark"] = _parse_bool(v)
                elif k == "service_tier":
                    if str(v or "").strip().lower() == "default":
                        kwargs["service_tier"] = "default"
                elif v is not None and v != "":
                    kwargs[k] = v

            return kwargs

        # --- Normal Generation (T2V / First-Last Frame / Omni-Reference / Edit / Extend) ---
        content: list[dict[str, Any]] = [{"type": "text", "text": req.prompt}]

        has_frame_roles = bool(req.first_frame_url or req.last_frame_url)
        if req.first_frame_url:
            content.append(
                {
                    "type": "image_url",
                    "role": "first_frame",
                    "image_url": {"url": req.first_frame_url},
                }
            )
        if req.last_frame_url:
            content.append(
                {
                    "type": "image_url",
                    "role": "last_frame",
                    "image_url": {"url": req.last_frame_url},
                }
            )

        if not has_frame_roles:
            for img_url in req.reference_image_urls:
                content.append(
                    {
                        "type": "image_url",
                        "role": "reference_image",
                        "image_url": {"url": img_url},
                    }
                )
            for vid_url in req.reference_video_urls:
                content.append(
                    {
                        "type": "video_url",
                        "role": "reference_video",
                        "video_url": {"url": vid_url},
                    }
                )
            for aud_url in req.reference_audio_urls:
                content.append(
                    {
                        "type": "audio_url",
                        "role": "reference_audio",
                        "audio_url": {"url": aud_url},
                    }
                )

        ratio = req.ratio
        task_type = req.omni_reference_task_type
        has_any_refs = bool(
            req.reference_image_urls or req.reference_video_urls or req.reference_audio_urls
        )
        res_norm = str(req.resolution or "").strip().lower() or None
        emit_draft = False

        if is_2_0:
            # Seedance 2.0 protocol isolation:
            # - Reject pure-audio / text+audio with zero visual references
            # - Never send omni_reference_task_type, output_format, or draft
            # - Do NOT apply Seedance 2.5 forced ratio="adaptive" / duration=-1 locks
            if (
                req.reference_audio_urls
                and not has_frame_roles
                and not req.reference_image_urls
                and not req.reference_video_urls
            ):
                raise ValueError(
                    "Seedance 2.0 不支持纯音频参考（或文+音无视觉参考），"
                    "须同时提供至少 1 张参考图或 1 段参考视频，或切换至 Seedance 2.5。"
                )
            task_type = None
            duration = _clamp_seedance_duration(req.duration_seconds, max_sec=15)
            if _is_seedance_2_0_fast_or_mini(wire_model_id) and res_norm in ("1080p", "4k"):
                res_norm = "720p"
        else:
            # Seedance 2.6 flagship, Seedance 2.5 flagship & Seedance 2.5 Flash
            duration = _clamp_seedance_duration(req.duration_seconds, max_sec=30)
            if is_2_6:
                # Seedance 2.6 starts at 720p (720p/1080p/4k) and has no 480p draft tier.
                if req.draft:
                    logger.info(
                        "Seedance 2.6 (%s) does not support 480p draft mode; ignoring draft=True and clamping to 720p.",
                        wire_model_id,
                    )
                    if not res_norm or res_norm == "480p":
                        res_norm = "720p"
                elif res_norm == "480p":
                    res_norm = "720p"
            elif is_2_5_flash:
                # Flash does NOT support `draft` or `1080p`/`4k`
                if req.draft:
                    res_norm = "480p"
                elif res_norm in ("1080p", "4k"):
                    res_norm = "720p"
            else:
                if req.draft:
                    emit_draft = True
                    res_norm = "480p"

            # Seedance 2.5 mandatory parameter guardrails (prevents InvalidParameter.TaskTypeConstraint)
            if has_frame_roles:
                ratio = "adaptive"
                task_type = None
            elif task_type == "edit":
                if not req.reference_video_urls:
                    raise ValueError("Seedance video edit requires at least one reference_video URL.")
                ratio = "adaptive"
                duration = -1
            elif task_type == "extend":
                if not req.reference_video_urls:
                    raise ValueError("Seedance video extend requires at least one reference_video URL.")
                ratio = "adaptive"
            elif task_type == "auto" and has_any_refs:
                # Official doc recommendation for omni-reference auto mode
                ratio = "adaptive"
                duration = -1
            elif task_type == "reference" and not has_any_refs:
                # Never emit `omni_reference_task_type="reference"` on pure text-to-video (causes 400 InvalidParameter)
                task_type = None

        extra_body = _sanitize_extra_body(
            req.params.get("extra_body"),
            is_2_0=is_2_0,
            is_2_5_flash=is_2_5_flash,
            is_draft_upscale=False,
            is_2_6=is_2_6,
        )
        if not is_2_0:
            if task_type is not None:
                extra_body["omni_reference_task_type"] = task_type
            if emit_draft:
                extra_body.pop("output_format", None)
            elif req.output_format in ("mp4", "mov"):
                extra_body["output_format"] = req.output_format

        kwargs = {
            "model": wire_model_id,
            "content": content,
            "ratio": ratio,
            "duration": duration,
            "generate_audio": req.generate_audio,
            "return_last_frame": req.return_last_frame,
            "watermark": _parse_bool(req.watermark),
        }
        if res_norm:
            kwargs["resolution"] = res_norm
        if emit_draft:
            kwargs["draft"] = True

        # Pure T2V web_search tool (supported across all Seedance 2.5 & 2.0 models ONLY when no media inputs)
        is_pure_t2v = not has_frame_roles and not has_any_refs
        tools_list: list[dict[str, Any]] = []
        if is_pure_t2v and req.web_search:
            tools_list.append({"type": "web_search"})

        # Whitelist documented Ark video params (strip camera_fixed, seed, frames, prompt_extend, service_tier=flex)
        for k, v in req.params.items():
            if k not in _SUPPORTED_VIDEO_EXTRA_PARAMS:
                continue
            if k == "watermark":
                if v is not None:
                    kwargs["watermark"] = _parse_bool(v)
            elif k == "service_tier":
                if str(v or "").strip().lower() == "default":
                    kwargs["service_tier"] = "default"
            elif k == "tools":
                if is_pure_t2v and isinstance(v, list):
                    for t_item in v:
                        if isinstance(t_item, dict) and t_item not in tools_list:
                            tools_list.append(t_item)
            elif v is not None and v != "":
                kwargs[k] = v

        if tools_list:
            kwargs["tools"] = tools_list
        if extra_body:
            kwargs["extra_body"] = extra_body

        return kwargs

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
        if not self.settings.volcengine_ark_api_key:
            raise RuntimeError("VOLCENGINE_ARK_API_KEY is not configured.")

        await _raise_if_cancelled(cancel_check)

        requested_wire_model_id = _resolve_ark_video_model_id(req.model_id)
        wire_model_id = requested_wire_model_id
        create_kwargs = self.build_create_kwargs(req)
        clean_resume_id = (resume_task_id or "").strip()
        created_req_id: str | None = None
        fallback_from_model: str | None = None
        if clean_resume_id:
            task_id = clean_resume_id
            await _safe_progress(on_progress, 12, f"正在恢复轮询已有火山方舟视频任务 ({task_id})...")
            try:
                await notify_current_audit_vendor_ids(
                    vendor_task_id=task_id,
                    parent_vendor_task_id=req.draft_task_id,
                )
            except Exception as audit_exc:
                logger.debug(
                    "Audit vendor ID notification skipped for resumed Volcengine video task %s: %s",
                    task_id,
                    audit_exc,
                )
        else:
            await _safe_progress(on_progress, 8, f"正在提交火山方舟 {wire_model_id} 视频异步任务...")
            try:
                created = await self._get_ark().content_generation.tasks.create(**create_kwargs)
            except Exception as exc:
                resp_text = str(getattr(getattr(exc, "response", None), "text", "") or "")
                err_body = str(getattr(exc, "body", "") or "")
                err_low = f"{exc} {err_body} {resp_text}".lower()
                if _is_seedance_2_6(wire_model_id) and any(
                    kw in err_low
                    for kw in (
                        "modelnotopen",
                        "has not activated the model",
                        "operationdenied.servicenotopen",
                    )
                ):
                    fallback_from_model = wire_model_id
                    wire_model_id = "doubao-seedance-2-5-260628"
                    fb_kwargs = dict(create_kwargs)
                    fb_kwargs["model"] = wire_model_id
                    logger.warning(
                        "Seedance 2.6 (%s) is ModelNotOpen on this Ark account; falling back to %s",
                        fallback_from_model,
                        wire_model_id,
                    )
                    await _safe_progress(
                        on_progress,
                        9,
                        "当前方舟账号尚未开通 Seedance 2.6，已自动降级至旗舰 Seedance 2.5 提交...",
                    )
                    try:
                        created = await self._get_ark().content_generation.tasks.create(**fb_kwargs)
                    except Exception as fb_exc:
                        friendly_fb = translate_volcengine_error(fb_exc, model_id=wire_model_id)
                        if friendly_fb is not None:
                            raise friendly_fb from fb_exc
                        raise
                else:
                    friendly = translate_volcengine_error(exc, model_id=wire_model_id)
                    if friendly is not None:
                        raise friendly from exc
                    raise
            task_id = str(created.id)
            created_req_id = _extract_request_id(created)
            try:
                await notify_current_audit_vendor_ids(
                    vendor_task_id=task_id,
                    vendor_request_id=created_req_id,
                    parent_vendor_task_id=req.draft_task_id,
                )
            except Exception as audit_exc:
                logger.debug(
                    "Audit vendor ID notification skipped for Volcengine video task %s: %s",
                    task_id,
                    audit_exc,
                )
            if on_task_created is not None:
                try:
                    await on_task_created(task_id)
                except Exception as cb_exc:
                    logger.warning(
                        "on_task_created callback failed for Volcengine video task %s: %s",
                        task_id,
                        cb_exc,
                    )

        deadline = time.monotonic() + timeout_seconds
        attempt = 0
        running_attempts = 0
        consecutive_poll_errors = 0
        last_req_id: str | None = created_req_id
        while time.monotonic() < deadline:
            attempt += 1
            await _raise_if_cancelled(cancel_check)
            if not (attempt == 1 and clean_resume_id):
                await _sleep_with_cancel(poll_interval_seconds, cancel_check)
            task = None
            while True:
                await _raise_if_cancelled(cancel_check)
                try:
                    task = await self._get_ark().content_generation.tasks.get(task_id=task_id)
                    poll_req_id = _extract_request_id(task)
                    if poll_req_id:
                        last_req_id = poll_req_id
                    consecutive_poll_errors = 0
                    break
                except Exception as poll_exc:
                    err_rid = _extract_request_id(poll_exc) or last_req_id
                    if _is_non_retryable_poll_error(poll_exc):
                        _attach_video_err_ids(poll_exc, task_id=task_id, request_id=err_rid)
                        raise
                    consecutive_poll_errors += 1
                    if (
                        consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS
                        or time.monotonic() >= deadline
                    ):
                        _attach_video_err_ids(poll_exc, task_id=task_id, request_id=err_rid)
                        raise
                    backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                    logger.warning(
                        "Transient poll error (%d/%d) for Volcengine video task %s: %s; retrying in %.1fs",
                        consecutive_poll_errors,
                        _MAX_CONSECUTIVE_POLL_ERRORS,
                        task_id,
                        poll_exc,
                        backoff,
                    )
                    await _sleep_with_cancel(backoff, cancel_check)
            status = coerce_enum_str(getattr(task, "status", ""))
            status_low = status.lower()
            eff_req_id = _extract_request_id(task) or last_req_id

            if status_low == "succeeded":
                task_content = getattr(task, "content", None)
                video_url = getattr(task_content, "video_url", None) if task_content else None
                if not video_url:
                    err_no_url = RuntimeError("Volcengine video task succeeded without video_url")
                    _attach_video_err_ids(err_no_url, task_id=task_id, request_id=eff_req_id)
                    raise err_no_url
                await _safe_progress(on_progress, 90, "视频生成完成，正在转存至对象存储...")
                last_frame_url = (
                    getattr(task_content, "last_frame_url", None) if task_content else None
                )
                sent_mov = (
                    isinstance(create_kwargs.get("extra_body"), dict)
                    and create_kwargs["extra_body"].get("output_format") == "mov"
                )
                mime = "video/quicktime" if sent_mov else "video/mp4"
                raw_meta = task.model_dump() if hasattr(task, "model_dump") else {}
                usage_obj = getattr(task, "usage", None)
                if usage_obj is not None and "usage" not in raw_meta:
                    if hasattr(usage_obj, "model_dump"):
                        raw_meta["usage"] = usage_obj.model_dump()
                    elif isinstance(usage_obj, dict):
                        raw_meta["usage"] = dict(usage_obj)
                    else:
                        usage_dict: dict[str, Any] = {}
                        for fld in ("completion_tokens", "total_tokens", "prompt_tokens"):
                            val = getattr(usage_obj, fld, None)
                            if val is not None:
                                usage_dict[fld] = val
                        tool_u = getattr(usage_obj, "tool_usage", None)
                        if tool_u is not None:
                            if hasattr(tool_u, "model_dump"):
                                usage_dict["tool_usage"] = tool_u.model_dump()
                            elif isinstance(tool_u, dict):
                                usage_dict["tool_usage"] = dict(tool_u)
                            else:
                                ws_val = getattr(tool_u, "web_search", None)
                                if ws_val is not None:
                                    usage_dict["tool_usage"] = {"web_search": ws_val}
                        if usage_dict:
                            raw_meta["usage"] = usage_dict

                web_search_calls: int | None = None
                usage_meta = raw_meta.get("usage")
                if isinstance(usage_meta, dict):
                    tool_usage = usage_meta.get("tool_usage")
                    if isinstance(tool_usage, dict) and tool_usage.get("web_search") is not None:
                        try:
                            web_search_calls = int(tool_usage["web_search"])
                        except (TypeError, ValueError):
                            web_search_calls = None
                if web_search_calls is None and usage_obj is not None:
                    tool_u_obj = (
                        usage_obj.get("tool_usage")
                        if isinstance(usage_obj, dict)
                        else getattr(usage_obj, "tool_usage", None)
                    )
                    if tool_u_obj is not None:
                        ws_raw = (
                            tool_u_obj.get("web_search")
                            if isinstance(tool_u_obj, dict)
                            else getattr(tool_u_obj, "web_search", None)
                        )
                        if ws_raw is not None:
                            try:
                                web_search_calls = int(ws_raw)
                            except (TypeError, ValueError):
                                web_search_calls = None
                if web_search_calls is not None:
                    raw_meta["web_search_calls"] = web_search_calls

                if last_frame_url:
                    raw_meta["last_frame_url"] = last_frame_url
                if eff_req_id and not raw_meta.get("request_id"):
                    raw_meta["request_id"] = eff_req_id
                served_model_out: str | None = None
                if not clean_resume_id and fallback_from_model:
                    served_model_out = wire_model_id
                    raw_meta["served_model"] = served_model_out
                    raw_meta["fallback_from"] = fallback_from_model
                elif clean_resume_id:
                    task_model = str(
                        getattr(task, "model", "") or raw_meta.get("model") or ""
                    ).strip()
                    if (
                        task_model
                        and _resolve_ark_video_model_id(task_model).lower()
                        != requested_wire_model_id.lower()
                    ):
                        served_model_out = task_model
                        raw_meta["served_model"] = served_model_out
                        raw_meta.setdefault("fallback_from", requested_wire_model_id)
                if served_model_out:
                    if isinstance(raw_meta.get("usage"), dict):
                        raw_meta["usage"]["served_model"] = served_model_out
                    else:
                        raw_meta["usage"] = {"served_model": served_model_out}
                return MediaGenerationResult(
                    provider=self.provider_name,
                    model_id=req.model_id,
                    media_url=video_url,
                    mime_type=mime,
                    vendor_task_id=task_id,
                    extra_media_urls=[last_frame_url] if last_frame_url else [],
                    metadata=raw_meta,
                    vendor_request_id=eff_req_id,
                )

            if status_low in ("failed", "cancelled", "canceled", "expired"):
                task_err_obj = getattr(task, "error", None)
                task_err_code = (
                    task_err_obj.get("code")
                    if isinstance(task_err_obj, dict)
                    else getattr(task_err_obj, "code", None)
                )
                err_str = _format_task_error(task_err_obj, status)
                raw_err = f"Volcengine video task {task_id} ended with {err_str}"
                friendly = translate_volcengine_error(RuntimeError(raw_err), model_id=wire_model_id)
                err: Exception = friendly if friendly is not None else RuntimeError(raw_err)
                err._vendor_task_terminal = True  # type: ignore[attr-defined]
                _attach_video_err_ids(
                    err,
                    task_id=task_id,
                    request_id=eff_req_id,
                    code=task_err_code,
                )
                raise err

            if on_progress:
                if status_low in ("queued", "pending", "submitted"):
                    est_progress = min(25, 10 + attempt * 2)
                    await _safe_progress(on_progress, est_progress, f"方舟排队中 ({status_low})...")
                elif status_low == "running":
                    running_attempts += 1
                    est_progress = min(85, 25 + running_attempts * 3)
                    await _safe_progress(on_progress, est_progress, "方舟渲染中...")
                else:
                    est_progress = min(25, 10 + attempt * 2)
                    await _safe_progress(
                        on_progress,
                        est_progress,
                        f"方舟排队中 ({status_low or 'pending'})...",
                    )

        timeout_err = VendorPollingTimeoutError(
            f"Volcengine video task {task_id} timed out after {timeout_seconds}s.",
            vendor_task_id=task_id,
            elapsed_seconds=timeout_seconds,
        )
        _attach_video_err_ids(timeout_err, task_id=task_id, request_id=last_req_id)
        raise timeout_err
