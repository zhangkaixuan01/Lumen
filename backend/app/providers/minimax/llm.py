"""MiniMax Open Platform LLMProvider (`MiniMax-M4` 1M context reasoning over `/v1/chat/completions`).

Follows Plan v4 §2.2 & §5 resilience contract:
- First attempts `extra_body={"reasoning_split": True}` (plus optional `reasoning_effort`).
- If MiniMax rejects `reasoning_split` with HTTP 400, automatically retries once without `reasoning_split`.
- Extracts `reasoning_content` / `reasoning_details` AND strips any leading `<think>...</think>` blocks
  from `content` so canvas script/text nodes always receive 100% clean output text.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from httpx import AsyncClient as _RealHttpxAsyncClient
from openai import APIStatusError, AsyncOpenAI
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
from app.providers.minimax.audio import (
    DEFAULT_MINIMAX_BASE_URL,
    _check_minimax_base_resp,
    resolve_minimax_root_url,
)

MINIMAX_M4_MODEL_ID = "MiniMax-M4"
_LEADING_THINK_BLOCK_RE = re.compile(r"^\s*<think>([\s\S]*?)</think>\s*", re.IGNORECASE)


def normalize_minimax_llm_model_id(model_id: str | None) -> str:
    raw = (model_id or "").strip()
    bare = raw.split(":", 1)[1].strip() if ":" in raw else raw
    if not bare or bare.lower() in ("minimax-m4", "m4"):
        return MINIMAX_M4_MODEL_ID
    return bare


def strip_leading_think_blocks(raw_content: str) -> tuple[str, str]:
    """Strip one or more leading `<think>...</think>` blocks, returning `(clean_text, extracted_thought)`."""
    text = raw_content or ""
    thoughts: list[str] = []
    while True:
        m = _LEADING_THINK_BLOCK_RE.match(text)
        if not m:
            break
        inner = m.group(1).strip()
        if inner:
            thoughts.append(inner)
        text = text[m.end() :]
    return text, "\n\n".join(thoughts)


def _extract_reasoning_from_message(msg: Any) -> str:
    if msg is None:
        return ""
    direct = (
        msg.get("reasoning_content")
        if isinstance(msg, dict)
        else getattr(msg, "reasoning_content", None)
    )
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    details = (
        msg.get("reasoning_details")
        if isinstance(msg, dict)
        else getattr(msg, "reasoning_details", None)
    )
    if isinstance(details, list):
        parts: list[str] = []
        for item in details:
            txt = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
            if isinstance(txt, str) and txt.strip():
                parts.append(txt.strip())
        if parts:
            return "\n\n".join(parts)
    return ""


def _is_http_400_param_rejection(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code is None or isinstance(status_code, bool):
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
    if isinstance(status_code, bool):
        status_code = None
    if isinstance(status_code, int) and status_code != 400:
        return False

    body = getattr(exc, "body", None)
    combined_low = f"{exc} {body if body is not None else ''}".lower()
    if re.search(r"\b102[67]\b", combined_low) or any(
        kw in combined_low for kw in ("content_filter", "context_length", "maximum context")
    ):
        return False

    if status_code == 400:
        return True
    return bool(
        re.search(r"\b400\b", combined_low)
        or "reasoning_split" in combined_low
        or re.search(r"\b2013\b", combined_low)
        or "invalidparameter" in combined_low
    )


class MiniMaxLLMProvider(LLMProvider):
    """MiniMax OpenAI-compatible LLM provider (`MiniMax-M4`)."""

    provider_name = "minimax"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._openai: AsyncOpenAI | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._cached_client_key: tuple[int | None, str, str] | None = None

    def _resolve_openai_base_url(self) -> str:
        raw_base = str(
            getattr(self.settings, "minimax_base_url", DEFAULT_MINIMAX_BASE_URL)
            or DEFAULT_MINIMAX_BASE_URL
        ).strip()
        root_url = resolve_minimax_root_url(raw_base)
        return f"{root_url}/v1"

    def _get_openai(self) -> AsyncOpenAI:
        api_key = str(getattr(self.settings, "minimax_api_key", "") or "").strip()
        if api_key.lower().startswith("bearer "):
            api_key = api_key[7:].strip()
        eff_key = api_key or "UNSET_MINIMAX_API_KEY"
        compat_base = self._resolve_openai_base_url()
        cache_key = (_current_loop_id(), eff_key, compat_base)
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
                api_key=eff_key,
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
        wire_model = normalize_minimax_llm_model_id(model_id)
        provider = OpenAIProvider(openai_client=self._get_openai())
        profile = OpenAIModelProfile(
            supports_thinking=True,
            supports_image_input=False,
            supports_video_input=False,
            supports_audio_file_input=False,
            openai_supports_strict_tool_definition=False,
            openai_chat_supports_max_completion_tokens=False,
            openai_chat_supports_allowed_tools=False,
            openai_chat_thinking_field="reasoning_content",
            openai_chat_send_back_thinking_parts="field",
        )
        return OpenAIChatModel(model_name=wire_model, provider=provider, profile=profile)

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        api_key = str(getattr(self.settings, "minimax_api_key", "") or "").strip()
        if not api_key:
            raise RuntimeError(
                "未配置 MiniMax API Key，请先在「个人设置 → 模型服务」中配置你的 MiniMax API Key"
            )

        wire_model = normalize_minimax_llm_model_id(req.model_id)
        messages: list[dict[str, Any]] = []
        if req.system_prompt:
            messages.append({"role": "system", "content": req.system_prompt})

        if req.image_urls:
            content_parts: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": u}} for u in req.image_urls if u
            ]
            content_parts.append({"type": "text", "text": req.prompt})
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": req.prompt})

        params = dict(req.params or {})
        base_kwargs: dict[str, Any] = {
            "model": wire_model,
            "messages": messages,
        }
        max_tok = params.get("max_tokens")
        if max_tok is None:
            max_tok = params.get("max_output_tokens")
        if max_tok is not None and not isinstance(max_tok, bool):
            base_kwargs["max_tokens"] = int(max_tok)

        for allowed_k in ("temperature", "top_p", "seed", "stop", "response_format"):
            if allowed_k in params and params[allowed_k] is not None:
                base_kwargs[allowed_k] = params[allowed_k]

        user_extra_body: dict[str, Any] = {}
        if isinstance(params.get("extra_body"), dict):
            user_extra_body.update(params["extra_body"])

        raw_effort = (
            getattr(req, "thinking_effort", None)
            or getattr(req, "reasoning_effort", None)
            or params.get("reasoning_effort")
            or params.get("thinking_effort")
        )
        if raw_effort is not None and not isinstance(raw_effort, bool):
            eff_str = str(raw_effort).strip().lower()
            if eff_str and eff_str != "auto":
                user_extra_body.setdefault("reasoning_effort", eff_str)

        first_extra_body = {**user_extra_body, "reasoning_split": True}
        client = self._get_openai()

        try:
            try:
                response = await client.chat.completions.create(
                    **base_kwargs,
                    extra_body=first_extra_body,
                )
            except Exception as exc:
                if not _is_http_400_param_rejection(exc):
                    raise
                fallback_extra = {
                    k: v
                    for k, v in user_extra_body.items()
                    if k not in ("reasoning_split", "reasoning_effort")
                }
                retry_kwargs = dict(base_kwargs)
                if fallback_extra:
                    retry_kwargs["extra_body"] = fallback_extra
                response = await client.chat.completions.create(**retry_kwargs)
        except APIStatusError as api_exc:
            err_body = getattr(api_exc, "body", None)
            if err_body is None:
                err_body = str(api_exc)
            try:
                _check_minimax_base_resp(
                    err_body,
                    http_status=api_exc.status_code,
                    resp=getattr(api_exc, "response", None),
                )
            except Exception as translated_exc:
                raise translated_exc from api_exc
            raise

        raw_dump = response.model_dump() if hasattr(response, "model_dump") else (
            dict(response) if isinstance(response, dict) else {}
        )
        if isinstance(raw_dump, dict) and isinstance(raw_dump.get("base_resp"), dict):
            _check_minimax_base_resp(raw_dump)

        choices = (
            response.get("choices")
            if isinstance(response, dict)
            else getattr(response, "choices", None)
        ) or []
        first_choice = choices[0] if choices else None
        msg = (
            first_choice.get("message")
            if isinstance(first_choice, dict)
            else getattr(first_choice, "message", None)
        ) if first_choice is not None else None

        raw_content = str(
            (msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")) or ""
        )
        reasoning_text = _extract_reasoning_from_message(msg)
        clean_text, stripped_thought = strip_leading_think_blocks(raw_content)
        if not reasoning_text and stripped_thought:
            reasoning_text = stripped_thought

        usage_obj = (
            response.get("usage")
            if isinstance(response, dict)
            else getattr(response, "usage", None)
        )
        if hasattr(usage_obj, "model_dump"):
            usage = usage_obj.model_dump()
        elif isinstance(usage_obj, dict):
            usage = dict(usage_obj)
        else:
            usage = {}

        req_id_raw = (
            response.get("id")
            if isinstance(response, dict)
            else getattr(response, "id", None)
        )
        vendor_request_id = str(req_id_raw).strip() if req_id_raw else None

        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            text=clean_text,
            reasoning=reasoning_text or None,
            usage=usage,
            vendor_request_id=vendor_request_id,
        )
