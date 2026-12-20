"""MiniMax Open Platform multi-modal provider adapters (Audio / Video / LLM)."""

from app.providers.minimax.audio import (
    DEFAULT_MINIMAX_BASE_URL,
    MINIMAX_CONSOLE_URL,
    MINIMAX_DEFAULT_VOICE_ID,
    MINIMAX_SYSTEM_VOICES,
    MiniMaxAudioProvider,
    _check_minimax_base_resp,
    probe_minimax_connection,
    resolve_minimax_root_url,
    resolve_minimax_voice_id,
)
from app.providers.minimax.llm import (
    MINIMAX_M4_MODEL_ID,
    MiniMaxLLMProvider,
    strip_leading_think_blocks,
)
from app.providers.minimax.video import (
    MiniMaxVideoProvider,
    is_minimax_v2_video_model,
    normalize_minimax_video_model_id,
)

__all__ = [
    "DEFAULT_MINIMAX_BASE_URL",
    "MINIMAX_CONSOLE_URL",
    "MINIMAX_DEFAULT_VOICE_ID",
    "MINIMAX_M4_MODEL_ID",
    "MINIMAX_SYSTEM_VOICES",
    "MiniMaxAudioProvider",
    "MiniMaxLLMProvider",
    "MiniMaxVideoProvider",
    "_check_minimax_base_resp",
    "is_minimax_v2_video_model",
    "normalize_minimax_video_model_id",
    "probe_minimax_connection",
    "resolve_minimax_root_url",
    "resolve_minimax_voice_id",
    "strip_leading_think_blocks",
]
