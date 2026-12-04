"""Official DeepSeek LLM provider powered by the Responses API (`https://api.deepseek.com/responses`).

Supports:
- Agent base models: `deepseek-v4-pro` and `deepseek-flash`
- Official DeepSeek thinking / reasoning effort levels: `none` | `low` | `high` | `max`
- PydanticAI `OpenAIResponsesModel` + `DeepSeekProvider` (enabling server-side strict `json_schema`
  structured outputs even while Thinking Mode is active)
"""

from __future__ import annotations

from typing import Any, Literal

import httpx
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from app.core.config import Settings
from app.providers.base import LLMProvider, TextGenerationRequest, TextGenerationResult

DeepSeekEffort = Literal["none", "low", "high", "max"]

_LEGACY_EFFORT_MAP: dict[str, DeepSeekEffort] = {
    "auto": "high",
    "none": "none",
    "off": "none",
    "low": "low",
    "minimal": "low",
    "fast": "low",
    "high": "high",
    "medium": "high",
    "xhigh": "high",
    "expert": "high",
    "max": "max",
    "ultra": "max",
}

_COMPLEX_GOAL_KEYWORDS: tuple[str, ...] = (
    "分镜",
    "脚本",
    "全套",
    "方案",
    "工作流",
    "策划",
    "故事",
    "短片",
    "广告片",
    "宣传片",
    "系列",
    "对比",
    "多机位",
    "首尾帧",
    "storyboard",
    "workflow",
    "campaign",
)

_QUICK_EDIT_KEYWORDS: tuple[str, ...] = (
    "排版",
    "打组",
    "解组",
    "重命名",
    "改名",
    "改标题",
    "删除",
    "清空",
    "连接",
    "连线",
    "断开",
    "移到",
    "移动",
    "对齐",
    "撤销",
    "上锁",
    "解锁",
    "切换版本",
    "保存记忆",
    "记住",
)


def normalize_deepseek_effort(raw: str | None) -> DeepSeekEffort:
    """Normalize effort string to official DeepSeek Responses API `reasoning.effort` values."""
    if not raw:
        return "high"
    return _LEGACY_EFFORT_MAP.get(raw.strip().lower(), "high")


def resolve_adaptive_deepseek_effort(
    raw: str | None,
    *,
    goal: str = "",
    is_wrapup_step: bool = False,
    resume_reason: str | None = None,
    has_media_or_attachments: bool = False,
) -> DeepSeekEffort:
    """Resolve `"auto"` into `"low"` vs `"high"` per task complexity & step phase, while preserving manual overrides."""
    clean = (raw or "auto").strip().lower()
    if clean and clean != "auto":
        return normalize_deepseek_effort(clean)
    if is_wrapup_step:
        return "low"
    if resume_reason == "generation_done" or has_media_or_attachments:
        return "high"
    text = (goal or "").strip()
    low_text = text.lower()
    if any(kw in low_text for kw in _COMPLEX_GOAL_KEYWORDS) or len(text) > 68:
        return "high"
    if any(kw in low_text for kw in _QUICK_EDIT_KEYWORDS) or len(text) <= 36:
        return "low"
    return "high"


class DeepSeekLLMProvider(LLMProvider):
    provider_name = "deepseek"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = AsyncOpenAI(
            api_key=settings.deepseek_api_key or "UNSET_API_KEY",
            base_url=settings.deepseek_base_url.rstrip("/"),
            timeout=httpx.Timeout(
                connect=20.0,
                read=float(settings.deepseek_stream_idle_timeout_sec),
                write=60.0,
                pool=20.0,
            ),
        )
        self._pydantic_provider = DeepSeekProvider(openai_client=self._client)

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        """Build PydanticAI `OpenAIResponsesModel` targeting `https://api.deepseek.com/responses`."""
        return OpenAIResponsesModel(model_id, provider=self._pydantic_provider)

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        """Execute direct text/reasoning request over DeepSeek's official `/responses` endpoint."""
        if not self.settings.deepseek_api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not configured.")

        raw_effort = req.params.get("reasoning_effort") or req.params.get("thinking_effort")
        if raw_effort is not None:
            effort = normalize_deepseek_effort(str(raw_effort))
        elif req.thinking_enabled is False:
            effort = "none"
        else:
            effort = "high"

        extra_params = {
            k: v
            for k, v in req.params.items()
            if k not in ("reasoning_effort", "thinking_effort", "reasoning", "max_tokens")
        }
        if (
            "max_tokens" in req.params
            and "max_output_tokens" not in extra_params
            and req.params["max_tokens"] is not None
        ):
            extra_params["max_output_tokens"] = req.params["max_tokens"]

        user_content: list[dict[str, Any]] = []
        if "flash" in req.model_id.lower():
            for image_url in req.image_urls:
                user_content.append({"type": "input_image", "image_url": image_url})
        user_content.append({"type": "input_text", "text": req.prompt})

        response = await self._client.responses.create(
            model=req.model_id,
            instructions=req.system_prompt or None,
            input=[{"role": "user", "content": user_content}],  # type: ignore[arg-type]
            reasoning={"effort": effort},  # type: ignore[arg-type]
            **extra_params,
        )

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        for item in getattr(response, "output", None) or []:
            itype = getattr(item, "type", None)
            if itype == "reasoning":
                for s in getattr(item, "summary", None) or []:
                    if getattr(s, "text", None):
                        reasoning_parts.append(str(s.text))
                for c in getattr(item, "content", None) or []:
                    if getattr(c, "text", None):
                        reasoning_parts.append(str(c.text))
            elif itype == "message":
                for part in getattr(item, "content", None) or []:
                    if getattr(part, "type", None) == "output_text" and getattr(part, "text", None):
                        text_parts.append(str(part.text))

        out_text = "\n".join(p for p in text_parts if p) or getattr(response, "output_text", "") or ""
        usage_obj = getattr(response, "usage", None)
        usage = usage_obj.model_dump() if hasattr(usage_obj, "model_dump") else {}

        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            text=out_text,
            reasoning="\n".join(p for p in reasoning_parts if p) or None,
            usage=usage,
        )
