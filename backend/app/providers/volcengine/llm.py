"""Volcengine Ark LLM & Multimodal Understanding provider (Text / Image / Video / Audio).

Uses official `arkruntime.AsyncArk` (`responses.create` + `files.create`) for direct multimodal
understanding, and `OpenAIChatModel` over Ark's OpenAI-compatible v3 endpoint for PydanticAI agents.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from app.core.config import Settings
from app.providers.base import LLMProvider, TextGenerationRequest, TextGenerationResult
from app.providers.volcengine.client import (
    build_volcengine_ark_client,
    build_volcengine_openai_client,
    translate_volcengine_error,
)


class VolcengineLLMProvider(LLMProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ark = build_volcengine_ark_client(settings)
        self._openai = build_volcengine_openai_client(settings)

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        provider = OpenAIProvider(openai_client=self._openai)
        return OpenAIChatModel(model_name=model_id, provider=provider)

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
        uploaded = await self._ark.files.create(**kwargs)
        await self._ark.files.wait_for_processing(uploaded.id)
        return str(uploaded.id)

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        """Execute Text / Image / Video / Audio understanding via official Ark Responses API."""
        if not self.settings.volcengine_ark_api_key:
            raise RuntimeError("VOLCENGINE_ARK_API_KEY is not configured.")

        input_items: list[dict[str, Any]] = []
        if req.system_prompt:
            input_items.append({"role": "system", "content": req.system_prompt})

        user_content: list[dict[str, Any]] = []

        # 1. Image understanding inputs
        for image_url in req.image_urls:
            user_content.append({"type": "input_image", "image_url": image_url})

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

        extra_params = {k: v for k, v in req.params.items() if k != "max_tokens"}
        if (
            "max_tokens" in req.params
            and "max_output_tokens" not in extra_params
            and req.params["max_tokens"] is not None
        ):
            extra_params["max_output_tokens"] = req.params["max_tokens"]

        kwargs: dict[str, Any] = {
            "model": req.model_id,
            "input": input_items,
            **extra_params,
        }
        if req.thinking_enabled is not None:
            kwargs["thinking"] = {"type": "enabled" if req.thinking_enabled else "disabled"}

        try:
            response = await self._ark.responses.create(**kwargs)
        except Exception as exc:
            friendly = translate_volcengine_error(exc, model_id=req.model_id)
            if friendly is not None:
                raise friendly from exc
            raise
        text_parts: list[str] = []
        reasoning_parts: list[str] = []

        for output_item in getattr(response, "output", None) or []:
            item_type = getattr(output_item, "type", None)
            if item_type == "reasoning":
                for summary in getattr(output_item, "summary", None) or []:
                    if getattr(summary, "type", None) == "summary_text":
                        reasoning_parts.append(getattr(summary, "text", ""))
            elif item_type == "message":
                for content_part in getattr(output_item, "content", None) or []:
                    if getattr(content_part, "type", None) == "output_text":
                        text_parts.append(getattr(content_part, "text", ""))

        usage_obj = getattr(response, "usage", None)
        usage = usage_obj.model_dump() if hasattr(usage_obj, "model_dump") else {}

        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            text="\n".join(p for p in text_parts if p),
            reasoning="\n".join(p for p in reasoning_parts if p) or None,
            usage=usage,
        )
