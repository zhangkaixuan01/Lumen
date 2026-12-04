"""Official DeepSeek provider package (Responses API protocol & Balance API)."""

from app.providers.deepseek.audio import DeepSeekAudioProvider
from app.providers.deepseek.balance import DeepSeekAPIError, fetch_deepseek_user_balance
from app.providers.deepseek.llm import DeepSeekLLMProvider, normalize_deepseek_effort
from app.providers.deepseek.search import (
    call_deepseek_fetch_api,
    call_deepseek_search_api,
    extract_deepseek_response_telemetry,
)

__all__ = [
    "DeepSeekAPIError",
    "DeepSeekAudioProvider",
    "DeepSeekLLMProvider",
    "call_deepseek_fetch_api",
    "call_deepseek_search_api",
    "extract_deepseek_response_telemetry",
    "fetch_deepseek_user_balance",
    "normalize_deepseek_effort",
]
