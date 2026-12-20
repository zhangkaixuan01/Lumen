"""Alibaba Cloud Bailian (DashScope / Model Studio) Omni Multimodal LLM provider (`qwen3.8-omni-flash`).

Uses Bailian's OpenAI-compatible endpoint (`{base_url}/compatible-mode/v1`) and aggregates
streaming `chat.completions.create(..., stream=True, stream_options={"include_usage": True}, modalities=["text"])`
chunks internally so both streaming-only and standard Bailian deployments work uniformly.
"""

from __future__ import annotations

import contextlib
import inspect
from typing import Any
from urllib.parse import urlparse

import httpx
from httpx import AsyncClient as _RealHttpxAsyncClient
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider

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
from app.providers.base import LLMProvider, TextGenerationRequest, TextGenerationResult
from app.providers.dashscope.video import (
    _bare_dashscope_model,
    resolve_dashscope_flexible_base_url,
    translate_dashscope_error,
)

QWEN_3_8_OMNI_FLASH_MODEL_ID = "qwen3.8-omni-flash"


def _infer_dashscope_audio_format(url_or_data_uri: str) -> str:
    """Infer DashScope audio format from a data URI MIME header or URL extension."""
    clean = (url_or_data_uri or "").strip()
    if clean.startswith("data:"):
        mime = clean[5:128].split(";", 1)[0].split(",", 1)[0].strip().lower()
        if "mp3" in mime or "mpeg" in mime:
            return "mp3"
        if "wav" in mime:
            return "wav"
        if "opus" in mime:
            return "opus"
        if "ogg" in mime:
            return "ogg"
        if "flac" in mime:
            return "flac"
        if "m4a" in mime or "mp4" in mime:
            return "m4a"
        if "aac" in mime:
            return "aac"
        if "amr" in mime:
            return "amr"
        if "webm" in mime:
            return "webm"
        return "wav"
    path_low = (urlparse(clean).path or clean).lower()
    for ext, fmt in (
        (".mp3", "mp3"),
        (".mpeg", "mp3"),
        (".wav", "wav"),
        (".ogg", "ogg"),
        (".opus", "opus"),
        (".flac", "flac"),
        (".m4a", "m4a"),
        (".mp4", "m4a"),
        (".aac", "aac"),
        (".amr", "amr"),
        (".webm", "webm"),
    ):
        if path_low.endswith(ext):
            return fmt
    return "wav"


def _extract_usage_dict(usage_obj: Any) -> dict[str, Any]:
    if usage_obj is None:
        return {}
    if hasattr(usage_obj, "model_dump"):
        return usage_obj.model_dump()
    if isinstance(usage_obj, dict):
        return dict(usage_obj)
    out: dict[str, Any] = {}
    for k in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "prompt_tokens_details",
        "completion_tokens_details",
    ):
        v = getattr(usage_obj, k, None)
        if v is not None:
            out[k] = v.model_dump() if hasattr(v, "model_dump") else v
    return out


