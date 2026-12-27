"""Canonical node model IDs, aliases, labels and tier defaults."""

from __future__ import annotations

import re
from typing import Any

MINIMAX_SPEECH_MAX_CHARACTERS = 10_000

NODE_MODEL_CATALOG: dict[str, tuple[tuple[str, str], ...]] = {
    "image": (
        ("volcengine:doubao-seedream-5-5-261028", "Seedream 5.5"),
        ("volcengine:doubao-seedream-5-0-pro", "Seedream 5.0 Pro"),
        ("volcengine:doubao-seedream-5-0-flash", "Seedream 5.0 Flash"),
        ("dashscope:qwen-image-3.0-pro", "Qwen-Image 3.0 Pro"),
        ("dashscope:wan2.7-image-pro", "Wan 2.7 Image Pro"),
    ),
    "video": (
        ("volcengine:doubao-seedance-2-5-260628", "Seedance 2.5"),
        ("volcengine:doubao-seedance-2-6-261215", "Seedance 2.6"),
        ("volcengine:doubao-seedance-2-5-flash", "Seedance 2.5 Flash"),
        ("volcengine:doubao-seedance-2-0", "Seedance 2.0"),
        ("dashscope:wan3.0-video", "万相 Wan 3.0"),
        ("dashscope:wan3.0-video-prime", "万相 Wan 3.0 Prime"),
        ("dashscope:wan2.2-s2v", "万相 Wan 2.2 数字人口型"),
        ("dashscope:happywan", "HappyWan"),
        ("dashscope:happywan-prime", "HappyWan Prime"),
        ("minimax:MiniMax-H3", "海螺 MiniMax H3"),
        ("minimax:MiniMax-Hailuo-2.3", "海螺 Hailuo 2.3"),
        ("minimax:MiniMax-Hailuo-2.3-Fast", "海螺 Hailuo 2.3 Fast"),
        ("kling:kling-v3", "可灵 Kling 3.0"),
        ("kling:kling-v3-omni", "可灵 Kling 3.0 Omni"),
        ("kling:kling-4.5-preview", "可灵 Kling 4.5 Preview"),
    ),
    "audio": (
        ("volcengine:seed-audio-1.0", "Seed Audio 1.0"),
        ("volcengine:doubao-seed-audio-1-5-261128", "Seed Audio 1.5"),
        ("dashscope:cosyvoice-v3-flash", "CosyVoice v3 Flash"),
        ("dashscope:cosyvoice-v3-plus", "CosyVoice v3 Plus"),
        ("dashscope:qwen3-tts-vc-realtime-2026-01-15", "Qwen3-TTS-VC"),
        ("volcengine:seed-icl-2.0", "火山 ICL 2.0"),
        ("deepseek:deepseek-tts", "DeepSeek TTS"),
        ("minimax:speech-2.8-hd", "MiniMax Speech 2.8 HD"),
        ("minimax:speech-2.8-turbo", "MiniMax Speech 2.8 Turbo"),
        ("minimax:music-3.0", "MiniMax Music 3.0"),
    ),
    "text": (
        ("deepseek:deepseek-flash", "DeepSeek V4 Flash"),
        ("deepseek:deepseek-v4-pro", "DeepSeek V4 Pro"),
        ("volcengine:doubao-seed-2-1-pro-260915", "Doubao Seed 2.1 Pro"),
        ("volcengine:doubao-seed-2-1-lite-260915", "Doubao Seed 2.1 Lite"),
        ("volcengine:deepseek-v3-1", "DeepSeek V3.1"),
        ("volcengine:doubao-seed-evolving", "Doubao Seed Evolving"),
        ("dashscope:qwen3.8-omni-flash", "Qwen 3.8 Omni Flash"),
        ("minimax:MiniMax-M4", "MiniMax M4"),
    ),
}

DEFAULT_NODE_MODELS: dict[str, str] = {mod: items[0][0] for mod, items in NODE_MODEL_CATALOG.items()}

