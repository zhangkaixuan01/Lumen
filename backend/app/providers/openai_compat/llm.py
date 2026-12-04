"""Generic OpenAI-compatible LLM provider for plugging in OpenAI / DeepSeek / OpenRouter / Gemini."""

from __future__ import annotations

from typing import Any

from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from app.providers.base import LLMProvider, TextGenerationRequest, TextGenerationResult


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
        )
