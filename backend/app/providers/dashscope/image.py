"""Alibaba Cloud Bailian (DashScope / Model Studio) Multimodal Image Generation provider.

Supports:
- `qwen-image-3.0-pro`: Poster & typography specialist (max 3 ref images, `W*H` within `512..2048`)
- `wan2.7-image-pro`: 4K photorealistic & sequential group image generation (max 4 ref images, `W*H` within `768..4096`)
"""

from __future__ import annotations

import contextlib
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import quote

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
    ImageGenerationRequest,
    ImageGenProvider,
    MediaGenerationResult,
    ProgressCallback,
    VendorPollingTimeoutError,
    coerce_enum_str,
)
from app.providers.dashscope.video import (
    _INLINE_DATA_URI_UPLOAD_THRESHOLD_BYTES,
    _TRANSIENT_POLL_HTTP_STATUSES,
    HAPPYWAN_TASK_PATH_PREFIX,
    _attach_vendor_ids,
    _bare_dashscope_model,
    _decoded_data_uri_exceeds,
    _extract_dashscope_request_id,
    resolve_dashscope_flexible_base_url,
    translate_dashscope_error,
    upload_data_uri_to_dashscope_oss,
)
from app.services.usage_audit import notify_current_audit_vendor_ids

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient

DASHSCOPE_MULTIMODAL_GENERATION_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
QWEN_IMAGE_3_0_PRO_MODEL_ID = "qwen-image-3.0-pro"
WAN_2_7_IMAGE_PRO_MODEL_ID = "wan2.7-image-pro"
_MAX_IMAGE_POLL_TRANSIENT_ERRORS = 4

_DIM_RE = re.compile(r"^\s*(\d+)\s*[xX*×]\s*(\d+)\s*$")

# Strict 16-aligned asterisk `"W*H"` dimension tables:
# - `qwen-image-3.0-pro`: every dimension strictly within [512, 2048]
_QWEN_IMAGE_SIZE_TABLE: dict[str, dict[str, str]] = {
    "1K": {
        "1:1": "1024*1024",
        "16:9": "1280*720",
        "9:16": "720*1280",
        "4:3": "1152*864",
        "3:4": "864*1152",
        "3:2": "1248*832",
        "2:3": "832*1248",
        "4:5": "896*1120",
        "21:9": "1344*576",
    },
    "2K": {
        "1:1": "2048*2048",
        "16:9": "2048*1152",
        "9:16": "1152*2048",
        "4:3": "2048*1536",
        "3:4": "1536*2048",
        "3:2": "2016*1344",
        "2:3": "1344*2016",
        "4:5": "1600*2000",
        "21:9": "2016*864",
    },
}

# - `wan2.7-image-pro`: every dimension strictly within [768, 4096]
_WAN_IMAGE_SIZE_TABLE: dict[str, dict[str, str]] = {
    "1K": {
        "1:1": "1024*1024",
        "16:9": "1376*768",
        "9:16": "768*1376",
        "4:3": "1152*864",
        "3:4": "864*1152",
        "3:2": "1248*832",
        "2:3": "832*1248",
        "4:5": "896*1120",
        "21:9": "1792*768",
    },
    "2K": {
        "1:1": "2048*2048",
        "16:9": "2560*1440",
        "9:16": "1440*2560",
        "4:3": "2304*1728",
        "3:4": "1728*2304",
        "3:2": "2496*1664",
        "2:3": "1664*2496",
        "4:5": "1792*2240",
        "21:9": "2688*1152",
    },
    "4K": {
        "1:1": "4096*4096",
        "16:9": "3840*2160",
        "9:16": "2160*3840",
        "4:3": "3840*2880",
        "3:4": "2880*3840",
        "3:2": "3840*2560",
        "2:3": "2560*3840",
        "4:5": "3072*3840",
        "21:9": "4032*1728",
    },
}


def is_qwen_image_model(model_id: str | None) -> bool:
    bare = _bare_dashscope_model(model_id).lower().replace("_", "-")
    return bare.startswith("qwen-image")