MEDIA_QUALITY_TIERS = ("auto", "economy", "quality")
VALID_VIDEO_RESOLUTIONS = ("480p", "720p", "768p", "1080p", "2k", "4k")
KLING_ALLOWED_VIDEO_RATIOS = ("16:9", "9:16", "1:1")
_KLING_RATIO_CLAMP_MAP: dict[str, str] = {
    "16:9": "16:9",
    "4:3": "16:9",
    "3:2": "16:9",
    "21:9": "16:9",
    "adaptive": "16:9",
    "auto": "16:9",
    "9:16": "9:16",
    "3:4": "9:16",
    "2:3": "9:16",
    "4:5": "9:16",
    "1:1": "1:1",
}

_VOLCENGINE_VOICE_PRESET_IDS: frozenset[str] = frozenset(
    {
        "zh_female_warm",
        "zh_male_narration",
        "zh_youth_energetic",
        "zh_female_sweet",
    }
)
_MINIMAX_VOICE_PRESET_IDS: frozenset[str] = frozenset(
    v.lower()
    for v in (
        "Chinese (Mandarin)_Warm_Bestie",
        "Chinese (Mandarin)_News_Anchor",
        "Chinese (Mandarin)_Reliable_Executive",
        "Chinese (Mandarin)_Wise_Women",
        "Chinese (Mandarin)_Gentle_Senior",
        "Chinese (Mandarin)_Gentleman",
        "Chinese (Mandarin)_Sweet_Lady",
        "Chinese (Mandarin)_Mature_Woman",
        "Chinese (Mandarin)_Radio_Host",
        "Chinese (Mandarin)_Storyteller",
        "Chinese (Mandarin)_Cute_Spirit",
        "Chinese (Mandarin)_Sincere_Adult",
        "male-qn-qingse",
        "male-qn-jingying",
        "male-qn-badao",
        "male-qn-daxuesheng",
        "female-shaonv",
        "female-yujie",
        "female-chengshu",
        "female-tianmei",
        "presenter_male",
        "presenter_female",
        "audiobook_male_1",
        "audiobook_female_1",
    )
)


def get_voice_preset_provider(voice_id: str | None) -> str | None:
    """Return `'volcengine' | 'minimax' | None` for a preset `voice_id`."""
    if not isinstance(voice_id, str):
        return None
    trimmed = voice_id.strip()
    if not trimmed or trimmed.lower() == "auto":
        return None
    low = trimmed.lower()
    if (
        low in _MINIMAX_VOICE_PRESET_IDS
        or trimmed.startswith("Chinese (Mandarin)_")
        or bool(re.match(r"^(?:male|female)-qn-", trimmed, re.IGNORECASE))
        or bool(re.match(r"^(?:male|female)-(?:tianmei|chengshu|yujie|shaonv)", trimmed, re.IGNORECASE))
    ):
        return "minimax"
    if (
        low in _VOLCENGINE_VOICE_PRESET_IDS
        or bool(re.match(r"^zh_(?:female|male|youth)_", trimmed, re.IGNORECASE))
        or low.startswith("speaker://")
        or trimmed.startswith("S_")
    ):
        return "volcengine"
    return None


ECONOMY_NODE_MODELS: dict[str, str] = {
    "image": "volcengine:doubao-seedream-5-0-flash",
    "video": "volcengine:doubao-seedance-2-5-flash",
    "audio": "volcengine:seed-audio-1.0",
    "text": "deepseek:deepseek-flash",
}

QUALITY_NODE_MODELS: dict[str, str] = {
    "image": "volcengine:doubao-seedream-5-5-261028",
    "video": "volcengine:doubao-seedance-2-6-261215",
    "audio": "volcengine:seed-audio-1.0",
    "text": "deepseek:deepseek-flash",
}

AUTO_FLAGSHIP_VIDEO_MODEL = "volcengine:doubao-seedance-2-5-260628"


