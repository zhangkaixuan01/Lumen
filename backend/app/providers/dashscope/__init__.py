"""Alibaba Cloud Bailian (DashScope / Model Studio) provider adapters."""

from app.providers.dashscope.image import (
    QWEN_IMAGE_3_0_PRO_MODEL_ID,
    WAN_2_7_IMAGE_PRO_MODEL_ID,
    DashScopeImageProvider,
    resolve_dashscope_image_size,
)
from app.providers.dashscope.llm import (
    QWEN_3_8_OMNI_FLASH_MODEL_ID,
    DashScopeLLMProvider,
)
from app.providers.dashscope.video import (
    BAILIAN_CONSOLE_URL,
    HAPPYWAN_MODELS,
    DashScopeVideoProvider,
    probe_dashscope_connection,
    resolve_dashscope_base_url,
    resolve_dashscope_flexible_base_url,
    translate_dashscope_error,
)

__all__ = [
    "BAILIAN_CONSOLE_URL",
    "DashScopeImageProvider",
    "DashScopeLLMProvider",
    "DashScopeVideoProvider",
    "HAPPYWAN_MODELS",
    "QWEN_3_8_OMNI_FLASH_MODEL_ID",
    "QWEN_IMAGE_3_0_PRO_MODEL_ID",
    "WAN_2_7_IMAGE_PRO_MODEL_ID",
    "probe_dashscope_connection",
    "resolve_dashscope_base_url",
    "resolve_dashscope_flexible_base_url",
    "resolve_dashscope_image_size",
    "translate_dashscope_error",
]
