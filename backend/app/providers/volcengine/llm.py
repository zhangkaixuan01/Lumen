"""Volcengine Ark LLM & Multimodal Understanding provider (Text / Image / Video / Audio).

Uses official `arkruntime.AsyncArk` (`responses.create` + `files.create`) for direct multimodal
understanding, and `OpenAIChatModel` over Ark's OpenAI-compatible v3 endpoint for PydanticAI agents.
"""

from __future__ import annotations

import contextlib
import inspect
from pathlib import Path
from typing import Any

from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider

from app.core.config import Settings
from app.providers.base import (
    LLMProvider,
    TextGenerationRequest,
    TextGenerationResult,
    coerce_enum_str,
)
from app.providers.volcengine.client import (
    build_volcengine_ark_client,
    build_volcengine_http_client,
    build_volcengine_openai_client,
    translate_volcengine_error,
)


def _normalize_usage_dict(usage_obj: Any) -> dict[str, Any]:
    """Normalize Ark Responses / Chat usage payloads while preserving `audio_tokens` & token details."""
    if usage_obj is None:
        return {}
    if hasattr(usage_obj, "model_dump"):
        usage: dict[str, Any] = usage_obj.model_dump()
    elif isinstance(usage_obj, dict):
        usage = dict(usage_obj)
    else:
        usage = {}
        for fld in (
            "input_tokens",
            "output_tokens",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "audio_tokens",
            "input_tokens_details",
            "output_tokens_details",
            "prompt_tokens_details",
            "completion_tokens_details",
            "tool_usage",
            "tool_usage_details",
        ):
            val = getattr(usage_obj, fld, None)
            if val is not None:
                usage[fld] = val.model_dump() if hasattr(val, "model_dump") else val

    for details_key in ("input_tokens_details", "prompt_tokens_details"):
        raw_det = usage.get(details_key)
        if raw_det is not None and not isinstance(raw_det, dict):
            if hasattr(raw_det, "model_dump"):
                usage[details_key] = raw_det.model_dump()
            else:
                det_dict: dict[str, Any] = {}
                for sub_k in ("cached_tokens", "audio_tokens", "audio_cached_tokens"):
                    sub_v = getattr(raw_det, sub_k, None)
                    if sub_v is not None:
                        det_dict[sub_k] = sub_v
                if det_dict:
                    usage[details_key] = det_dict

    in_det = usage.get("input_tokens_details")
    pr_det = usage.get("prompt_tokens_details")
    if isinstance(in_det, dict) and not isinstance(pr_det, dict):
        usage["prompt_tokens_details"] = dict(in_det)
        pr_det = usage["prompt_tokens_details"]
    elif isinstance(pr_det, dict) and not isinstance(in_det, dict):
        usage["input_tokens_details"] = dict(pr_det)
        in_det = usage["input_tokens_details"]

    for det in (in_det, pr_det):
        if isinstance(det, dict) and det.get("audio_tokens") is not None and "audio_tokens" not in usage:
            usage["audio_tokens"] = det["audio_tokens"]
            break
    return usage


_ARK_REASONING_EFFORT_MAP: dict[str, str] = {
    "none": "none",
    "disabled": "none",
    "off": "none",
    "minimal": "minimal",
    "low": "low",
    "fast": "low",
    "medium": "medium",
    "high": "high",
    "expert": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
}


def _resolve_ark_reasoning_effort(model_id: str, raw_effort: Any) -> str | None:
    if raw_effort is None or isinstance(raw_effort, bool):
        return None
    clean = str(raw_effort).strip().lower()
    if not clean or clean == "auto":
        return None
    mapped = _ARK_REASONING_EFFORT_MAP.get(clean)
    if mapped is None:
        return None
    low_model = (model_id or "").strip().lower()
    is_evolving_or_ep = "seed-evolving" in low_model or low_model.startswith("ep-")
    if mapped in ("max", "xhigh") and not is_evolving_or_ep:
        return "high"
    return mapped