def normalize_media_tier(raw_tier: Any) -> str:
    s = str(raw_tier or "").strip().lower()
    if s in ("economy", "flash", "fast", "lite", "save", "cheap", "省钱", "省钱优先"):
        return "economy"
    if s in ("quality", "flagship", "pro", "hd", "旗舰", "画质", "画质优先"):
        return "quality"
    return "auto"


_ALL_MODEL_LABELS: dict[str, str] = {spec: label for items in NODE_MODEL_CATALOG.values() for spec, label in items}

_MODALITY_MODEL_ALIASES: dict[str, dict[str, str]] = {
    "image": {
        "flash": "volcengine:doubao-seedream-5-0-flash",
        "lite": "volcengine:doubao-seedream-5-0-flash",
        "fast": "volcengine:doubao-seedream-5-0-flash",
        "seedream-flash": "volcengine:doubao-seedream-5-0-flash",
        "seedream5.0flash": "volcengine:doubao-seedream-5-0-flash",
        "seedream-5.0-flash": "volcengine:doubao-seedream-5-0-flash",
        "seedream-5-0-flash": "volcengine:doubao-seedream-5-0-flash",
        "doubao-seedream-flash": "volcengine:doubao-seedream-5-0-flash",
        "doubao-seedream-5.0-flash": "volcengine:doubao-seedream-5-0-flash",
        "doubao-seedream-5-0-flash-260915": "volcengine:doubao-seedream-5-0-flash",
        "volcengine:doubao-seedream-5-0-flash-260915": "volcengine:doubao-seedream-5-0-flash",
        "pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream-pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream5.0pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream-5.0-pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream-5-0-pro": "volcengine:doubao-seedream-5-0-pro",
        "doubao-seedream-5.0-pro": "volcengine:doubao-seedream-5-0-pro",
        "doubao-seedream-5-0-pro-260628": "volcengine:doubao-seedream-5-0-pro",
        "volcengine:doubao-seedream-5-0-pro-260628": "volcengine:doubao-seedream-5-0-pro",
        "seedream": "volcengine:doubao-seedream-5-5-261028",
        "seedream5.5": "volcengine:doubao-seedream-5-5-261028",
        "seedream-5.5": "volcengine:doubao-seedream-5-5-261028",
        "seedream-5-5": "volcengine:doubao-seedream-5-5-261028",
        "doubao-seedream-5-5": "volcengine:doubao-seedream-5-5-261028",
        "doubao-seedream-5.5": "volcengine:doubao-seedream-5-5-261028",
        "qwen-image-3.0-pro": "dashscope:qwen-image-3.0-pro",
        "qwen-image-3-0-pro": "dashscope:qwen-image-3.0-pro",
        "qwen-image-3.0": "dashscope:qwen-image-3.0-pro",
        "qwen-image-3": "dashscope:qwen-image-3.0-pro",
        "qwen-image": "dashscope:qwen-image-3.0-pro",
        "qwenimage-3.0-pro": "dashscope:qwen-image-3.0-pro",
        "qwenimage3.0pro": "dashscope:qwen-image-3.0-pro",
        "bailian:qwen-image-3.0-pro": "dashscope:qwen-image-3.0-pro",
        "wan2.7-image-pro": "dashscope:wan2.7-image-pro",
        "wan-2.7-image-pro": "dashscope:wan2.7-image-pro",
        "wan2-7-image-pro": "dashscope:wan2.7-image-pro",
        "wan-2-7-image-pro": "dashscope:wan2.7-image-pro",
        "wan2.7-image": "dashscope:wan2.7-image-pro",
        "wan2.7": "dashscope:wan2.7-image-pro",
        "wan-2.7": "dashscope:wan2.7-image-pro",
        "wan27-image-pro": "dashscope:wan2.7-image-pro",
        "bailian:wan2.7-image-pro": "dashscope:wan2.7-image-pro",
    },
    "video": {
        "flash": "volcengine:doubao-seedance-2-5-flash",
        "lite": "volcengine:doubao-seedance-2-5-flash",
        "fast": "volcengine:doubao-seedance-2-5-flash",
        "seedance-flash": "volcengine:doubao-seedance-2-5-flash",
        "seedance2.5flash": "volcengine:doubao-seedance-2-5-flash",
        "seedance-2.5-flash": "volcengine:doubao-seedance-2-5-flash",
        "seedance-2-5-flash": "volcengine:doubao-seedance-2-5-flash",
        "doubao-seedance-flash": "volcengine:doubao-seedance-2-5-flash",
        "doubao-seedance-2.5-flash": "volcengine:doubao-seedance-2-5-flash",
        "doubao-seedance-2-5-flash-261115": "volcengine:doubao-seedance-2-5-flash",
        "pro": "volcengine:doubao-seedance-2-5-260628",
        "seedance": "volcengine:doubao-seedance-2-5-260628",
        "seedance2.5": "volcengine:doubao-seedance-2-5-260628",
        "seedance-2.5": "volcengine:doubao-seedance-2-5-260628",
        "seedance-2-5": "volcengine:doubao-seedance-2-5-260628",
        "doubao-seedance-2-5": "volcengine:doubao-seedance-2-5-260628",
        "doubao-seedance-2.5": "volcengine:doubao-seedance-2-5-260628",
        "doubao-seedance-2-5-260128": "volcengine:doubao-seedance-2-5-260628",
        "volcengine:doubao-seedance-2-5-260128": "volcengine:doubao-seedance-2-5-260628",
        "seedance-2.6": "volcengine:doubao-seedance-2-6-261215",
        "seedance-2-6": "volcengine:doubao-seedance-2-6-261215",
        "seedance2.6": "volcengine:doubao-seedance-2-6-261215",
        "seedance26": "volcengine:doubao-seedance-2-6-261215",
        "doubao-seedance-2.6": "volcengine:doubao-seedance-2-6-261215",
        "doubao-seedance-2-6": "volcengine:doubao-seedance-2-6-261215",
        "doubao-seedance-2-6-261215": "volcengine:doubao-seedance-2-6-261215",
        "volcengine:seedance-2.6": "volcengine:doubao-seedance-2-6-261215",
        "volcengine:doubao-seedance-2-6": "volcengine:doubao-seedance-2-6-261215",
        "seedance2.0": "volcengine:doubao-seedance-2-0",
        "seedance-2.0": "volcengine:doubao-seedance-2-0",
        "seedance-2-0": "volcengine:doubao-seedance-2-0",
        "doubao-seedance-2.0": "volcengine:doubao-seedance-2-0",
        "doubao-seedance-2-0-260128": "volcengine:doubao-seedance-2-0",
        "happywan": "dashscope:happywan",
        "happy-wan": "dashscope:happywan",
        "dashscope-happywan": "dashscope:happywan",
        "bailian-happywan": "dashscope:happywan",
        "bailian:happywan": "dashscope:happywan",
        "happywan-prime": "dashscope:happywan-prime",
        "happy-wan-prime": "dashscope:happywan-prime",
        "happywanprime": "dashscope:happywan-prime",
        "dashscope-happywan-prime": "dashscope:happywan-prime",
        "bailian-happywan-prime": "dashscope:happywan-prime",
        "bailian:happywan-prime": "dashscope:happywan-prime",
        "wan3.0": "dashscope:wan3.0-video",
        "wan-3.0": "dashscope:wan3.0-video",
        "wan3-0": "dashscope:wan3.0-video",
        "wan3.0-video": "dashscope:wan3.0-video",
        "wan-3.0-video": "dashscope:wan3.0-video",
        "wan30": "dashscope:wan3.0-video",
        "wan30-video": "dashscope:wan3.0-video",
        "dashscope:wan3.0": "dashscope:wan3.0-video",
        "bailian:wan3.0-video": "dashscope:wan3.0-video",
        "wan3.0-prime": "dashscope:wan3.0-video-prime",
        "wan-3.0-prime": "dashscope:wan3.0-video-prime",
        "wan3.0-video-prime": "dashscope:wan3.0-video-prime",
        "wan-3.0-video-prime": "dashscope:wan3.0-video-prime",
        "wan30-prime": "dashscope:wan3.0-video-prime",
        "wan30-video-prime": "dashscope:wan3.0-video-prime",
        "dashscope:wan3.0-prime": "dashscope:wan3.0-video-prime",
        "bailian:wan3.0-video-prime": "dashscope:wan3.0-video-prime",
        "wan2.2-s2v": "dashscope:wan2.2-s2v",
        "wan-2.2-s2v": "dashscope:wan2.2-s2v",
        "wan2-2-s2v": "dashscope:wan2.2-s2v",
        "wan22-s2v": "dashscope:wan2.2-s2v",
        "wan-s2v": "dashscope:wan2.2-s2v",
        "s2v": "dashscope:wan2.2-s2v",
        "bailian:wan2.2-s2v": "dashscope:wan2.2-s2v",
        "minimax-h3": "minimax:MiniMax-H3",
        "minimax:minimax-h3": "minimax:MiniMax-H3",
        "hailuo-h3": "minimax:MiniMax-H3",
        "h3": "minimax:MiniMax-H3",
        "hailuo:minimax-h3": "minimax:MiniMax-H3",
        "hailuo-2.3": "minimax:MiniMax-Hailuo-2.3",
        "hailuo-2-3": "minimax:MiniMax-Hailuo-2.3",
        "hailuo2.3": "minimax:MiniMax-Hailuo-2.3",
        "hailuo23": "minimax:MiniMax-Hailuo-2.3",
        "minimax-hailuo-2.3": "minimax:MiniMax-Hailuo-2.3",
        "minimax-hailuo-2-3": "minimax:MiniMax-Hailuo-2.3",
        "minimax:minimax-hailuo-2.3": "minimax:MiniMax-Hailuo-2.3",
        "minimax:hailuo-2.3": "minimax:MiniMax-Hailuo-2.3",
        "hailuo-2.3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "hailuo-2-3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "hailuo2.3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "hailuo23-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "minimax-hailuo-2.3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "minimax-hailuo-2-3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "minimax:minimax-hailuo-2.3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "minimax:hailuo-2.3-fast": "minimax:MiniMax-Hailuo-2.3-Fast",
        "kling-3.0": "kling:kling-v3",
        "kling-3-0": "kling:kling-v3",
        "kling-3": "kling:kling-v3",
        "kling3.0": "kling:kling-v3",
        "kling3": "kling:kling-v3",
        "kling-v3": "kling:kling-v3",
        "kling-v3.0": "kling:kling-v3",
        "kling:kling-3.0": "kling:kling-v3",
        "kling-v3-omni": "kling:kling-v3-omni",
        "kling-v3.0-omni": "kling:kling-v3-omni",
        "kling-3.0-omni": "kling:kling-v3-omni",
        "kling-3-0-omni": "kling:kling-v3-omni",
        "kling-3-omni": "kling:kling-v3-omni",
        "kling3.0-omni": "kling:kling-v3-omni",
        "kling-omni": "kling:kling-v3-omni",
        "kling:kling-3.0-omni": "kling:kling-v3-omni",
        "kling-4.5": "kling:kling-4.5-preview",
        "kling-4-5": "kling:kling-4.5-preview",
        "kling4.5": "kling:kling-4.5-preview",
        "kling45": "kling:kling-4.5-preview",
        "kling-v4.5": "kling:kling-4.5-preview",
        "kling-v4-5": "kling:kling-4.5-preview",
        "kling-4.5-preview": "kling:kling-4.5-preview",
        "kling-4-5-preview": "kling:kling-4.5-preview",
        "kling:kling-4.5": "kling:kling-4.5-preview",
    },
    "audio": {
        "flash": "volcengine:seed-audio-1.0",
        "seed-audio": "volcengine:seed-audio-1.0",
        "seedaudio1.0": "volcengine:seed-audio-1.0",
        "seed-audio-1": "volcengine:seed-audio-1.0",
        "seed-audio-1.5": "volcengine:doubao-seed-audio-1-5-261128",
        "seed-audio-1-5": "volcengine:doubao-seed-audio-1-5-261128",
        "seedaudio1.5": "volcengine:doubao-seed-audio-1-5-261128",
        "seedaudio-1.5": "volcengine:doubao-seed-audio-1-5-261128",
        "seedaudio-1-5": "volcengine:doubao-seed-audio-1-5-261128",
        "doubao-seed-audio-1-5": "volcengine:doubao-seed-audio-1-5-261128",
        "doubao-seed-audio-1.5": "volcengine:doubao-seed-audio-1-5-261128",
        "audio-1.5": "volcengine:doubao-seed-audio-1-5-261128",
        "audio-1-5": "volcengine:doubao-seed-audio-1-5-261128",
        "1.5": "volcengine:doubao-seed-audio-1-5-261128",
        "qwen3-tts-vc": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen3-tts-vc-2026-01-22": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "dashscope:qwen3-tts-vc-2026-01-22": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen3-tts-vc-realtime": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen3-tts-vc-realtime-2026-01-15": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "dashscope:qwen3-tts-vc-realtime": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen-tts-vc": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen3-tts": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen-vc": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "dashscope-qwen3-tts-vc": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "dashscope-qwen3-tts-vc-realtime": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "bailian:qwen3-tts-vc": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "bailian:qwen3-tts-vc-2026-01-22": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "bailian:qwen3-tts-vc-realtime": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "bailian:qwen3-tts-vc-realtime-2026-01-15": "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "cosyvoice-v3-plus": "dashscope:cosyvoice-v3-plus",
        "cosyvoice3-plus": "dashscope:cosyvoice-v3-plus",
        "cosyvoice-plus": "dashscope:cosyvoice-v3-plus",
        "bailian:cosyvoice-v3-plus": "dashscope:cosyvoice-v3-plus",
        "cosyvoice": "dashscope:cosyvoice-v3-flash",
        "cosyvoice-v3": "dashscope:cosyvoice-v3-flash",
        "cosyvoice3": "dashscope:cosyvoice-v3-flash",
        "cosyvoice-v3-flash": "dashscope:cosyvoice-v3-flash",
        "cosyvoice3-flash": "dashscope:cosyvoice-v3-flash",
        "cosyvoice-flash": "dashscope:cosyvoice-v3-flash",
        "bailian:cosyvoice": "dashscope:cosyvoice-v3-flash",
        "bailian:cosyvoice-v3": "dashscope:cosyvoice-v3-flash",
        "bailian:cosyvoice-v3-flash": "dashscope:cosyvoice-v3-flash",
        "seed-icl-2.0": "volcengine:seed-icl-2.0",
        "seed-icl-2-0": "volcengine:seed-icl-2.0",
        "seed-icl": "volcengine:seed-icl-2.0",
        "icl-2.0": "volcengine:seed-icl-2.0",
        "icl-2-0": "volcengine:seed-icl-2.0",
        "icl2.0": "volcengine:seed-icl-2.0",
        "icl2": "volcengine:seed-icl-2.0",
        "volcengine:seed-icl-2-0": "volcengine:seed-icl-2.0",
        "volcengine:icl-2.0": "volcengine:seed-icl-2.0",
        "deepseek-tts": "deepseek:deepseek-tts",
        "tts": "volcengine:seed-audio-1.0",
        "speech-2.8-hd": "minimax:speech-2.8-hd",
        "speech-2-8-hd": "minimax:speech-2.8-hd",
        "speech2.8-hd": "minimax:speech-2.8-hd",
        "speech2.8hd": "minimax:speech-2.8-hd",
        "speech-2.8": "minimax:speech-2.8-hd",
        "minimax-speech-2.8-hd": "minimax:speech-2.8-hd",
        "speech-2.8-turbo": "minimax:speech-2.8-turbo",
        "speech-2-8-turbo": "minimax:speech-2.8-turbo",
        "speech2.8-turbo": "minimax:speech-2.8-turbo",
        "speech2.8turbo": "minimax:speech-2.8-turbo",
        "minimax-speech-2.8-turbo": "minimax:speech-2.8-turbo",
        "music-3.0": "minimax:music-3.0",
        "music-3-0": "minimax:music-3.0",
        "music3.0": "minimax:music-3.0",
        "music-3": "minimax:music-3.0",
        "minimax-music-3.0": "minimax:music-3.0",
        "minimax-music": "minimax:music-3.0",
    },
    "text": {
        "flash": "deepseek:deepseek-flash",
        "deepseek-flash": "deepseek:deepseek-flash",
        "deepseekv4flash": "deepseek:deepseek-flash",
        "pro": "deepseek:deepseek-v4-pro",
        "v4-pro": "deepseek:deepseek-v4-pro",
        "deepseek-pro": "deepseek:deepseek-v4-pro",
        "deepseek-v4-pro": "deepseek:deepseek-v4-pro",
        "deepseekv4pro": "deepseek:deepseek-v4-pro",
        "lite": "volcengine:doubao-seed-2-1-lite-260915",
        "seed-lite": "volcengine:doubao-seed-2-1-lite-260915",
        "doubao-lite": "volcengine:doubao-seed-2-1-lite-260915",
        "doubao-seed-2-1-lite": "volcengine:doubao-seed-2-1-lite-260915",
        "seed-pro": "volcengine:doubao-seed-2-1-pro-260915",
        "doubao-pro": "volcengine:doubao-seed-2-1-pro-260915",
        "doubao-seed-2-1-pro": "volcengine:doubao-seed-2-1-pro-260915",
        "deepseek-v3-1": "volcengine:deepseek-v3-1",
        "deepseekv3.1": "volcengine:deepseek-v3-1",
        "doubao-seed-evolving": "volcengine:doubao-seed-evolving",
        "seed-evolving": "volcengine:doubao-seed-evolving",
        "evolving": "volcengine:doubao-seed-evolving",
        "ark:doubao-seed-evolving": "volcengine:doubao-seed-evolving",
        "qwen3.8-omni-flash": "dashscope:qwen3.8-omni-flash",
        "qwen-3.8-omni-flash": "dashscope:qwen3.8-omni-flash",
        "qwen3-8-omni-flash": "dashscope:qwen3.8-omni-flash",
        "qwen3.8-omni": "dashscope:qwen3.8-omni-flash",
        "qwen-omni-flash": "dashscope:qwen3.8-omni-flash",
        "qwen-omni": "dashscope:qwen3.8-omni-flash",
        "bailian:qwen3.8-omni-flash": "dashscope:qwen3.8-omni-flash",
        "minimax-m4": "minimax:MiniMax-M4",
        "minimax:minimax-m4": "minimax:MiniMax-M4",
        "m4": "minimax:MiniMax-M4",
    },
}

