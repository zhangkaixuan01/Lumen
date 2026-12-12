"""Generic OpenAI-compatible LLM provider for plugging in OpenAI / DeepSeek / OpenRouter / Gemini."""

from __future__ import annotations

from typing import Any

from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from app.providers.base import LLMProvider, TextGenerationRequest, TextGenerationResult


def _extract_vendor_request_id(resp: Any) -> str | None:
    if resp is None:
        return None
    if isinstance(resp, dict):
        raw = resp.get("id") or resp.get("request_id")
    else:
        raw = (
            getattr(resp, "id", None)
            or getattr(resp, "request_id", None)
            or getattr(resp, "_request_id", None)
        )
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        clean = str(raw).strip()
        if clean:
            return clean
    headers = getattr(resp, "headers", None)
    if headers is None:
        http_resp = getattr(resp, "response", None)
        headers = getattr(http_resp, "headers", None) if http_resp is not None else None
    if headers is not None and hasattr(headers, "get"):
        h = headers.get("x-request-id") or headers.get("X-Request-Id")
        if isinstance(h, str) and h.strip():
            return h.strip()
    return None


class OpenAICompatLLMProvider(LLMProvider):
    def __init__(
        self,
        *,
        provider_name: str = "openai",
        api_key: str,
        base_url: str,
    ) -> None:
        self.provider_name = provider_name
        self._client = AsyncOpenAI(api_key=api_key or "UNSET_API_KEY", base_url=base_url)

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        provider = OpenAIProvider(openai_client=self._client)
        return OpenAIChatModel(model_name=model_id, provider=provider)

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        messages: list[dict[str, Any]] = []
        if req.system_prompt:
            messages.append({"role": "system", "content": req.system_prompt})
        messages.append({"role": "user", "content": req.prompt})

        resp = await self._client.chat.completions.create(
            model=req.model_id,
            messages=messages,  # type: ignore[arg-type]
            **req.params,
        )
        text = resp.choices[0].message.content or ""
        usage = resp.usage.model_dump() if resp.usage else {}
        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            text=text,
            usage=usage,
            vendor_request_id=_extract_vendor_request_id(resp),
        )