def _extract_vendor_request_id(obj: Any) -> str | None:
    if obj is None:
        return None
    if isinstance(obj, dict):
        raw = obj.get("id") or obj.get("request_id") or obj.get("response_id")
    else:
        raw = (
            getattr(obj, "id", None)
            or getattr(obj, "request_id", None)
            or getattr(obj, "_request_id", None)
            or getattr(obj, "response_id", None)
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
        h = headers.get("x-request-id") or headers.get("X-Request-Id")
        if isinstance(h, str) and h.strip():
            return h.strip()
    return None


def _attach_stream_err_meta(
    exc: Exception,
    *,
    request_id: str | None = None,
    code: Any = None,
) -> Exception:
    if request_id:
        try:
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


def _extract_response_output(response: Any) -> tuple[list[str], list[str], dict[str, Any]]:
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    outputs = (
        response.get("output")
        if isinstance(response, dict)
        else getattr(response, "output", None)
    ) or []
    for output_item in outputs:
        item_type = (
            output_item.get("type")
            if isinstance(output_item, dict)
            else getattr(output_item, "type", None)
        )
        if item_type == "reasoning":
            summaries = (
                output_item.get("summary")
                if isinstance(output_item, dict)
                else getattr(output_item, "summary", None)
            ) or []
            for summary in summaries:
                s_type = (
                    summary.get("type")
                    if isinstance(summary, dict)
                    else getattr(summary, "type", None)
                )
                if s_type == "summary_text":
                    s_txt = (
                        summary.get("text", "")
                        if isinstance(summary, dict)
                        else getattr(summary, "text", "")
                    )
                    if s_txt:
                        reasoning_parts.append(str(s_txt))
        elif item_type == "message":
            contents = (
                output_item.get("content")
                if isinstance(output_item, dict)
                else getattr(output_item, "content", None)
            ) or []
            for content_part in contents:
                c_type = (
                    content_part.get("type")
                    if isinstance(content_part, dict)
                    else getattr(content_part, "type", None)
                )
                if c_type == "output_text":
                    c_txt = (
                        content_part.get("text", "")
                        if isinstance(content_part, dict)
                        else getattr(content_part, "text", "")
                    )
                    if c_txt:
                        text_parts.append(str(c_txt))

    usage_obj = (
        response.get("usage")
        if isinstance(response, dict)
        else getattr(response, "usage", None)
    )
    usage = _normalize_usage_dict(usage_obj)
    return text_parts, reasoning_parts, usage


class VolcengineLLMProvider(LLMProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ark: Any = None
        self._ark_http_client: Any = None
        self._openai: Any = None
        self._openai_http_client: Any = None

    def _get_ark(self) -> Any:
        if self._ark is None:
            self._ark_http_client = build_volcengine_http_client()
            self._ark = build_volcengine_ark_client(
                self.settings, http_client=self._ark_http_client
            )
        return self._ark

    def _get_openai(self) -> Any:
        if self._openai is None:
            self._openai_http_client = build_volcengine_http_client()
            self._openai = build_volcengine_openai_client(
                self.settings, http_client=self._openai_http_client
            )
        return self._openai

    async def aclose(self) -> None:
        ark = self._ark
        ark_http = self._ark_http_client
        openai_cli = self._openai
        openai_http = self._openai_http_client
        self._ark = None
        self._ark_http_client = None
        self._openai = None
        self._openai_http_client = None
        for cli in (ark, ark_http, openai_cli, openai_http):
            if cli is None:
                continue
            for mname in ("aclose", "close"):
                fn = getattr(cli, mname, None)
                if callable(fn):
                    with contextlib.suppress(Exception):
                        res = fn()
                        if inspect.isawaitable(res):
                            await res
                    break

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        bare_model = model_id.split(":", 1)[1].strip() if ":" in model_id else model_id.strip()
        provider = OpenAIProvider(openai_client=self._get_openai())
        profile = OpenAIModelProfile(
            supports_thinking=True,
            supports_image_input=True,
            supports_video_input=False,
            supports_audio_file_input=True,
            openai_supports_strict_tool_definition=False,
            openai_chat_supports_max_completion_tokens=False,
            openai_chat_supports_allowed_tools=False,
            openai_chat_thinking_field="reasoning_content",
            openai_chat_send_back_thinking_parts="field",
            openai_chat_supports_max_reasoning_effort=True,
            openai_supports_reasoning_effort_none=True,
            openai_supports_minimal_reasoning_effort=True,
        )
        return OpenAIChatModel(model_name=bare_model, provider=provider, profile=profile)

    async def upload_media_file(
        self,
        file_path: Path,
        *,
        video_model_id: str | None = None,
        video_fps: float = 0.5,
    ) -> str:
        """Upload large video (up to 512MB/2GB TOS) or audio (up to 512MB) via Ark Files API."""
        kwargs: dict[str, Any] = {"file": file_path, "purpose": "user_data"}
        if video_model_id:
            kwargs["preprocess_configs"] = {
                "video": {"model": video_model_id, "fps": video_fps}
            }
        try:
            ark = self._get_ark()
            uploaded = await ark.files.create(**kwargs)
            processed = await ark.files.wait_for_processing(uploaded.id)
        except Exception as exc:
            friendly = translate_volcengine_error(exc, model_id=video_model_id or "")
            if friendly is not None:
                raise friendly from exc
            raise

        if processed is not None:
            proc_status = (
                processed.get("status")
                if isinstance(processed, dict)
                else getattr(processed, "status", None)
            )
            if proc_status is not None:
                status_str = coerce_enum_str(proc_status)
                status_low = status_str.lower()
                if status_low != "active":
                    err_detail = (
                        processed.get("status_details") or processed.get("error")
                        if isinstance(processed, dict)
                        else (
                            getattr(processed, "status_details", None)
                            or getattr(processed, "error", None)
                        )
                    )
                    detail_suffix = f"：{err_detail}" if err_detail else ""
                    raise RuntimeError(
                        f"火山方舟文件预处理未就绪（status={status_str}）{detail_suffix}"
                    )
        return str(uploaded.id)

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        """Execute Text / Image / Video / Audio understanding via official Ark Responses API."""
        if not self.settings.volcengine_ark_api_key:
            raise RuntimeError("VOLCENGINE_ARK_API_KEY is not configured.")

        input_items: list[dict[str, Any]] = []
        if req.system_prompt:
            input_items.append({"role": "system", "content": req.system_prompt})

        user_content: list[dict[str, Any]] = []

        # 1. Image understanding inputs (supports optional `detail` and `image_pixel_limit`)
        for image_url in req.image_urls:
            img_item: dict[str, Any] = {"type": "input_image", "image_url": image_url}
            if req.image_detail:
                img_item["detail"] = req.image_detail
            if req.image_pixel_limit:
                img_item["image_pixel_limit"] = req.image_pixel_limit
            user_content.append(img_item)

        # 2. Video understanding inputs (URL or data URI; optional fps)
        for video_url in req.video_urls:
            item: dict[str, Any] = {"type": "input_video", "video_url": video_url}
            if req.video_fps is not None:
                item["fps"] = req.video_fps
            user_content.append(item)

        # 3. Audio understanding inputs (URL or data URI)
        for audio_url in req.audio_urls:
            user_content.append({"type": "input_audio", "audio_url": audio_url})

        # 4. Pre-uploaded Ark Files API IDs ({"type": "input_video"|"input_audio", "file_id": "..."})
        for fitem in req.file_ids:
            user_content.append(fitem)

        user_content.append({"type": "input_text", "text": req.prompt})
        input_items.append({"role": "user", "content": user_content})

        wire_model_id = (
            req.model_id.split(":", 1)[1].strip() if ":" in req.model_id else req.model_id.strip()
        )
        extra_params = {k: v for k, v in req.params.items() if k != "max_tokens"}
        if (
            "max_tokens" in req.params
            and "max_output_tokens" not in extra_params
            and req.params["max_tokens"] is not None
        ):
            extra_params["max_output_tokens"] = req.params["max_tokens"]

        raw_effort = extra_params.pop("reasoning_effort", None)
        if raw_effort is None:
            raw_effort = extra_params.pop("thinking_effort", None)
        if raw_effort is None:
            raw_effort = getattr(req, "reasoning_effort", None) or getattr(
                req, "thinking_effort", None
            )
        resolved_effort = _resolve_ark_reasoning_effort(wire_model_id, raw_effort)

        use_stream = bool(extra_params.pop("stream", False))

        is_multimodal = bool(
            req.image_urls or req.video_urls or req.audio_urls or req.file_ids
        )
        if is_multimodal:
            for unsupported_key in ("frequency_penalty", "presence_penalty", "n"):
                extra_params.pop(unsupported_key, None)

        kwargs: dict[str, Any] = {
            "model": wire_model_id,
            "input": input_items,
            **extra_params,
        }
        if req.thinking_enabled is False or resolved_effort == "none":
            kwargs["thinking"] = {"type": "disabled"}
        else:
            if req.thinking_enabled is True:
                kwargs["thinking"] = {"type": "enabled"}
            if resolved_effort is not None:
                kwargs.setdefault("thinking", {"type": "enabled"})
                kwargs.setdefault("reasoning", {"effort": resolved_effort})

        if use_stream:
            already_translated = False
            stream_request_id: str | None = None
            try:
                stream_resp = await self._get_ark().responses.create(**kwargs, stream=True)
                if hasattr(stream_resp, "__aiter__"):
                    text_deltas: list[str] = []
                    text_done_parts: list[str] = []
                    reasoning_deltas: list[str] = []
                    reasoning_done_parts: list[str] = []
                    final_response: Any = None
                    incomplete_response: Any = None
                    stream_usage: dict[str, Any] = {}
                    stream_request_id = _extract_vendor_request_id(stream_resp)

                    try:
                        async for event in stream_resp:
                            ev_resp_obj = (
                                event.get("response")
                                if isinstance(event, dict)
                                else getattr(event, "response", None)
                            )
                            if ev_resp_obj is not None:
                                cand_rid = _extract_vendor_request_id(ev_resp_obj)
                                if cand_rid:
                                    stream_request_id = cand_rid
                            elif stream_request_id is None:
                                raw_ev_rid = (
                                    event.get("response_id")
                                    if isinstance(event, dict)
                                    else getattr(event, "response_id", None)
                                )
                                if (
                                    isinstance(raw_ev_rid, (str, int))
                                    and not isinstance(raw_ev_rid, bool)
                                    and str(raw_ev_rid).strip()
                                ):
                                    stream_request_id = str(raw_ev_rid).strip()
                            ev_type = (
                                event.get("type")
                                if isinstance(event, dict)
                                else getattr(event, "type", None)
                            )
                            if ev_type == "response.output_text.delta":
                                delta = (
                                    event.get("delta")
                                    if isinstance(event, dict)
                                    else getattr(event, "delta", None)
                                )
                                if isinstance(delta, str) and delta:
                                    text_deltas.append(delta)
                            elif ev_type == "response.output_text.done":
                                txt = (
                                    event.get("text")
                                    if isinstance(event, dict)
                                    else getattr(event, "text", None)
                                )
                                if isinstance(txt, str) and txt:
                                    text_done_parts.append(txt)
                            elif ev_type in (
                                "response.reasoning_summary_text.delta",
                                "response.reasoning_raw_text.delta",
                                "response.reasoning_text.delta",
                                "response.reasoning.delta",
                            ):
                                r_delta = (
                                    event.get("delta")
                                    if isinstance(event, dict)
                                    else getattr(event, "delta", None)
                                )
                                if isinstance(r_delta, str) and r_delta:
                                    reasoning_deltas.append(r_delta)
                            elif ev_type in (
                                "response.reasoning_summary_text.done",
                                "response.reasoning_raw_text.done",
                                "response.reasoning_text.done",
                            ):
                                r_txt = (
                                    event.get("text")
                                    if isinstance(event, dict)
                                    else getattr(event, "text", None)
                                )
                                if isinstance(r_txt, str) and r_txt:
                                    reasoning_done_parts.append(r_txt)
                            elif ev_type == "error":
                                err_obj = (
                                    event.get("error")
                                    if isinstance(event, dict)
                                    else getattr(event, "error", None)
                                )
                                if err_obj is not None:
                                    err_code = (
                                        err_obj.get("code")
                                        if isinstance(err_obj, dict)
                                        else getattr(err_obj, "code", None)
                                    )
                                    err_msg = (
                                        err_obj.get("message")
                                        if isinstance(err_obj, dict)
                                        else getattr(err_obj, "message", None)
                                    )
                                else:
                                    err_code = (
                                        event.get("code")
                                        if isinstance(event, dict)
                                        else getattr(event, "code", None)
                                    )
                                    err_msg = (
                                        event.get("message")
                                        if isinstance(event, dict)
                                        else getattr(event, "message", None)
                                    )
                                raw_err = (
                                    f"{err_code or ''}: {err_msg or ''}".strip(": ") or str(event)
                                )
                                err_rid = stream_request_id or _extract_vendor_request_id(event)
                                friendly = translate_volcengine_error(raw_err, model_id=req.model_id)
                                if friendly is not None:
                                    already_translated = True
                                    raise _attach_stream_err_meta(
                                        friendly, request_id=err_rid, code=err_code
                                    )
                                raise _attach_stream_err_meta(
                                    RuntimeError(f"Volcengine Ark stream error: {raw_err}"),
                                    request_id=err_rid,
                                    code=err_code,
                                )
                            elif ev_type == "response.failed":
                                failed_resp = (
                                    event.get("response")
                                    if isinstance(event, dict)
                                    else getattr(event, "response", None)
                                )
                                resp_err = (
                                    (
                                        failed_resp.get("error")
                                        if isinstance(failed_resp, dict)
                                        else getattr(failed_resp, "error", None)
                                    )
                                    if failed_resp is not None
                                    else None
                                )
                                if resp_err is not None:
                                    err_code = (
                                        resp_err.get("code")
                                        if isinstance(resp_err, dict)
                                        else getattr(resp_err, "code", None)
                                    )
                                    err_msg = (
                                        resp_err.get("message")
                                        if isinstance(resp_err, dict)
                                        else getattr(resp_err, "message", None)
                                    )
                                else:
                                    err_code = (
                                        event.get("code")
                                        if isinstance(event, dict)
                                        else getattr(event, "code", None)
                                    )
                                    err_msg = (
                                        event.get("message")
                                        if isinstance(event, dict)
                                        else getattr(event, "message", None)
                                    )
                                raw_err = (
                                    f"{err_code or ''}: {err_msg or ''}".strip(": ")
                                    or str(resp_err or failed_resp or event)
                                )
                                err_rid = (
                                    _extract_vendor_request_id(failed_resp)
                                    or stream_request_id
                                    or _extract_vendor_request_id(event)
                                )
                                friendly = translate_volcengine_error(raw_err, model_id=req.model_id)
                                if friendly is not None:
                                    already_translated = True
                                    raise _attach_stream_err_meta(
                                        friendly, request_id=err_rid, code=err_code
                                    )
                                raise _attach_stream_err_meta(
                                    RuntimeError(f"Volcengine Ark response failed: {raw_err}"),
                                    request_id=err_rid,
                                    code=err_code,
                                )
                            elif ev_type == "response.incomplete":
                                incomplete_response = (
                                    event.get("response")
                                    if isinstance(event, dict)
                                    else getattr(event, "response", None)
                                )
                                final_response = incomplete_response
                            elif ev_type in ("response.completed", "response.done"):
                                final_response = (
                                    event.get("response")
                                    if isinstance(event, dict)
                                    else getattr(event, "response", None)
                                )
                            else:
                                # Only fall back to appending `.delta` on untyped custom mock chunks;
                                # never leak typed non-output-text events (transcription, function args, etc.).
                                if ev_type is None:
                                    delta = (
                                        event.get("delta")
                                        if isinstance(event, dict)
                                        else getattr(event, "delta", None)
                                    )
                                    if isinstance(delta, str) and delta:
                                        text_deltas.append(delta)
                                ev_usage = (
                                    event.get("usage")
                                    if isinstance(event, dict)
                                    else getattr(event, "usage", None)
                                )
                                if ev_usage is not None:
                                    stream_usage = _normalize_usage_dict(ev_usage)
                    finally:
                        close_fn = getattr(stream_resp, "close", None) or getattr(
                            stream_resp, "aclose", None
                        )
                        if callable(close_fn):
                            with contextlib.suppress(Exception):
                                close_res = close_fn()
                                if inspect.isawaitable(close_res):
                                    await close_res

                    final_t_parts, final_r_parts, final_usage = (
                        _extract_response_output(final_response)
                        if final_response is not None
                        else ([], [], {})
                    )
                    if final_usage:
                        stream_usage = final_usage
                    text_out = (
                        "".join(text_deltas)
                        if text_deltas
                        else (
                            "\n".join(text_done_parts)
                            if text_done_parts
                            else "\n".join(final_t_parts)
                        )
                    )
                    if incomplete_response is not None:
                        inc_err = (
                            incomplete_response.get("error")
                            if isinstance(incomplete_response, dict)
                            else getattr(incomplete_response, "error", None)
                        )
                        inc_details = (
                            incomplete_response.get("incomplete_details")
                            if isinstance(incomplete_response, dict)
                            else getattr(incomplete_response, "incomplete_details", None)
                        )
                        inc_reason = (
                            (
                                inc_details.get("reason")
                                if isinstance(inc_details, dict)
                                else getattr(inc_details, "reason", None)
                            )
                            if inc_details is not None
                            else None
                        )
                        inc_reason_str = coerce_enum_str(inc_reason)
                        if (
                            inc_err is not None
                            or not text_out.strip()
                            or inc_reason_str.lower() == "content_filter"
                        ):
                            detail_msg = ""
                            inc_code: Any = None
                            if inc_err is not None:
                                e_code = (
                                    inc_err.get("code")
                                    if isinstance(inc_err, dict)
                                    else getattr(inc_err, "code", None)
                                )
                                e_msg = (
                                    inc_err.get("message")
                                    if isinstance(inc_err, dict)
                                    else getattr(inc_err, "message", None)
                                )
                                inc_code = coerce_enum_str(e_code) or e_code
                                detail_msg = f"{inc_code or ''}: {e_msg or ''}".strip(": ") or str(
                                    inc_err
                                )
                            elif inc_reason_str:
                                inc_code = inc_reason_str
                                detail_msg = inc_reason_str
                            elif inc_details:
                                detail_msg = str(inc_details)
                            if not detail_msg:
                                detail_msg = "incomplete"
                            inc_rid = (
                                _extract_vendor_request_id(incomplete_response)
                                or stream_request_id
                                or _extract_vendor_request_id(stream_resp)
                            )
                            friendly = translate_volcengine_error(
                                detail_msg, model_id=req.model_id
                            )
                            if friendly is not None:
                                already_translated = True
                                raise _attach_stream_err_meta(
                                    friendly, request_id=inc_rid, code=inc_code
                                )
                            raise _attach_stream_err_meta(
                                RuntimeError(
                                    f"Volcengine Ark response incomplete: {detail_msg}"
                                ),
                                request_id=inc_rid,
                                code=inc_code,
                            )
                    reasoning_out = (
                        "".join(reasoning_deltas)
                        if reasoning_deltas
                        else (
                            "\n".join(reasoning_done_parts)
                            if reasoning_done_parts
                            else "\n".join(final_r_parts)
                        )
                    )
                    vendor_request_id = (
                        _extract_vendor_request_id(final_response)
                        or stream_request_id
                        or _extract_vendor_request_id(stream_resp)
                    )
                    return TextGenerationResult(
                        provider=self.provider_name,
                        model_id=req.model_id,
                        text=text_out,
                        reasoning=reasoning_out or None,
                        usage=stream_usage,
                        vendor_request_id=vendor_request_id,
                    )
                response = stream_resp
            except Exception as exc:
                if stream_request_id and not getattr(exc, "vendor_request_id", None):
                    _attach_stream_err_meta(exc, request_id=stream_request_id)
                if not already_translated:
                    friendly = translate_volcengine_error(exc, model_id=req.model_id)
                    if friendly is not None:
                        if stream_request_id and not getattr(friendly, "vendor_request_id", None):
                            _attach_stream_err_meta(friendly, request_id=stream_request_id)
                        raise friendly from exc
                raise
        else:
            try:
                response = await self._get_ark().responses.create(**kwargs)
            except Exception as exc:
                friendly = translate_volcengine_error(exc, model_id=req.model_id)
                if friendly is not None:
                    raise friendly from exc
                raise

        resp_status = (
            response.get("status")
            if isinstance(response, dict)
            else getattr(response, "status", None)
        )
        resp_err = (
            response.get("error")
            if isinstance(response, dict)
            else getattr(response, "error", None)
        )
        status_str = coerce_enum_str(resp_status)
        status_low = status_str.lower()
        if resp_err is not None or status_low == "failed":
            err_code = (
                resp_err.get("code")
                if isinstance(resp_err, dict)
                else getattr(resp_err, "code", None)
            )
            err_msg = (
                resp_err.get("message")
                if isinstance(resp_err, dict)
                else getattr(resp_err, "message", None)
            )
            raw_err = f"{err_code or ''}: {err_msg or ''}".strip(": ") or str(
                resp_err or f"status={status_str}"
            )
            err_rid = _extract_vendor_request_id(response)
            friendly = translate_volcengine_error(raw_err, model_id=req.model_id)
            if friendly is not None:
                raise _attach_stream_err_meta(friendly, request_id=err_rid, code=err_code)
            raise _attach_stream_err_meta(
                RuntimeError(f"Volcengine Ark response failed: {raw_err}"),
                request_id=err_rid,
                code=err_code,
            )
        text_parts, reasoning_parts, usage = _extract_response_output(response)
        out_text = "\n".join(p for p in text_parts if p)
        if status_low == "incomplete":
            inc_details = (
                response.get("incomplete_details")
                if isinstance(response, dict)
                else getattr(response, "incomplete_details", None)
            )
            inc_reason = (
                (
                    inc_details.get("reason")
                    if isinstance(inc_details, dict)
                    else getattr(inc_details, "reason", None)
                )
                if inc_details is not None
                else None
            )
            inc_reason_str = coerce_enum_str(inc_reason)
            if not out_text.strip() or inc_reason_str.lower() == "content_filter":
                detail_msg = (
                    inc_reason_str or (str(inc_details) if inc_details else "") or "incomplete"
                )
                inc_code = inc_reason_str or None
                inc_rid = _extract_vendor_request_id(response)
                friendly = translate_volcengine_error(detail_msg, model_id=req.model_id)
                if friendly is not None:
                    raise _attach_stream_err_meta(friendly, request_id=inc_rid, code=inc_code)
                raise _attach_stream_err_meta(
                    RuntimeError(f"Volcengine Ark response incomplete: {detail_msg}"),
                    request_id=inc_rid,
                    code=inc_code,
                )

        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            text=out_text,
            reasoning="\n".join(p for p in reasoning_parts if p) or None,
            usage=usage,
            vendor_request_id=_extract_vendor_request_id(response),
        )