_ALLOWED_PROVIDER_PREFIXES_BY_MODALITY: dict[str, set[str]] = {
    "image": {"volcengine", "dashscope"},
    "video": {"volcengine", "dashscope", "minimax", "kling"},
    "audio": {"volcengine", "dashscope", "minimax", "deepseek"},
    "text": {"volcengine", "deepseek", "dashscope", "minimax", "openai"},
}


def get_default_node_model_spec(modality: str) -> str:
    return DEFAULT_NODE_MODELS.get(str(modality or "").strip().lower(), DEFAULT_NODE_MODELS["image"])


def format_node_model_label(spec: str | None) -> str:
    clean = str(spec or "").strip()
    if not clean:
        return ""
    if clean in _ALL_MODEL_LABELS:
        return _ALL_MODEL_LABELS[clean]
    for mod in NODE_MODEL_CATALOG:
        norm, _ = normalize_node_model_spec(mod, clean)
        if norm and norm in _ALL_MODEL_LABELS:
            return _ALL_MODEL_LABELS[norm]
    return clean.split(":", 1)[-1]


def normalize_node_model_spec(modality: str, raw_model: Any) -> tuple[str | None, str | None]:
    """Normalize a node `model` ID/shorthand for `modality`, returning `(canonical_spec, error_msg)`."""
    if raw_model is None:
        return None, None
    raw_s = str(raw_model).strip()
    if not raw_s or raw_s.lower() in ("none", "null", "default", "auto"):
        return None, None

    mod = str(modality or "").strip().lower()
    catalog = NODE_MODEL_CATALOG.get(mod)
    if not catalog:
        return raw_s, None

    low = raw_s.lower()
    compact = "".join(low.split()).replace("_", "-")
    bare_compact = compact.split(":", 1)[-1] if ":" in compact else compact

    # 1. Exact canonical spec, bare model_id without provider prefix, or human display label
    for spec, label in catalog:
        spec_low = spec.lower()
        spec_bare = spec_low.split(":", 1)[-1]
        lbl_compact = "".join(label.lower().split()).replace("_", "-")
        if low == spec_low or bare_compact == spec_bare or compact == lbl_compact or bare_compact == lbl_compact:
            return spec, None

    # 2. Modality-specific shorthand & synonym lookup (e.g. "flash", "seedream 5.0 flash", "doubao-seedream-5-0-flash")
    aliases = _MODALITY_MODEL_ALIASES.get(mod, {})
    if compact in aliases:
        return aliases[compact], None
    if bare_compact in aliases:
        return aliases[bare_compact], None

    # 3. Detect cross-modality mistakes (e.g., passing `deepseek-flash` or `seedance` to an `image` node)
    for other_mod, other_items in NODE_MODEL_CATALOG.items():
        if other_mod == mod:
            continue
        other_aliases = _MODALITY_MODEL_ALIASES.get(other_mod, {})
        matched_other: str | None = None
        for o_spec, o_lbl in other_items:
            o_low = o_spec.lower()
            o_bare = o_low.split(":", 1)[-1]
            o_lbl_c = "".join(o_lbl.lower().split()).replace("_", "-")
            if low == o_low or bare_compact == o_bare or compact == o_lbl_c:
                matched_other = o_spec
                break
        if not matched_other and bare_compact not in ("flash", "pro", "lite", "fast"):
            matched_other = other_aliases.get(compact) or other_aliases.get(bare_compact)
        if matched_other:
            opts_str = " | ".join(f"{s} ({lbl})" for s, lbl in catalog)
            return None, (
                f"模型 '{raw_s}' 属于 {other_mod} 模态，不能用于 {mod} 节点；{mod} 节点可选模型为: {opts_str}"
            )

    # 4. Allow custom Volcengine Ark Endpoint IDs (`volcengine:ep-...` or `ep-...`) & OpenAI-compat text specs
    allowed_provs = _ALLOWED_PROVIDER_PREFIXES_BY_MODALITY.get(mod, set())
    if bare_compact.startswith("ep-") and "volcengine" in allowed_provs:
        ep_id = raw_s.split(":", 1)[-1].strip() if ":" in raw_s else raw_s
        return f"volcengine:{ep_id}", None
    if ":" in raw_s:
        prov, mid = raw_s.split(":", 1)
        prov_low = prov.strip().lower()
        mid_clean = mid.strip()
        if prov_low == "openai" and mod == "text" and mid_clean:
            return f"openai:{mid_clean}", None

    opts_str = " | ".join(f"{s} ({lbl})" for s, lbl in catalog)
    return None, f"不支持的 {mod} 节点模型 '{raw_s}'；可选标准模型为: {opts_str}"