class DashScopeLLMProvider(LLMProvider):
    """Alibaba Cloud Bailian OpenAI-compatible LLM & Omni VLM provider (`qwen3.8-omni-flash`)."""

    provider_name = "dashscope"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._openai: AsyncOpenAI | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._cached_client_key: tuple[int | None, str, str] | None = None

    def _resolve_compatible_base_url(self) -> str:
        root_url = resolve_dashscope_flexible_base_url(self.settings.dashscope_base_url)
        return f"{root_url.rstrip('/')}/compatible-mode/v1"

    def _get_openai(self) -> AsyncOpenAI:
        api_key = (self.settings.dashscope_api_key or "").strip() or "UNSET_DASHSCOPE_API_KEY"
        compat_base = self._resolve_compatible_base_url()
        cache_key = (_current_loop_id(), api_key, compat_base)
        if self._openai is None or self._cached_client_key != cache_key:
            old_openai, old_http = self._openai, self._http_client
            old_loop_id = (
                self._cached_client_key[0] if self._cached_client_key is not None else None
            )
            self._http_client = _RealHttpxAsyncClient(
                timeout=httpx.Timeout(connect=20.0, read=180.0, write=60.0, pool=20.0),
                trust_env=False,
                follow_redirects=False,
            )
            self._openai = AsyncOpenAI(
                api_key=api_key,
                base_url=compat_base,
                timeout=self._http_client.timeout,
                http_client=self._http_client,
            )
            self._cached_client_key = cache_key
            retire_replaced_client(old_openai, old_http, owner_loop_id=old_loop_id)
        return self._openai

    async def aclose(self) -> None:
        openai_cli = self._openai
        http_cli = self._http_client
        self._openai = None
        self._http_client = None
        self._cached_client_key = None
        await _close_client_safely(openai_cli, http_cli)

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        bare_model = _bare_dashscope_model(model_id) or QWEN_3_8_OMNI_FLASH_MODEL_ID
        provider = OpenAIProvider(openai_client=self._get_openai())
        profile = OpenAIModelProfile(
            supports_thinking=True,
            supports_image_input=True,
            supports_video_input=False,
            supports_audio_file_input=True,
            openai_chat_audio_input_encoding="uri",
            openai_supports_strict_tool_definition=False,
            openai_chat_supports_max_completion_tokens=False,
            openai_chat_supports_allowed_tools=False,
            openai_chat_thinking_field="reasoning_content",
            openai_chat_send_back_thinking_parts="field",
        )
        return OpenAIChatModel(model_name=bare_model, provider=provider, profile=profile)

    def build_messages(self, req: TextGenerationRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if req.system_prompt:
            messages.append({"role": "system", "content": req.system_prompt})

        content: list[dict[str, Any]] = []
        for img_url in req.image_urls:
            if img_url:
                content.append({"type": "image_url", "image_url": {"url": img_url}})
        for vid_url in req.video_urls:
            if vid_url:
                content.append({"type": "video_url", "video_url": {"url": vid_url}})
        for aud_url in req.audio_urls:
            if aud_url:
                fmt = _infer_dashscope_audio_format(aud_url)
                content.append(
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": aud_url,
                            "format": fmt,
                        },
                    }
                )
        content.append({"type": "text", "text": req.prompt})
        messages.append({"role": "user", "content": content})
        return messages

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        api_key = (self.settings.dashscope_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中配置你的百炼 API Key"
            )

        bare_model = _bare_dashscope_model(req.model_id) or QWEN_3_8_OMNI_FLASH_MODEL_ID
        messages = self.build_messages(req)
        params = dict(req.params or {})

        create_kwargs: dict[str, Any] = {
            "model": bare_model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "modalities": ["text"],
        }

        max_tok = params.get("max_tokens")
        if max_tok is None:
            max_tok = params.get("max_output_tokens")
        if max_tok is not None and not isinstance(max_tok, bool):
            create_kwargs["max_tokens"] = int(max_tok)

        for allowed_k in ("temperature", "top_p", "seed", "stop", "response_format"):
            if allowed_k in params and params[allowed_k] is not None:
                create_kwargs[allowed_k] = params[allowed_k]

        extra_body: dict[str, Any] = {}
        if isinstance(params.get("extra_body"), dict):
            extra_body.update(params["extra_body"])
        if req.thinking_enabled is True:
            extra_body["enable_thinking"] = True
        elif req.thinking_enabled is False:
            extra_body["enable_thinking"] = False
        if extra_body:
            create_kwargs["extra_body"] = extra_body

        root_url = resolve_dashscope_flexible_base_url(self.settings.dashscope_base_url)
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        final_usage: dict[str, Any] = {}
        vendor_request_id: str | None = None

        try:
            stream_resp = await self._get_openai().chat.completions.create(**create_kwargs)
            try:
                async for chunk in stream_resp:
                    cid = chunk.get("id") if isinstance(chunk, dict) else getattr(chunk, "id", None)
                    if isinstance(cid, str) and cid.strip():
                        vendor_request_id = cid.strip()

                    choices = (
                        chunk.get("choices")
                        if isinstance(chunk, dict)
                        else getattr(chunk, "choices", None)
                    ) or []
                    for choice in choices:
                        delta = (
                            choice.get("delta")
                            if isinstance(choice, dict)
                            else getattr(choice, "delta", None)
                        )
                        if delta is None:
                            continue
                        d_content = (
                            delta.get("content")
                            if isinstance(delta, dict)
                            else getattr(delta, "content", None)
                        )
                        if isinstance(d_content, str) and d_content:
                            text_parts.append(d_content)
                        elif isinstance(d_content, list):
                            for part in d_content:
                                if isinstance(part, dict) and isinstance(part.get("text"), str):
                                    text_parts.append(part["text"])

                        d_reasoning = (
                            delta.get("reasoning_content")
                            if isinstance(delta, dict)
                            else getattr(delta, "reasoning_content", None)
                        )
                        if isinstance(d_reasoning, str) and d_reasoning:
                            reasoning_parts.append(d_reasoning)

                    c_usage = (
                        chunk.get("usage")
                        if isinstance(chunk, dict)
                        else getattr(chunk, "usage", None)
                    )
                    if c_usage is not None:
                        parsed_u = _extract_usage_dict(c_usage)
                        if parsed_u:
                            final_usage = parsed_u
            finally:
                close_fn = getattr(stream_resp, "close", None) or getattr(stream_resp, "aclose", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_res = close_fn()
                        if inspect.isawaitable(close_res):
                            await close_res
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            err_body = getattr(exc, "body", None) or str(exc)
            if status_code is not None or "dashscope" in str(exc).lower() or "maas.aliyuncs.com" in str(exc).lower():
                friendly = translate_dashscope_error(
                    status_code,
                    err_body,
                    model_id=bare_model,
                    base_url=root_url,
                )
                if vendor_request_id:
                    with contextlib.suppress(Exception):
                        friendly.vendor_request_id = vendor_request_id  # type: ignore[attr-defined]
                raise friendly from exc
            raise

        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            text="".join(text_parts),
            reasoning="".join(reasoning_parts) or None,
            usage=final_usage,
            vendor_request_id=vendor_request_id,
        )
