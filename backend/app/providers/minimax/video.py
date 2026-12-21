"""MiniMax Open Platform Dual-Protocol VideoGenProvider (`MiniMax-H3` V2 + `MiniMax-Hailuo-2.3*` V1).

Implements:
- V2 Multimodal Protocol (`MiniMax-H3`):
  `POST /v2/video_generation` -> `GET /v2/query/video_generation/{task_id}` (`vendor_task_id = "v2:{id}"`)
- V1 Hailuo Protocol (`MiniMax-Hailuo-2.3`, `MiniMax-Hailuo-2.3-Fast`):
  `POST /v1/video_generation` -> `GET /v1/query/video_generation?task_id={id}`
  -> `GET /v1/files/retrieve?file_id={file_id}` (`vendor_task_id = "v1:{id}"`)
"""

from __future__ import annotations

import contextlib
import logging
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
    MediaGenerationResult,
    ProgressCallback,
    VendorPollingTimeoutError,
    VideoGenerationRequest,
    VideoGenProvider,
    coerce_enum_str,
)
from app.providers.minimax.audio import (
    DEFAULT_MINIMAX_BASE_URL,
    _attach_minimax_err_meta,
    _check_minimax_base_resp,
    _extract_minimax_trace_id,
    resolve_minimax_root_url,
)
from app.services.usage_audit import notify_current_audit_vendor_ids

logger = logging.getLogger(__name__)
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_MAX_CONSECUTIVE_POLL_ERRORS = 10
_TRANSIENT_POLL_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

_MINIMAX_VIDEO_CANONICAL_MODELS: dict[str, str] = {
    "minimax-h3": "MiniMax-H3",
    "h3": "MiniMax-H3",
    "hailuo-h3": "MiniMax-H3",
    "minimax-hailuo-2.3": "MiniMax-Hailuo-2.3",
    "hailuo-2.3": "MiniMax-Hailuo-2.3",
    "hailuo-2-3": "MiniMax-Hailuo-2.3",
    "minimax-hailuo-2.3-fast": "MiniMax-Hailuo-2.3-Fast",
    "hailuo-2.3-fast": "MiniMax-Hailuo-2.3-Fast",
    "hailuo-2-3-fast": "MiniMax-Hailuo-2.3-Fast",
}


def normalize_minimax_video_model_id(model_id: str | None) -> str:
    raw = (model_id or "").strip()
    bare = raw.split(":", 1)[1].strip() if ":" in raw else raw
    if not bare:
        return "MiniMax-H3"
    return _MINIMAX_VIDEO_CANONICAL_MODELS.get(bare.lower(), bare)


def is_minimax_v2_video_model(model_id: str | None) -> bool:
    return "h3" in normalize_minimax_video_model_id(model_id).lower()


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


def _get_ref_audios(request: VideoGenerationRequest) -> list[str]:
    vals = (
        getattr(request, "reference_audio_urls", None)
        or getattr(request, "reference_audios", None)
        or []
    )
    return [str(u).strip() for u in vals if str(u or "").strip()]