def normalize_dashscope_image_model_id(model_id: str | None) -> str:
    bare = _bare_dashscope_model(model_id)
    if not bare:
        return QWEN_IMAGE_3_0_PRO_MODEL_ID
    low = bare.lower().replace("_", "-")
    if low in ("qwen-image-3.0-pro", "qwen-image-3-0-pro", "qwen-image-3-pro", "qwen-image"):
        return QWEN_IMAGE_3_0_PRO_MODEL_ID
    if low in ("wan2.7-image-pro", "wan-2.7-image-pro", "wan2-7-image-pro", "wan-image-pro"):
        return WAN_2_7_IMAGE_PRO_MODEL_ID
    return bare


def _align_16_clamped(val: float, min_dim: int, max_dim: int) -> int:
    aligned = int(round(val / 16.0)) * 16
    return max(min_dim, min(max_dim, aligned))


_WAN_I2I_MAX_PIXELS = 4_194_304


def resolve_dashscope_image_size(
    size: str | None,
    ratio: str | None,
    *,
    model_id: str | None = None,
    has_reference_images: bool = False,
) -> tuple[str, int, int]:
    """Resolve `(size, ratio)` into DashScope asterisk `"W*H"` (`*`, never `x`) and `(width, height)`."""
    is_qwen = is_qwen_image_model(model_id)
    min_dim, max_dim = (512, 2048) if is_qwen else (768, 4096)

    raw_size = str(size or "2K").strip()
    m = _DIM_RE.match(raw_size)
    if m:
        w = int(m.group(1))
        h = int(m.group(2))
        if w <= 0 or h <= 0:
            raise ValueError("百炼图片尺寸宽高必须为正整数（如 2048*2048）")
        if max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            w = int(round(w * scale))
            h = int(round(h * scale))
        if has_reference_images and w * h > _WAN_I2I_MAX_PIXELS:
            area_scale = math.sqrt(_WAN_I2I_MAX_PIXELS / float(w * h))
            w = max(min_dim, int(math.floor(w * area_scale)))
            h = max(min_dim, int(math.floor(h * area_scale)))
        if min(w, h) < min_dim:
            scale_up = min_dim / float(min(w, h))
            cand_w = int(round(w * scale_up))
            cand_h = int(round(h * scale_up))
            if max(cand_w, cand_h) <= max_dim and (
                not has_reference_images or cand_w * cand_h <= _WAN_I2I_MAX_PIXELS
            ):
                w = cand_w
                h = cand_h
        w_aligned = _align_16_clamped(w, min_dim, max_dim)
        h_aligned = _align_16_clamped(h, min_dim, max_dim)
        if has_reference_images and w_aligned * h_aligned > _WAN_I2I_MAX_PIXELS:
            while w_aligned * h_aligned > _WAN_I2I_MAX_PIXELS and max(w_aligned, h_aligned) > min_dim:
                if w_aligned >= h_aligned and w_aligned - 16 >= min_dim:
                    w_aligned -= 16
                elif h_aligned - 16 >= min_dim:
                    h_aligned -= 16
                else:
                    break
        return f"{w_aligned}*{h_aligned}", w_aligned, h_aligned

    tier = raw_size.upper()
    if tier in ("720P", "1K"):
        eff_tier = "1K"
    elif tier == "4K":
        eff_tier = "2K" if (is_qwen or has_reference_images) else "4K"
    else:
        # Both 1.5K, 1080P, 2K, and unknown labels resolve cleanly to 2K
        eff_tier = "2K"

    clean_ratio = str(ratio or "").strip()
    if not clean_ratio or clean_ratio.lower() in ("auto", "adaptive"):
        clean_ratio = "1:1"

    table = _QWEN_IMAGE_SIZE_TABLE if is_qwen else _WAN_IMAGE_SIZE_TABLE
    tier_map = table.get(eff_tier, table["2K"])
    wh_star = tier_map.get(clean_ratio, tier_map["1:1"])
    w_str, h_str = wh_star.split("*", 1)
    return wh_star, int(w_str), int(h_str)


def _extract_image_urls_from_output(output: Any) -> list[str]:
    if not isinstance(output, dict):
        return []
    urls: list[str] = []
    choices = output.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict):
                        u = str(item.get("image") or item.get("url") or "").strip()
                        if u and u not in urls:
                            urls.append(u)
    results = output.get("results")
    if isinstance(results, list):
        for r_item in results:
            if isinstance(r_item, dict):
                u = str(r_item.get("url") or r_item.get("image") or "").strip()
                if u and u not in urls:
                    urls.append(u)
    return urls