class MiniMaxVideoProvider(VideoGenProvider):
    """MiniMax Hailuo async video generation provider (V2 `MiniMax-H3` & V1 `MiniMax-Hailuo-2.3*`)."""

    provider_name = "minimax"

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

    def _resolve_credentials(self) -> tuple[str, str]:
        api_key = str(getattr(self.settings, "minimax_api_key", "") or "").strip()
        if api_key.lower().startswith("bearer "):
            api_key = api_key[7:].strip()
        if not api_key:
            raise RuntimeError(
                "未配置 MiniMax API Key，请先在「个人设置 → 模型服务」中配置你的 MiniMax API Key"
            )
        raw_base = str(
            getattr(self.settings, "minimax_base_url", DEFAULT_MINIMAX_BASE_URL)
            or DEFAULT_MINIMAX_BASE_URL
        ).strip()
        root_url = resolve_minimax_root_url(raw_base)
        return api_key, root_url

    def build_v2_create_payload(self, request: VideoGenerationRequest) -> dict[str, Any]:
        """Build V2 `POST /v2/video_generation` JSON payload for `MiniMax-H3`."""
        wire_model = normalize_minimax_video_model_id(request.model_id)
        ref_imgs = _get_ref_images(request)
        ref_vids = _get_ref_videos(request)
        ref_auds = _get_ref_audios(request)
        for vid_u in ref_vids:
            if vid_u.startswith("data:"):
                raise ValueError(
                    "海螺 MiniMax-H3 参考视频不支持本地 Base64 内联输入，"
                    "请使用公网可访问的 http(s):// 视频链接或配置对象存储（S3/OSS/TOS）"
                )
        for aud_u in ref_auds:
            if aud_u.startswith("data:"):
                raise ValueError(
                    "海螺 MiniMax-H3 参考音频不支持本地 Base64 内联输入，"
                    "请使用公网可访问的 http(s):// 音频链接或配置对象存储（S3/OSS/TOS）"
                )
        frame_cnt = int(bool(request.first_frame_url)) + int(bool(request.last_frame_url))
        capped_ref_imgs = ref_imgs[: max(0, 4 - frame_cnt)]
        capped_ref_vids = ref_vids[:1]
        capped_ref_auds = ref_auds[:1]

        content: list[dict[str, Any]] = []
        clean_prompt = (request.prompt or "").strip()[:4000]
        if clean_prompt:
            content.append({"type": "text", "text": clean_prompt})
        if request.first_frame_url:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": request.first_frame_url},
                    "role": "first_frame",
                }
            )
        if request.last_frame_url:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": request.last_frame_url},
                    "role": "last_frame",
                }
            )
        for img_u in capped_ref_imgs:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": img_u},
                    "role": "reference",
                }
            )
        for vid_u in capped_ref_vids:
            content.append(
                {
                    "type": "video_url",
                    "video_url": {"url": vid_u},
                    "role": "reference",
                }
            )
        for aud_u in capped_ref_auds:
            content.append(
                {
                    "type": "audio_url",
                    "audio_url": {"url": aud_u},
                    "role": "reference",
                }
            )
        if not content:
            raise ValueError("海螺 MiniMax-H3 视频生成需要提供提示词或参考素材")

        if request.draft:
            res_upper = "480P"
        else:
            raw_res = str(request.resolution or "768p").strip().lower()
            if raw_res == "480p":
                res_upper = "480P"
            elif raw_res in ("1080p", "2k", "4k"):
                res_upper = "2K"
            else:
                res_upper = "768P"

        raw_dur = int(request.duration_seconds) if int(request.duration_seconds) > 0 else 5
        duration = max(4, min(15, raw_dur))

        has_visual_refs = bool(
            request.first_frame_url or request.last_frame_url or capped_ref_imgs or capped_ref_vids
        )
        raw_ratio = str(request.ratio or "16:9").strip()
        if not has_visual_refs and raw_ratio.lower() in ("adaptive", "auto", ""):
            eff_ratio = "16:9"
        else:
            eff_ratio = raw_ratio or "16:9"

        return {
            "model": wire_model,
            "content": content,
            "resolution": res_upper,
            "duration": duration,
            "ratio": eff_ratio,
            "generate_audio": _parse_bool(request.generate_audio, default=True),
        }

    def build_v1_create_payload(self, request: VideoGenerationRequest) -> dict[str, Any]:
        """Build V1 `POST /v1/video_generation` JSON payload for `MiniMax-Hailuo-2.3*`."""
        wire_model = normalize_minimax_video_model_id(request.model_id)
        ref_imgs = _get_ref_images(request)
        explicit_first = str(request.first_frame_url or "").strip() or None
        last_img = str(request.last_frame_url or "").strip() or None
        if explicit_first:
            first_img: str | None = explicit_first
        elif ref_imgs:
            non_last_refs = [u for u in ref_imgs if u != last_img] if last_img else ref_imgs
            first_img = non_last_refs[0] if non_last_refs else None
        else:
            first_img = None

        if last_img and first_img:
            raise ValueError(
                "MiniMax-Hailuo-2.3 系列仅支持首帧图生视频，不支持首尾帧插值（last_frame_image）；"
                "首尾帧过渡请切换至 minimax:MiniMax-H3"
            )
        if last_img and not first_img:
            first_img = last_img

        raw_res = str(request.resolution or "768p").strip().lower()
        res_upper = "1080P" if (not request.draft and raw_res in ("1080p", "2k", "4k")) else "768P"
        raw_dur = int(request.duration_seconds) if int(request.duration_seconds) > 0 else 6
        duration = 6 if res_upper == "1080P" else (10 if raw_dur >= 8 else 6)

        params = dict(request.params or {})
        payload: dict[str, Any] = {
            "model": wire_model,
            "prompt": (request.prompt or "").strip()[:2000],
            "resolution": res_upper,
            "duration": duration,
            "prompt_optimizer": _parse_bool(params.get("prompt_optimizer"), default=True),
        }
        if params.get("fast_pretreatment") is not None:
            payload["fast_pretreatment"] = _parse_bool(params.get("fast_pretreatment"))
        if first_img:
            payload["first_frame_image"] = first_img
        return payload

    def build_create_payload(self, request: VideoGenerationRequest) -> dict[str, Any]:
        if is_minimax_v2_video_model(request.model_id):
            return self.build_v2_create_payload(request)
        return self.build_v1_create_payload(request)

    async def _retrieve_file_download_url(
        self,
        client: httpx.AsyncClient,
        *,
        root_url: str,
        api_key: str,
        file_id: str,
        vendor_task_id: str,
    ) -> tuple[str, str | None]:
        retrieve_url = f"{root_url}/v1/files/retrieve?file_id={quote(file_id, safe='')}"
        resp = await client.get(
            retrieve_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
        )
        try:
            body: Any = resp.json()
        except ValueError:
            body = resp.text
        _check_minimax_base_resp(body, http_status=resp.status_code, resp=resp)
        trace_id = _extract_minimax_trace_id(body, resp)
        file_obj = body.get("file") if isinstance(body, dict) and isinstance(body.get("file"), dict) else {}
        dl_url = str(
            file_obj.get("download_url")
            or (body.get("download_url") if isinstance(body, dict) else "")
            or ""
        ).strip()
        if not dl_url:
            err = RuntimeError(f"MiniMax 视频任务 {vendor_task_id} 文件检索未返回 download_url")
            raise _attach_minimax_err_meta(err, task_id=vendor_task_id, request_id=trace_id)
        return dl_url, trace_id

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
        api_key, root_url = self._resolve_credentials()
        await _raise_if_cancelled(cancel_check)

        requested_wire_model = normalize_minimax_video_model_id(request.model_id)
        wire_model = requested_wire_model
        clean_resume = (resume_task_id or "").strip()
        if clean_resume.lower().startswith("v2:"):
            is_v2 = True
            raw_task_id = clean_resume[3:].strip()
            vendor_task_id = f"v2:{raw_task_id}"
        elif clean_resume.lower().startswith("v1:"):
            is_v2 = False
            raw_task_id = clean_resume[3:].strip()
            vendor_task_id = f"v1:{raw_task_id}"
        elif clean_resume:
            is_v2 = is_minimax_v2_video_model(wire_model)
            raw_task_id = clean_resume
            vendor_task_id = f"{'v2' if is_v2 else 'v1'}:{raw_task_id}"
        else:
            is_v2 = is_minimax_v2_video_model(wire_model)
            raw_task_id = ""
            vendor_task_id = ""
        if clean_resume and not raw_task_id:
            raise ValueError(f"无效的 MiniMax 视频恢复任务 ID: {resume_task_id!r}")

        payload = (
            self.build_v2_create_payload(request)
            if is_v2
            else self.build_v1_create_payload(request)
        )
        served_model: str | None = None
        fallback_from: str | None = None
        if (
            not is_v2
            and wire_model == "MiniMax-Hailuo-2.3-Fast"
            and not payload.get("first_frame_image")
        ):
            fallback_from = "MiniMax-Hailuo-2.3-Fast"
            wire_model = "MiniMax-Hailuo-2.3"
            served_model = "MiniMax-Hailuo-2.3"
            payload = {**payload, "model": "MiniMax-Hailuo-2.3"}

        eff_duration = int(payload.get("duration") or request.duration_seconds or 6)
        eff_res = str(payload.get("resolution") or "768P").lower()

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        async with self._borrow_http_client() as client:
            submit_trace_id: str | None = None
            if clean_resume:
                await _safe_progress(
                    on_progress, 12, f"正在恢复轮询已有 MiniMax 海螺视频任务 ({vendor_task_id})..."
                )
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(vendor_task_id=vendor_task_id)
            else:
                create_url = (
                    f"{root_url}/v2/video_generation"
                    if is_v2
                    else f"{root_url}/v1/video_generation"
                )
                await _safe_progress(
                    on_progress, 8, f"正在提交 MiniMax {wire_model} 视频异步任务..."
                )
                try:
                    create_resp = await client.post(create_url, headers=headers, json=payload)
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"连接 MiniMax 视频服务失败（{root_url}）：{exc}") from exc

                try:
                    create_body: Any = create_resp.json()
                except ValueError:
                    create_body = create_resp.text

                if (
                    not is_v2
                    and wire_model == "MiniMax-Hailuo-2.3-Fast"
                    and isinstance(create_body, dict)
                ):
                    br_sub = (
                        create_body.get("base_resp")
                        if isinstance(create_body.get("base_resp"), dict)
                        else {}
                    )
                    if br_sub.get("status_code") == 2013:
                        fallback_from = "MiniMax-Hailuo-2.3-Fast"
                        wire_model = "MiniMax-Hailuo-2.3"
                        served_model = "MiniMax-Hailuo-2.3"
                        payload = {**payload, "model": "MiniMax-Hailuo-2.3"}
                        try:
                            create_resp = await client.post(create_url, headers=headers, json=payload)
                        except httpx.HTTPError as exc:
                            raise RuntimeError(
                                f"连接 MiniMax 视频服务失败（{root_url}）：{exc}"
                            ) from exc
                        try:
                            create_body = create_resp.json()
                        except ValueError:
                            create_body = create_resp.text

                _check_minimax_base_resp(
                    create_body, http_status=create_resp.status_code, resp=create_resp
                )
                submit_trace_id = _extract_minimax_trace_id(create_body, create_resp)

                if isinstance(create_body, dict):
                    task_sub = create_body.get("task") if isinstance(create_body.get("task"), dict) else {}
                    data_sub = create_body.get("data") if isinstance(create_body.get("data"), dict) else {}
                    raw_task_id = str(
                        create_body.get("task_id")
                        or task_sub.get("task_id")
                        or task_sub.get("id")
                        or data_sub.get("task_id")
                        or ""
                    ).strip()
                if not raw_task_id:
                    err_no_tid = RuntimeError(f"MiniMax {wire_model} 提交成功但未返回 task_id")
                    raise _attach_minimax_err_meta(err_no_tid, request_id=submit_trace_id)

                vendor_task_id = f"{'v2' if is_v2 else 'v1'}:{raw_task_id}"
                with contextlib.suppress(Exception):
                    await notify_current_audit_vendor_ids(
                        vendor_task_id=vendor_task_id,
                        vendor_request_id=submit_trace_id,
                    )
                if on_task_created is not None:
                    try:
                        await on_task_created(vendor_task_id)
                    except Exception as cb_exc:
                        logger.warning(
                            "on_task_created callback failed for MiniMax video task %s: %s",
                            vendor_task_id,
                            cb_exc,
                        )

            poll_url = (
                f"{root_url}/v2/query/video_generation/{quote(raw_task_id, safe='')}"
                if is_v2
                else f"{root_url}/v1/query/video_generation?task_id={quote(raw_task_id, safe='')}"
            )
            poll_headers = {
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            }

            deadline = time.monotonic() + timeout_seconds
            attempt = 0
            running_attempts = 0
            consecutive_poll_errors = 0
            last_trace_id: str | None = submit_trace_id

            while time.monotonic() < deadline:
                attempt += 1
                await _raise_if_cancelled(cancel_check)
                if not (attempt == 1 and clean_resume):
                    await _sleep_with_cancel(poll_interval_seconds, cancel_check)

                poll_resp: httpx.Response | None = None
                poll_body: Any = None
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
                            _attach_minimax_err_meta(
                                poll_exc,
                                task_id=vendor_task_id,
                                request_id=last_trace_id,
                            )
                            raise
                        backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                        await _sleep_with_cancel(backoff, cancel_check)
                        continue

                    try:
                        poll_body = poll_resp.json()
                    except ValueError:
                        poll_body = poll_resp.text

                    cand_trace = _extract_minimax_trace_id(poll_body, poll_resp)
                    if cand_trace:
                        last_trace_id = cand_trace

                    br = (
                        poll_body.get("base_resp")
                        if isinstance(poll_body, dict) and isinstance(poll_body.get("base_resp"), dict)
                        else {}
                    )
                    br_sc = br.get("status_code")
                    if poll_resp.status_code in _TRANSIENT_POLL_HTTP_STATUSES or br_sc in (
                        1000,
                        1001,
                        1002,
                        1024,
                    ):
                        consecutive_poll_errors += 1
                        if (
                            consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS
                            or time.monotonic() >= deadline
                        ):
                            _check_minimax_base_resp(
                                poll_body, http_status=poll_resp.status_code, resp=poll_resp
                            )
                        backoff = min(16.0, 2.0 * (1.6 ** (consecutive_poll_errors - 1)))
                        await _sleep_with_cancel(backoff, cancel_check)
                        continue

                    consecutive_poll_errors = 0
                    break
                assert poll_resp is not None

                try:
                    _check_minimax_base_resp(
                        poll_body, http_status=poll_resp.status_code, resp=poll_resp
                    )
                except Exception as check_exc:
                    _attach_minimax_err_meta(
                        check_exc,
                        task_id=vendor_task_id,
                        request_id=last_trace_id,
                    )
                    raise

                task_obj = (
                    poll_body.get("task")
                    if isinstance(poll_body, dict) and isinstance(poll_body.get("task"), dict)
                    else (poll_body if isinstance(poll_body, dict) else {})
                )
                status_str = coerce_enum_str(
                    task_obj.get("status")
                    or (poll_body.get("status") if isinstance(poll_body, dict) else "")
                )
                st_low = status_str.lower()

                if st_low in ("succeeded", "success", "completed"):
                    content_obj = (
                        task_obj.get("content")
                        if isinstance(task_obj.get("content"), dict)
                        else {}
                    )
                    video_url = str(
                        content_obj.get("url")
                        or content_obj.get("video_url")
                        or task_obj.get("video_url")
                        or task_obj.get("download_url")
                        or (poll_body.get("download_url") if isinstance(poll_body, dict) else "")
                        or (poll_body.get("video_url") if isinstance(poll_body, dict) else "")
                        or ""
                    ).strip()
                    if not video_url:
                        file_id = str(
                            task_obj.get("file_id")
                            or (poll_body.get("file_id") if isinstance(poll_body, dict) else "")
                            or ""
                        ).strip()
                        if not file_id:
                            err_no_url = RuntimeError(
                                f"MiniMax {wire_model} 视频任务 {vendor_task_id} 已成功但未返回视频 URL 或 file_id"
                            )
                            raise _attach_minimax_err_meta(
                                err_no_url,
                                task_id=vendor_task_id,
                                request_id=last_trace_id,
                            )
                        video_url, file_trace = await self._retrieve_file_download_url(
                            client,
                            root_url=root_url,
                            api_key=api_key,
                            file_id=file_id,
                            vendor_task_id=vendor_task_id,
                        )
                        if file_trace:
                            last_trace_id = file_trace

                    await _safe_progress(on_progress, 90, "海螺视频生成完成，正在转存至对象存储...")

                    rep_dur_raw = (
                        task_obj.get("duration")
                        or content_obj.get("duration")
                        or eff_duration
                    )
                    try:
                        rep_dur = float(rep_dur_raw)
                    except (TypeError, ValueError):
                        rep_dur = float(eff_duration)

                    if served_model is None:
                        polled_model_raw = str(
                            task_obj.get("model")
                            or (poll_body.get("model") if isinstance(poll_body, dict) else "")
                            or ""
                        ).strip()
                        if polled_model_raw:
                            polled_wire_model = normalize_minimax_video_model_id(polled_model_raw)
                            if polled_wire_model != requested_wire_model:
                                served_model = polled_wire_model
                                if fallback_from is None:
                                    fallback_from = requested_wire_model

                    usage_meta: dict[str, Any] = {
                        "video_duration": rep_dur,
                        "duration": rep_dur,
                        "resolution": eff_res,
                    }
                    meta_out: dict[str, Any] = {
                        "vendor_task_id": vendor_task_id,
                        "task_id": raw_task_id,
                        "request_id": last_trace_id,
                        "protocol": "v2" if is_v2 else "v1",
                        "duration": rep_dur,
                        "duration_seconds": rep_dur,
                        "resolution": eff_res,
                        "usage": usage_meta,
                    }
                    if served_model:
                        meta_out["served_model"] = served_model
                        usage_meta["served_model"] = served_model
                    if fallback_from:
                        meta_out["fallback_from"] = fallback_from
                        usage_meta["fallback_from"] = fallback_from

                    return MediaGenerationResult(
                        provider=self.provider_name,
                        model_id=request.model_id,
                        media_url=video_url,
                        mime_type="video/mp4",
                        vendor_task_id=vendor_task_id,
                        vendor_request_id=last_trace_id,
                        metadata=meta_out,
                    )

                if st_low in ("failed", "fail", "cancelled", "canceled", "expired"):
                    err_obj = task_obj.get("error")
                    if isinstance(err_obj, dict):
                        err_msg = str(
                            err_obj.get("message") or err_obj.get("code") or status_str
                        ).strip()
                    else:
                        err_msg = str(
                            err_obj
                            or task_obj.get("error_message")
                            or (
                                (poll_body.get("base_resp") or {}).get("status_msg")
                                if isinstance(poll_body, dict)
                                and isinstance(poll_body.get("base_resp"), dict)
                                else ""
                            )
                            or status_str
                        ).strip()
                    err_term = RuntimeError(
                        f"MiniMax {wire_model} 视频任务 {vendor_task_id} 失败：{err_msg}"
                    )
                    err_term._vendor_task_terminal = True  # type: ignore[attr-defined]
                    raise _attach_minimax_err_meta(
                        err_term,
                        task_id=vendor_task_id,
                        request_id=last_trace_id,
                    )

                if on_progress:
                    if st_low in ("queued", "queueing", "preparing", "pending", "submitted", ""):
                        est = min(25, 10 + attempt * 2)
                        await _safe_progress(
                            on_progress, est, f"海螺排队中 ({status_str or 'Queueing'})..."
                        )
                    else:
                        running_attempts += 1
                        est = min(85, 25 + running_attempts * 3)
                        await _safe_progress(on_progress, est, "海螺视频渲染中...")

            timeout_err = VendorPollingTimeoutError(
                f"MiniMax {wire_model} 视频任务 {vendor_task_id} 超时（>{int(timeout_seconds)}s）",
                vendor_task_id=vendor_task_id,
                elapsed_seconds=timeout_seconds,
            )
            raise _attach_minimax_err_meta(
                timeout_err,
                task_id=vendor_task_id,
                request_id=last_trace_id,
            )