def _resolve_sequential_count(params: dict[str, Any]) -> tuple[bool, int]:
    """Inspect request params for Wan 2.7 sequential group generation request."""
    enable_seq = _parse_bool(params.get("enable_sequential"), default=False)
    if str(params.get("sequential_image_generation") or "").strip().lower() in ("auto", "true", "enabled"):
        enable_seq = True

    raw_cnt: Any = params.get("n")
    if raw_cnt is None:
        raw_cnt = params.get("image_count")
    if raw_cnt is None:
        raw_cnt = params.get("sequential_count")
    if raw_cnt is None and isinstance(params.get("sequential_image_generation_options"), dict):
        raw_cnt = params["sequential_image_generation_options"].get("max_images")

    count = 1
    if raw_cnt is not None and not isinstance(raw_cnt, bool):
        try:
            count = max(1, min(8, int(raw_cnt)))
        except (TypeError, ValueError):
            count = 1
    if count > 1 and (
        enable_seq
        or "sequential_count" in params
        or "sequential_image_generation_options" in params
    ):
        enable_seq = True
    return enable_seq, count


class DashScopeImageProvider(ImageGenProvider):
    """Alibaba Cloud Bailian image generation provider (`qwen-image-3.0-pro` & `wan2.7-image-pro`)."""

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
                timeout=httpx.Timeout(180.0, connect=20.0), trust_env=False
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
                timeout=httpx.Timeout(180.0, connect=20.0),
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
        cli = self._http_client
        self._http_client = None
        self._http_client_loop_id = None
        await _close_client_safely(cli)

    def _resolve_credentials(self) -> tuple[str, str]:
        api_key = (self.settings.dashscope_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中配置你的百炼 API Key"
            )
        base_url = resolve_dashscope_flexible_base_url(self.settings.dashscope_base_url)
        return api_key, base_url

    def build_create_payload(self, req: ImageGenerationRequest) -> tuple[dict[str, Any], int, int]:
        """Build official DashScope `multimodal-generation/generation` JSON payload."""
        wire_model = normalize_dashscope_image_model_id(req.model_id)
        is_qwen = is_qwen_image_model(wire_model)
        max_refs = 3 if is_qwen else 4
        params = dict(req.params or {})

        raw_refs = (
            getattr(req, "reference_image_urls", None)
            or getattr(req, "reference_images", None)
            or []
        )
        ref_urls = [str(u).strip() for u in raw_refs if str(u or "").strip()]
        clean_mask = str(req.mask_image_url or "").strip()
        if clean_mask:
            ref_urls = [u for u in ref_urls if u != clean_mask]
            if ref_urls:
                ref_urls.insert(1, clean_mask)
            else:
                ref_urls.append(clean_mask)
        ref_urls = ref_urls[:max_refs]

        eff_ratio = (
            req.ratio
            or getattr(req, "aspect_ratio", None)
            or params.get("aspect_ratio")
            or params.get("ratio")
        )
        eff_size = req.size or str(params.get("size") or "2K")
        wh_star, width, height = resolve_dashscope_image_size(
            eff_size,
            str(eff_ratio) if eff_ratio is not None else None,
            model_id=wire_model,
            has_reference_images=bool(ref_urls),
        )

        content: list[dict[str, Any]] = [{"image": u} for u in ref_urls]
        content.append({"text": (req.prompt or "").strip()[:2000]})

        watermark_val = (
            _parse_bool(params["watermark"], default=False)
            if "watermark" in params and params["watermark"] is not None
            else _parse_bool(req.watermark, default=False)
        )
        parameters: dict[str, Any] = {
            "size": wh_star,
            "watermark": watermark_val,
            "prompt_extend": _parse_bool(params.get("prompt_extend"), default=True),
        }

        neg_prompt = str(params.get("negative_prompt") or "").strip()[:500]
        if neg_prompt:
            parameters["negative_prompt"] = neg_prompt

        if params.get("seed") is not None and not isinstance(params.get("seed"), bool):
            try:
                parameters["seed"] = int(params["seed"])
            except (TypeError, ValueError):
                pass

        if not is_qwen:
            enable_seq, seq_count = _resolve_sequential_count(params)
            if enable_seq:
                parameters["enable_sequential"] = True
                parameters["n"] = max(2, seq_count) if seq_count > 1 else 4
            elif seq_count > 1:
                parameters["n"] = min(4, seq_count)

        payload = {
            "model": wire_model,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": content,
                    }
                ]
            },
            "parameters": parameters,
        }
        return payload, width, height

    async def generate_image(
        self,
        req: ImageGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
        poll_interval_seconds: float = 3.0,
        timeout_seconds: float = 300.0,
        cancel_check: Callable[[], Awaitable[bool]] | None = None,
    ) -> MediaGenerationResult:
        api_key, base_url = self._resolve_credentials()
        await _raise_if_cancelled(cancel_check)
        payload, exp_w, exp_h = self.build_create_payload(req)
        wire_model = payload["model"]

        await _safe_progress(on_progress, 15, f"正在调用阿里云百炼 {wire_model} 生图...")

        url = f"{base_url}{DASHSCOPE_MULTIMODAL_GENERATION_PATH}"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        messages = (payload.get("input") or {}).get("messages") or []
        first_msg_content = (
            messages[0].get("content")
            if messages and isinstance(messages[0], dict) and isinstance(messages[0].get("content"), list)
            else []
        )

        async with self._borrow_http_client() as client:
            for item in first_msg_content:
                if not isinstance(item, dict):
                    continue
                img_val = str(item.get("image") or "").strip()
                if img_val.lower().startswith("data:image/") and _decoded_data_uri_exceeds(
                    img_val, _INLINE_DATA_URI_UPLOAD_THRESHOLD_BYTES
                ):
                    mime_hdr = img_val[5:64].split(";", 1)[0].strip().lower()
                    if "jpeg" in mime_hdr or "jpg" in mime_hdr:
                        def_ext = ".jpg"
                    elif "webp" in mime_hdr:
                        def_ext = ".webp"
                    else:
                        def_ext = ".png"
                    item["image"] = await upload_data_uri_to_dashscope_oss(
                        client,
                        api_key=api_key,
                        base_url=base_url,
                        model=wire_model,
                        data_uri=img_val,
                        default_ext=def_ext,
                    )

            if any(
                isinstance(item, dict)
                and str(item.get("image") or "").strip().lower().startswith("oss://")
                for item in first_msg_content
            ):
                headers["X-DashScope-OssResourceResolve"] = "enable"

            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"连接阿里云百炼生图服务失败（{base_url}）：{exc}") from exc

            try:
                body: Any = resp.json()
            except ValueError:
                body = resp.text

            req_id = _extract_dashscope_request_id(body, resp)
            if resp.status_code >= 400 or (isinstance(body, dict) and body.get("code")):
                err = translate_dashscope_error(
                    resp.status_code,
                    body,
                    model_id=wire_model,
                    base_url=base_url,
                )
                raise _attach_vendor_ids(err, request_id=req_id)

            output = body.get("output") if isinstance(body, dict) else {}
            urls = _extract_image_urls_from_output(output)
            task_id = str((output or {}).get("task_id") or "").strip() if isinstance(output, dict) else ""

            if task_id:
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(
                        vendor_task_id=task_id,
                        vendor_request_id=req_id,
                    )
            elif req_id:
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(vendor_request_id=req_id)

            # Optional async task polling fallback if Bailian returns `output.task_id` without immediate URLs
            if not urls and task_id:
                poll_url = f"{base_url}{HAPPYWAN_TASK_PATH_PREFIX}/{quote(task_id, safe='')}"
                poll_headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                }
                deadline = time.monotonic() + timeout_seconds
                consecutive_poll_errors = 0
                last_poll_req_id: str | None = req_id
                while time.monotonic() < deadline:
                    await _raise_if_cancelled(cancel_check)
                    await _sleep_with_cancel(poll_interval_seconds, cancel_check)
                    poll_resp: httpx.Response | None = None
                    poll_body: Any = None
                    poll_req_id: str | None = last_poll_req_id
                    while True:
                        await _raise_if_cancelled(cancel_check)
                        try:
                            poll_resp = await client.get(poll_url, headers=poll_headers)
                        except httpx.HTTPError as poll_exc:
                            consecutive_poll_errors += 1
                            if (
                                consecutive_poll_errors > _MAX_IMAGE_POLL_TRANSIENT_ERRORS
                                or time.monotonic() >= deadline
                            ):
                                _attach_vendor_ids(
                                    poll_exc,
                                    task_id=task_id,
                                    request_id=last_poll_req_id,
                                )
                                raise
                            backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                            logger.warning(
                                "Transient poll error (%d/%d) for DashScope image task %s: %s; retrying in %.1fs",
                                consecutive_poll_errors,
                                _MAX_IMAGE_POLL_TRANSIENT_ERRORS,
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
                        cand_req_id = _extract_dashscope_request_id(poll_body, poll_resp)
                        if cand_req_id:
                            last_poll_req_id = cand_req_id
                        poll_req_id = last_poll_req_id

                        if poll_resp.status_code in _TRANSIENT_POLL_HTTP_STATUSES:
                            consecutive_poll_errors += 1
                            if (
                                consecutive_poll_errors > _MAX_IMAGE_POLL_TRANSIENT_ERRORS
                                or time.monotonic() >= deadline
                            ):
                                err_trans = translate_dashscope_error(
                                    poll_resp.status_code,
                                    poll_body,
                                    model_id=wire_model,
                                    base_url=base_url,
                                )
                                raise _attach_vendor_ids(
                                    err_trans,
                                    task_id=task_id,
                                    request_id=poll_req_id,
                                )
                            backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                            logger.warning(
                                "Transient HTTP %s poll status (%d/%d) for DashScope image task %s; retrying in %.1fs",
                                poll_resp.status_code,
                                consecutive_poll_errors,
                                _MAX_IMAGE_POLL_TRANSIENT_ERRORS,
                                task_id,
                                backoff,
                            )
                            await _sleep_with_cancel(backoff, cancel_check)
                            continue

                        consecutive_poll_errors = 0
                        break
                    assert poll_resp is not None

                    if poll_resp.status_code >= 400:
                        err_p = translate_dashscope_error(
                            poll_resp.status_code,
                            poll_body,
                            model_id=wire_model,
                            base_url=base_url,
                        )
                        raise _attach_vendor_ids(err_p, task_id=task_id, request_id=poll_req_id)
                    p_out = poll_body.get("output") if isinstance(poll_body, dict) else {}
                    st = coerce_enum_str((p_out or {}).get("task_status")).upper()
                    if st == "SUCCEEDED":
                        urls = _extract_image_urls_from_output(p_out)
                        body = poll_body
                        req_id = poll_req_id
                        break
                    if st in ("FAILED", "CANCELED", "CANCELLED", "EXPIRED", "UNKNOWN"):
                        err_f = translate_dashscope_error(
                            None,
                            poll_body,
                            model_id=wire_model,
                            base_url=base_url,
                        )
                        raise _attach_vendor_ids(err_f, task_id=task_id, request_id=poll_req_id)
                if not urls:
                    raise VendorPollingTimeoutError(
                        f"阿里云百炼 {wire_model} 生图任务 {task_id} 轮询超时",
                        vendor_task_id=task_id,
                        elapsed_seconds=timeout_seconds,
                    )

            if not urls:
                err_empty = translate_dashscope_error(
                    resp.status_code,
                    body,
                    model_id=wire_model,
                    base_url=base_url,
                )
                raise _attach_vendor_ids(err_empty, task_id=task_id or None, request_id=req_id)

            await _safe_progress(on_progress, 85, "图片生成完成，正在转存至对象存储...")

            raw_usage = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else {}
            usage: dict[str, Any] = dict(raw_usage)
            usage.setdefault("image_count", len(urls))
            width_val = usage.get("width") or exp_w
            height_val = usage.get("height") or exp_h
            mime = "image/jpeg" if str(req.output_format or "").lower() in ("jpg", "jpeg") else "image/png"

            metadata: dict[str, Any] = {
                "request_id": req_id,
                "extra_image_urls": urls[1:],
                "all_image_urls": list(urls),
                "width": width_val,
                "height": height_val,
                "image_count": len(urls),
                "usage": usage,
            }
            if task_id:
                metadata["task_id"] = task_id
                metadata["vendor_task_id"] = task_id

            return MediaGenerationResult(
                provider=self.provider_name,
                model_id=req.model_id,
                media_url=urls[0],
                mime_type=mime,
                vendor_task_id=task_id or None,
                extra_media_urls=urls[1:],
                metadata=metadata,
                vendor_request_id=req_id,
            )
