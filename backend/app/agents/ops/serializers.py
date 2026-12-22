"""Node/edge SSE serializers, snapshot builders, and canvas op write/authorization guards."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    scrub_cross_user_character_cards as scrub_cross_user_character_cards,
)
from app.agents.character_cards import (
    scrub_cross_user_output as scrub_cross_user_output,
)
from app.agents.character_cards import (
    scrub_cross_user_params as scrub_cross_user_params,
)
from app.agents.character_cards import (
    scrub_cross_user_private_bindings as scrub_cross_user_private_bindings,
)
from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate
from app.services.timeline_spec import strip_timeline_snapshots

MODALITY_BADGES: dict[str, dict[str, str]] = {
    "text": {"name": "Agent", "role_label": "文案分镜", "color": "#3B82F6"},
    "image": {"name": "Agent", "role_label": "视觉图像", "color": "#F25F6D"},
    "video": {"name": "Agent", "role_label": "动态影像", "color": "#787AF6"},
    "audio": {"name": "Agent", "role_label": "声音设计", "color": "#19B890"},
}

VALID_MODALITIES = ("text", "image", "video", "audio")
VALID_GROUP_COLORS = ("slate", "blue", "emerald", "amber", "violet", "rose")
VALID_PIN_COLORS = ("emerald", "amber", "blue", "purple", "rose")
PIN_COLOR_SYNONYMS: dict[str, str] = {
    "green": "emerald",
    "绿": "emerald",
    "绿色": "emerald",
    "已确认": "emerald",
    "通过": "emerald",
    "yellow": "amber",
    "orange": "amber",
    "黄": "amber",
    "黄色": "amber",
    "橙": "amber",
    "橙色": "amber",
    "待确认": "amber",
    "待定": "amber",
    "cyan": "blue",
    "sky": "blue",
    "蓝": "blue",
    "蓝色": "blue",
    "青": "blue",
    "青色": "blue",
    "参考": "blue",
    "候选": "blue",
    "violet": "purple",
    "magenta": "purple",
    "紫": "purple",
    "紫色": "purple",
    "精选": "purple",
    "重点参考": "purple",
    "red": "rose",
    "pink": "rose",
    "红": "rose",
    "红色": "rose",
    "粉": "rose",
    "粉色": "rose",
    "需修改": "rose",
    "待修改": "rose",
    "待返工": "rose",
    "作废": "rose",
}
VALID_EDGE_SLOTS = ("first_frame", "last_frame", "reference", "audio_drive", "video_ref")
EDGE_SLOT_SYNONYMS: dict[str, str] = {
    "start_frame": "first_frame",
    "end_frame": "last_frame",
    "ref": "reference",
    "reference_image": "reference",
    "audio": "audio_drive",
    "ref_audio": "audio_drive",
    "reference_audio": "audio_drive",
    "video": "video_ref",
    "ref_video": "video_ref",
    "reference_video": "video_ref",
}
VERSIONED_MEDIA_OUTPUT_KEYS = (
    "url",
    "thumbnail_url",
    "object_key",
    "asset_id",
    "last_frame_url",
    "extra_image_urls",
    "prompt",
    "text",
    "transcript",
    "mime_type",
    "model_id",
    "ratio",
    "resolution",
    "duration",
    "width",
    "height",
    "size_bytes",
    "seed",
    "vendor_task_id",
    "is_draft",
    "track_type",
    "track_description",
    "dubbed_video_url",
    "subtitle",
    "subtitle_srt",
    "subtitle_source_srt",
    "web_search_calls",
    "layers_manifest",
    "z_index",
    "layer_name",
    "layer_description",
    "bounding_box",
    "text_recognition",
    "source",
    "generation_provider",
    "voice_clone_id",
)


def normalize_pin_colors(raw_colors: Any) -> tuple[list[str], list[str]]:
    """Normalize pin colors (mapping common synonyms) and return `(valid_colors, invalid_tokens)`."""
    tokens = _as_str_list(raw_colors)
    valid: list[str] = []
    invalid: list[str] = []
    for tok in tokens:
        low = tok.strip().lower()
        if not low:
            continue
        mapped = PIN_COLOR_SYNONYMS.get(low, low)
        if mapped in VALID_PIN_COLORS:
            if mapped not in valid:
                valid.append(mapped)
        else:
            invalid.append(tok)
    return valid, invalid


def _is_derived_provenance_edge(ce: Any) -> bool:
    """Return True when `ce` is a non-input provenance edge (`edge_meta.relation == 'derived'`)."""
    edge_meta = getattr(ce, "edge_meta", None)
    return (
        isinstance(edge_meta, dict)
        and str(edge_meta.get("relation") or "").strip().lower() == "derived"
    )


def normalize_edge_slot(raw_slot: Any) -> tuple[str | None, str | None]:
    """Normalize an edge slot value, returning `(canonical_slot, error_msg)`."""
    if raw_slot is None:
        return None, None
    s = str(raw_slot).strip().lower()
    if not s or s == "none":
        return None, None
    mapped = EDGE_SLOT_SYNONYMS.get(s, s)
    if mapped in VALID_EDGE_SLOTS:
        return mapped, None
    return None, (
        f"不支持的连线槽位 '{raw_slot}'，可选值为: {', '.join(VALID_EDGE_SLOTS)}"
    )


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

DEFAULT_NODE_MODELS: dict[str, str] = {
    mod: items[0][0] for mod, items in NODE_MODEL_CATALOG.items()
}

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

_USER_ECONOMY_KEYWORDS: tuple[str, ...] = (
    "flash",
    "省钱",
    "低成本",
    "便宜",
    "省流",
    "快速预览",
    "草稿预览",
    "先出草稿",
    "先看草稿",
)

_USER_QUALITY_KEYWORDS: tuple[str, ...] = (
    "旗舰",
    "最高画质",
    "高清成片",
    "最终成片",
    "电影级精修",
    "精修终稿",
    "seedream 5.5",
    "seedream5.5",
    "seedream-5.5",
    "seedance 2.5 pro",
    "终稿",
)

_ANCHOR_ASSET_KEYWORDS: tuple[str, ...] = (
    "三视图",
    "设定图",
    "设定卡",
    "角色卡",
    "角色设定",
    "人物设定",
    "定妆",
    "基准图",
    "主视觉锚点",
    "character sheet",
    "turnaround",
    "model sheet",
)

_CANDIDATE_EXPLORATION_KEYWORDS: tuple[str, ...] = (
    "候选",
    "方案a",
    "方案b",
    "方案c",
    "方案1",
    "方案2",
    "方案3",
    "草稿",
    "抽卡",
    "variation",
    "candidate",
)

_VIDEO_AUDIO_SYNC_KEYWORDS: tuple[str, ...] = (
    "音画同步",
    "对口型",
    "口型同步",
    "唇形同步",
    "lip sync",
    "lipsync",
)


_NEGATED_ECONOMY_RE = re.compile(
    r"(?:不要|不用|别用|不是|拒绝|取消|关闭|非)\s*"
    r"(?:flash|草稿预览|草稿|先出草稿|先看草稿|省钱|低成本|便宜|快速预览)",
    re.IGNORECASE,
)


USER_TURN_DELIMITER = "\n---TURN---\n"


def append_user_turn_text(existing: str, *turns: str, max_len: int = 4000) -> str:
    """Append one or more user turns using an explicit turn delimiter so multi-line turns stay intact."""
    segments: list[str] = []
    for raw_part in (existing, *turns):
        part_s = str(raw_part or "").strip()
        if not part_s:
            continue
        for seg in part_s.split(USER_TURN_DELIMITER):
            clean_seg = seg.strip()
            if clean_seg and (not segments or segments[-1] != clean_seg):
                segments.append(clean_seg)
    if not segments:
        return ""
    joined = USER_TURN_DELIMITER.join(segments)
    if len(joined) <= max_len:
        return joined
    # Preserve the most recent complete turn(s) within `max_len` without slicing across the delimiter.
    kept: list[str] = []
    used = 0
    for seg in reversed(segments):
        extra = len(seg) + (len(USER_TURN_DELIMITER) if kept else 0)
        if kept and used + extra > max_len:
            break
        kept.append(seg)
        used += extra
    kept.reverse()
    out = USER_TURN_DELIMITER.join(kept)
    return out[-max_len:] if len(out) > max_len else out


def _extract_latest_turn_text(user_text: str) -> str:
    """Extract only the latest user turn/steer from potentially concatenated multi-turn `user_text`."""
    raw = (user_text or "").strip()
    if not raw:
        return ""
    if USER_TURN_DELIMITER in raw:
        turns = [seg.strip() for seg in raw.split(USER_TURN_DELIMITER) if seg.strip()]
        return turns[-1] if turns else ""
    return raw


def user_explicitly_named_flagship_model(modality: str, user_text: str) -> bool:
    """Return True if the latest user turn explicitly requested a flagship model for `modality`."""
    u_turn = _extract_latest_turn_text(user_text).lower()
    if not u_turn:
        return False
    mod = str(modality or "").strip().lower()
    if mod == "image":
        return any(
            k in u_turn
            for k in (
                "seedream 5.5",
                "seedream5.5",
                "seedream-5.5",
                "seedream-5-5",
                "doubao-seedream-5-5",
                "seedream 5.0 pro",
                "seedream5.0pro",
                "seedream-5.0-pro",
                "seedream-5-0-pro",
                "doubao-seedream-5-0-pro",
                "qwen-image",
                "qwenimage",
                "千问生图",
                "wan2.7",
                "wan 2.7",
                "wan-2.7",
                "万相2.7",
            )
        )
    if mod == "video":
        return any(
            k in u_turn
            for k in (
                "seedance 2.6",
                "seedance2.6",
                "seedance-2.6",
                "doubao-seedance-2-6",
                "2.6",
                "seedance 2.5 pro",
                "seedance2.5pro",
                "seedance-2.5-pro",
                "doubao-seedance-2-5-260628",
                "seedance 2.5旗舰",
                "seedance 2.5 旗舰",
                "seedance2.5旗舰",
                "seedance 2.0",
                "seedance2.0",
                "seedance-2.0",
                "doubao-seedance-2-0",
                "happywan",
                "happy-wan",
                "happywan-prime",
                "happywan prime",
                "happy-wan-prime",
                "wan3",
                "wan 3.0",
                "wan-3.0",
                "万相3.0",
                "万相 3.0",
                "s2v",
                "wan2.2",
                "wan 2.2",
                "kling",
                "可灵",
                "hailuo",
                "海螺",
                "minimax",
                "h3",
                "阿里云百炼",
                "百炼",
            )
        )
    if mod == "audio":
        return any(
            k in u_turn
            for k in (
                "speech-2.8-hd",
                "speech 2.8 hd",
                "speech2.8hd",
                "music-3.0",
                "music 3.0",
                "cosyvoice-v3-plus",
                "cosyvoice v3 plus",
                "cosyvoice plus",
                "seed-audio-1.5",
                "seed audio 1.5",
            )
        )
    return False


_NEGATED_HAPPYWAN_RE = re.compile(
    r"(?:不要用?|不用|别用|勿用|非)\s*(?:阿里云)?(?:百炼|happy-?wan(?:\s*prime)?)",
    re.IGNORECASE,
)
_NEGATED_AUDIO_1_0_RE = re.compile(
    r"(?:不要用?|不用|别用|勿用|非)\s*(?:seed[-\s]*audio[-\s]*1[.-]0|音频\s*1\.0|1\.0)",
    re.IGNORECASE,
)
_NEGATED_AUDIO_1_5_RE = re.compile(
    r"(?:不要用?|不用|别用|勿用|非)\s*(?:doubao-)?(?:seed[-\s]*audio[-\s]*1[.-]5|音频\s*1\.5|1\.5)",
    re.IGNORECASE,
)
_NEGATED_VOICE_CLONE_MODEL_RE = re.compile(
    r"(?:不要用?|不用|别用|勿用|非)\s*(?:阿里云)?(?:"
    r"cosyvoice(?:[-\s]*v?3)?(?:[-\s]*(?:plus|flash))?"
    r"|qwen3?[-\s]*tts(?:[-\s]*vc)?(?:[-\s]*realtime)?"
    r"|seed[-\s]*icl(?:[-\s]*2\.0)?"
    r"|火山\s*icl(?:[-\s]*2\.0)?"
    r"|icl[-\s]*2\.0"
    r"|百炼"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_BARE_AUDIO_1_0_RE = re.compile(
    r"(?<![0-9a-z.])(?<!语速)(?<!倍速)(?<!音量)1\.0(?!\s*[秒s倍])(?![0-9a-z.])",
    re.IGNORECASE,
)
_PURE_INSTRUMENTAL_OR_SFX_KEYWORDS = (
    "纯音乐",
    "纯钢琴",
    "纯伴奏",
    "无对白",
    "无人声",
    "纯音效",
    "环境音效",
    "雨声",
    "bgm",
    "instrumental",
    "sound effect",
)
_PURE_MUSIC_SFX_NODE_KEYWORDS = (
    *_PURE_INSTRUMENTAL_OR_SFX_KEYWORDS,
    "背景音乐",
    "配乐",
    "音效",
    "环境音",
    "氛围音乐",
    "拟音",
    "soundtrack",
    "ambient",
    "sfx",
)
_SPOKEN_DIALOGUE_CUES = (
    "旁白",
    "配音",
    "对白",
    "台词",
    "朗读",
    "独白",
    "播报",
    "解说",
    "人声",
    "说道",
    "voiceover",
    "narration",
    "dialogue",
)
_NEGATED_SPOKEN_DIALOGUE_RE = re.compile(
    r"(?:无|没有|不含|不带|不加|不要)\s*(?:对白|人声|旁白|配音|台词|独白|朗读)"
    r"|\b(?:no|without)\s+(?:vocals?|voiceover|narration|dialogue|speech)\b",
    re.IGNORECASE,
)
_QUOTED_DIALOGUE_RE = re.compile(r'[“"「『][^”"」』]{2,}[”"」』]')


def _extract_duration_int(raw_dur: Any) -> int:
    if raw_dur is None:
        return 0
    s = str(raw_dur).strip()
    if s == "-1":
        return -1
    try:
        f = float(s)
        return int(f) if math.isfinite(f) else 0
    except (TypeError, ValueError, OverflowError):
        m = re.search(r"\d+", s)
        return int(m.group(0)) if m else 0


def _coerce_param_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def clamp_video_params_for_model(
    model_spec: str | None,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Normalize Kling `mode` (`std`/`pro` -> `kling_mode`) and clamp per-model resolution/duration/ratio."""
    if not isinstance(params, dict):
        return params
    raw_mode_tok = str(params.get("mode") or "").strip().lower()
    if raw_mode_tok in ("std", "pro"):
        if str(params.get("kling_mode") or "").strip().lower() not in ("std", "pro"):
            params["kling_mode"] = raw_mode_tok
        params.pop("mode", None)

    raw_m = str(model_spec or "").strip()
    if not raw_m:
        return params
    norm_m, _ = normalize_node_model_spec("video", raw_m)
    m_low = (norm_m or raw_m).strip().lower().replace("_", "-")

    raw_res = str(params.get("resolution") or "").strip().lower()
    if raw_res in ("1440p", "1440"):
        raw_res = "2k"
        params["resolution"] = "2k"
    elif raw_res in ("2160p", "2160"):
        raw_res = "4k"
        params["resolution"] = "4k"
    elif raw_res in ("480", "720", "768", "1080"):
        raw_res = f"{raw_res}p"
        params["resolution"] = raw_res

    if "seedance-2-6" in m_low or "seedance-2.6" in m_low or "seedance2.6" in m_low:
        if raw_res == "480p":
            params["resolution"] = "720p"
        params.pop("is_draft", None)
        params.pop("draft", None)
    elif "wan2.2-s2v" in m_low or "wan-2.2-s2v" in m_low:
        if raw_res in ("1080p", "2k", "4k", "768p"):
            params["resolution"] = "720p"
    elif "hailuo-2.3" in m_low or "hailuo-2-3" in m_low:
        if raw_res in ("480p", "720p"):
            raw_res = "768p"
            params["resolution"] = "768p"
        elif raw_res in ("2k", "4k"):
            raw_res = "1080p"
            params["resolution"] = "1080p"
        if raw_res == "1080p":
            params["duration"] = 6
        elif "duration" in params and params.get("duration") is not None:
            dur_i = _extract_duration_int(params.get("duration"))
            if dur_i != 0:
                params["duration"] = 10 if dur_i >= 8 else 6
    elif "minimax-h3" in m_low or "hailuo-h3" in m_low:
        if raw_res == "720p":
            params["resolution"] = "768p"
        elif raw_res in ("1080p", "4k"):
            params["resolution"] = "2k"
    elif m_low.startswith("kling:") or "kling" in m_low:
        raw_ratio = str(params.get("ratio") or "").strip().lower().replace("：", ":")
        if raw_ratio and raw_ratio not in KLING_ALLOWED_VIDEO_RATIOS:
            params["ratio"] = _KLING_RATIO_CLAMP_MAP.get(raw_ratio, "16:9")
        if "kling-4.5" in m_low or "kling-4-5" in m_low:
            is_draft_k45 = _coerce_param_bool(
                params.get("is_draft") if "is_draft" in params else params.get("draft")
            )
            if is_draft_k45 and raw_res in ("", "480p", "720p"):
                params["resolution"] = "480p"
            elif not raw_res:
                params["resolution"] = "1080p"
            elif raw_res in ("720p", "768p", "2k", "4k"):
                params["resolution"] = "1080p"
            params.pop("is_draft", None)
            params.pop("draft", None)
        else:
            if raw_res == "480p":
                params["resolution"] = "720p"
            elif raw_res in ("768p", "2k", "4k"):
                params["resolution"] = "1080p"

    is_keyframe_only_m = (
        "hailuo-2.3" in m_low
        or "hailuo-2-3" in m_low
        or "kling-4.5" in m_low
        or "kling-4-5" in m_low
        or ((m_low.startswith("kling:") or "kling" in m_low) and "omni" not in m_low)
    )
    if is_keyframe_only_m:
        if str(params.get("video_mode") or "").strip().lower() not in ("", "first_last"):
            params["video_mode"] = "first_last"
            params.pop("omni_reference_task_type", None)
        elif str(params.get("omni_reference_task_type") or "").strip().lower() not in (
            "",
            "first_last",
        ):
            params.pop("omni_reference_task_type", None)

    if (
        "hailuo-2.3" not in m_low
        and "hailuo-2-3" not in m_low
        and "duration" in params
        and params.get("duration") is not None
        and not isinstance(params.get("duration"), bool)
    ):
        raw_dur_val = params.get("duration")
        raw_dur_tok = str(raw_dur_val).strip().lower()
        if raw_dur_val != -1 and raw_dur_tok not in ("-1", "auto", "adaptive"):
            dur_i = _extract_duration_int(raw_dur_val)
            if dur_i > 0:
                dur_bounds: tuple[int, int] | None = None
                if "wan2.2-s2v" in m_low or "wan-2.2-s2v" in m_low:
                    dur_bounds = (2, 20)
                elif "happywan" in m_low or "happy-wan" in m_low:
                    dur_bounds = (2, 45)
                elif "wan3.0" in m_low or "wan-3.0" in m_low or "wan3-0" in m_low:
                    dur_bounds = (2, 30)
                elif "minimax-h3" in m_low or "hailuo-h3" in m_low:
                    dur_bounds = (4, 15)
                elif "kling-4.5" in m_low or "kling-4-5" in m_low:
                    dur_bounds = (3, 45)
                elif m_low.startswith("kling:") or "kling" in m_low:
                    dur_bounds = (3, 15)
                elif (
                    "seedance-2-0" in m_low
                    or "seedance-2.0" in m_low
                    or "seedance2.0" in m_low
                    or "seedance2-0" in m_low
                ):
                    dur_bounds = (4, 15)
                elif (
                    "seedance-2-5" in m_low
                    or "seedance-2.5" in m_low
                    or "seedance2.5" in m_low
                    or "seedance-2-6" in m_low
                    or "seedance-2.6" in m_low
                    or "seedance2.6" in m_low
                ):
                    dur_bounds = (4, 30)
                if dur_bounds is not None:
                    params["duration"] = max(dur_bounds[0], min(dur_bounds[1], dur_i))
    return params


def sync_video_mode_params(
    merged_params: dict[str, Any],
    incoming_patch: dict[str, Any] | None,
    *,
    model_spec: str | None = None,
) -> dict[str, Any]:
    """Keep `video_mode`, `omni_reference_task_type`, `kling_mode`, and frame params synchronized."""
    for src_dict in (incoming_patch, merged_params):
        if isinstance(src_dict, dict) and "mode" in src_dict:
            raw_m_val = str(src_dict.get("mode") or "").strip().lower()
            if raw_m_val in ("std", "pro"):
                has_explicit_kling_mode = (
                    isinstance(incoming_patch, dict)
                    and "kling_mode" in incoming_patch
                    and str(incoming_patch.get("kling_mode") or "").strip().lower() in ("std", "pro")
                )
                if not has_explicit_kling_mode:
                    merged_params["kling_mode"] = raw_m_val
                merged_params.pop("mode", None)
                break

    if not isinstance(incoming_patch, dict):
        if model_spec:
            clamp_video_params_for_model(model_spec, merged_params)
        return merged_params
    has_explicit_omni = (
        "omni_reference_task_type" in incoming_patch
        and incoming_patch.get("omni_reference_task_type") is not None
        and str(incoming_patch.get("omni_reference_task_type") or "").strip() != ""
    )
    if has_explicit_omni:
        omni_val = str(incoming_patch.get("omni_reference_task_type") or "").strip().lower()
        if "video_mode" not in incoming_patch and omni_val in ("edit", "extend", "reference", "auto"):
            merged_params["video_mode"] = "reference" if omni_val == "auto" else omni_val
    elif "omni_reference_task_type" in incoming_patch:
        merged_params.pop("omni_reference_task_type", None)
        if "video_mode" not in incoming_patch and str(
            merged_params.get("video_mode") or ""
        ).strip().lower() in ("edit", "extend"):
            merged_params["video_mode"] = "reference"

    if "video_mode" in incoming_patch and not has_explicit_omni:
        vm = str(incoming_patch.get("video_mode") or "").strip().lower()
        if vm in ("edit", "extend"):
            merged_params["omni_reference_task_type"] = vm
        elif vm in ("first_last", "reference"):
            merged_params.pop("omni_reference_task_type", None)

    eff_vm = str(
        merged_params.get("omni_reference_task_type") or merged_params.get("video_mode") or ""
    ).strip().lower()
    if eff_vm in ("reference", "edit", "extend", "auto"):
        for fk in ("first_frame_url", "last_frame_url", "first_frame", "last_frame"):
            incoming_val = incoming_patch.get(fk)
            has_truthy_incoming = (
                fk in incoming_patch
                and incoming_val is not None
                and (
                    bool(str(incoming_val).strip())
                    if isinstance(incoming_val, str)
                    else bool(incoming_val)
                )
            )
            if not has_truthy_incoming:
                merged_params.pop(fk, None)

    if model_spec:
        clamp_video_params_for_model(model_spec, merged_params)
    return merged_params


def can_downgrade_video_model(
    target_model: str | None,
    *,
    ref_image_count: int = 0,
    ref_video_count: int = 0,
    ref_audio_count: int = 0,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate whether a video task/node can safely switch/downgrade to `target_model`.

    Checks Seedance 2.5 Flash & Seedance 2.0 hard protocol limits (reference counts, resolution,
    duration, output format, draft / draft_task_id, and Seedance 2.0 pure-audio prohibition).
    Returns `(allowed, chinese_reason_or_None)`.
    """
    p = dict(params) if isinstance(params, dict) else {}
    raw_t = str(target_model or "").strip()
    norm_t, _ = normalize_node_model_spec("video", raw_t) if raw_t else (None, None)
    t_low = (norm_t or raw_t).strip().lower().replace("_", "-")
    if not t_low:
        return True, None

    p_imgs = p.get("reference_images")
    p_vids = p.get("reference_videos")
    p_auds = p.get("reference_audios")
    eff_img = max(int(ref_image_count or 0), len(p_imgs) if isinstance(p_imgs, list) else 0)
    eff_vid = max(int(ref_video_count or 0), len(p_vids) if isinstance(p_vids, list) else 0)
    eff_aud = max(int(ref_audio_count or 0), len(p_auds) if isinstance(p_auds, list) else 0)
    raw_mode = str(
        p.get("omni_reference_task_type") or p.get("video_mode") or ""
    ).strip().lower()
    has_param_frames = raw_mode not in ("reference", "edit", "extend") and bool(
        str(p.get("first_frame_url") or "").strip()
        or str(p.get("last_frame_url") or "").strip()
        or str(p.get("first_frame") or "").strip()
        or str(p.get("last_frame") or "").strip()
    )

    res_low = str(p.get("resolution") or "").strip().lower()
    out_fmt = str(p.get("output_format") or "").strip().lower()
    is_draft = _coerce_param_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
    draft_task_id = str(p.get("draft_task_id") or "").strip()
    dur_val = _extract_duration_int(p.get("duration"))

    is_wan22_s2v = (
        "wan2.2-s2v" in t_low
        or "wan-2.2-s2v" in t_low
        or "wan2-2-s2v" in t_low
        or "wan22-s2v" in t_low
        or "wan-s2v" in t_low
        or t_low in ("s2v", "dashscope:s2v")
    )
    if is_wan22_s2v:
        reasons_s2v: list[str] = []
        if draft_task_id or is_draft:
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_s2v.append(f"万相 Wan 2.2 数字人口型仅支持 480p / 720p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持 mov 封装")
        if dur_val > 20:
            reasons_s2v.append(f"万相 Wan 2.2 数字人口型最长支持 20 秒（当前 {dur_val} 秒）")
        if str(p.get("last_frame_url") or p.get("last_frame") or "").strip():
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持尾帧 (last_frame)")
        has_ff_s2v = bool(str(p.get("first_frame_url") or p.get("first_frame") or "").strip())
        eff_img_s2v = max(eff_img, 1 if has_ff_s2v else 0)
        if eff_vid > 0 or eff_img > 1 or eff_aud > 1:
            reasons_s2v.append(
                "万相 Wan 2.2 数字人口型仅支持 1 张人像图 + 1 段人声"
                f"（当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        elif eff_img_s2v < 1 or eff_aud < 1:
            reasons_s2v.append(
                f"万相 Wan 2.2 数字人口型需接入 1 张人像图 + 1 段人声（当前 {eff_img_s2v} 图 / {eff_aud} 音）"
            )
        if reasons_s2v:
            return False, "；".join(reasons_s2v)
        return True, None

    is_wan30 = "wan3.0" in t_low or "wan-3.0" in t_low or "wan3-0" in t_low or "wan30" in t_low
    if is_wan30:
        lbl_w3 = "万相 Wan 3.0 Prime" if "prime" in t_low else "万相 Wan 3.0"
        reasons_w3: list[str] = []
        if draft_task_id or is_draft:
            reasons_w3.append(f"{lbl_w3} 不支持样片模式或样片升清")
        if res_low in ("2k", "4k"):
            reasons_w3.append(f"{lbl_w3} 最高支持 1080p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_w3.append(f"{lbl_w3} 不支持 mov 封装")
        if dur_val > 30:
            reasons_w3.append(f"{lbl_w3} 最长支持 30 秒视频（当前 {dur_val} 秒）")
        if eff_img > 10 or eff_vid > 5 or eff_aud > 5 or (eff_img + eff_vid + eff_aud) > 20:
            reasons_w3.append(
                f"参考素材超出 {lbl_w3} 上限（最多 10 图 / 5 视 / 5 音、总计 ≤20，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_w3:
            return False, "；".join(reasons_w3)
        return True, None

    is_happywan = "happywan" in t_low or "happy-wan" in t_low
    if is_happywan:
        reasons_hw: list[str] = []
        if draft_task_id:
            reasons_hw.append("HappyWan 不支持 Seedance 2.5 样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons_hw.append("HappyWan 不支持 Seedance 2.5 样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if raw_mode in ("edit", "extend"):
            reasons_hw.append("HappyWan 不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_hw.append(f"HappyWan 最高仅支持 1080p 分辨率，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_hw.append("HappyWan 仅支持 mp4 封装，不支持 mov 格式")
        if dur_val > 45:
            reasons_hw.append(f"HappyWan 最长仅支持 45 秒视频（当前 {dur_val} 秒）")
        if eff_img > 50 or eff_vid > 10 or eff_aud > 10 or (eff_img + eff_vid + eff_aud) > 70:
            reasons_hw.append(
                "参考素材超出 HappyWan 上限（最多 50 图 / 10 视 / 10 音、总计 ≤70，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_hw:
            return False, "；".join(reasons_hw)
        return True, None

    if "minimax-h3" in t_low or "hailuo-h3" in t_low or t_low in ("h3", "minimax:h3"):
        reasons_h3: list[str] = []
        if draft_task_id or is_draft:
            reasons_h3.append("海螺 MiniMax H3 不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_h3.append("海螺 MiniMax H3 不支持原生视频编辑或延长")
        if res_low == "4k":
            reasons_h3.append("海螺 MiniMax H3 最高支持 2K，不支持 4K")
        if out_fmt == "mov":
            reasons_h3.append("海螺 MiniMax H3 不支持 mov 封装")
        if dur_val > 15:
            reasons_h3.append(f"海螺 MiniMax H3 最长支持 15 秒视频（当前 {dur_val} 秒）")
        if eff_img > 4 or eff_vid > 1 or eff_aud > 1 or (eff_img + eff_vid + eff_aud) > 6:
            reasons_h3.append(
                "参考素材超出 海螺 MiniMax H3 上限（最多 4 图 / 1 视 / 1 音、总计 ≤6，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_h3:
            return False, "；".join(reasons_h3)
        return True, None

    if "hailuo-2.3" in t_low or "hailuo-2-3" in t_low or "hailuo2.3" in t_low or "hailuo23" in t_low:
        lbl_hl = "海螺 Hailuo 2.3 Fast" if "fast" in t_low else "海螺 Hailuo 2.3"
        reasons_hl: list[str] = []
        has_ff_hl = raw_mode not in ("reference", "edit", "extend") and bool(
            str(p.get("first_frame_url") or p.get("first_frame") or "").strip()
        )
        has_last_frame_hl = raw_mode not in ("reference", "edit", "extend") and bool(
            str(p.get("last_frame_url") or p.get("last_frame") or "").strip()
        )
        eff_imgs_hl = max(
            eff_img,
            (1 if has_ff_hl else 0) + (1 if has_last_frame_hl else 0),
        )
        if draft_task_id or is_draft:
            reasons_hl.append(f"{lbl_hl} 不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_hl.append(f"{lbl_hl} 不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_hl.append(f"{lbl_hl} 最高支持 1080p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_hl.append(f"{lbl_hl} 不支持 mov 封装")
        if dur_val > 10:
            reasons_hl.append(f"{lbl_hl} 最长支持 10 秒视频（当前 {dur_val} 秒）")
        if eff_vid > 0 or eff_aud > 0:
            reasons_hl.append(
                f"参考素材超出 {lbl_hl} 上限（不支持参考视频/音频，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if eff_imgs_hl > 1 or has_last_frame_hl:
            reasons_hl.append(
                "海螺 Hailuo 2.3 系列仅支持单张首帧图生视频，首尾帧或多参考图请切换至 MiniMax-H3"
            )
        elif "fast" in t_low and eff_imgs_hl == 0:
            reasons_hl.append(
                "海螺 Hailuo 2.3 Fast 仅支持首帧图生视频，无参考图纯文生视频请使用 Hailuo 2.3 标准版或 MiniMax-H3"
            )
        if reasons_hl:
            return False, "；".join(reasons_hl)
        return True, None

    if t_low.startswith("kling:") or "kling" in t_low:
        is_k45 = "4.5" in t_low or "4-5" in t_low or "kling45" in t_low
        is_komni = (not is_k45) and "omni" in t_low
        lbl_kl = (
            "可灵 Kling 4.5 Preview"
            if is_k45
            else ("可灵 Kling 3.0 Omni" if is_komni else "可灵 Kling 3.0")
        )
        max_k_dur = 45 if is_k45 else 15
        max_k_img = 7 if is_komni else 2
        max_k_vid = 1 if is_komni else 0
        max_k_tot = 8 if is_komni else 2
        reasons_kl: list[str] = []
        if draft_task_id or is_draft:
            reasons_kl.append(f"{lbl_kl} 不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_kl.append(f"{lbl_kl} 不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_kl.append(f"{lbl_kl} 最高支持 1080p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_kl.append(f"{lbl_kl} 不支持 mov 封装")
        if dur_val > max_k_dur:
            reasons_kl.append(f"{lbl_kl} 最长支持 {max_k_dur} 秒视频（当前 {dur_val} 秒）")
        if eff_img > max_k_img or eff_vid > max_k_vid or eff_aud > 0 or (eff_img + eff_vid) > max_k_tot:
            reasons_kl.append(
                f"参考素材超出 {lbl_kl} 上限（最多 {max_k_img} 图 / {max_k_vid} 视 / 0 音，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_kl:
            return False, "；".join(reasons_kl)
        return True, None

    if "seedance-2-6" in t_low or "seedance-2.6" in t_low or "seedance2.6" in t_low or "seedance26" in t_low:
        reasons_26: list[str] = []
        if draft_task_id:
            reasons_26.append("Seedance 2.6 不支持样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons_26.append("Seedance 2.6 不支持样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if dur_val > 30:
            reasons_26.append(f"Seedance 2.6 最长仅支持 30 秒视频（当前 {dur_val} 秒）")
        if eff_img > 30 or eff_vid > 10 or eff_aud > 10 or (eff_img + eff_vid + eff_aud) > 50:
            reasons_26.append(
                "参考素材超出 Seedance 2.6 上限（最多 30 图 / 10 视 / 10 音、总计 ≤50，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_26:
            return False, "；".join(reasons_26)
        return True, None

    is_2_0 = (
        "seedance-2-0" in t_low
        or "seedance-2.0" in t_low
        or "seedance2.0" in t_low
        or "seedance2-0" in t_low
    )
    if is_2_0:
        reasons: list[str] = []
        if draft_task_id:
            reasons.append("Seedance 2.0 不支持样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons.append("Seedance 2.0 不支持样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if out_fmt == "mov":
            reasons.append("Seedance 2.0 仅支持 mp4 封装，不支持 mov 格式")
        if dur_val > 15:
            reasons.append(f"Seedance 2.0 最长仅支持 15 秒视频（当前 {dur_val} 秒）")
        if ("fast" in t_low or "mini" in t_low) and res_low in ("1080p", "4k"):
            reasons.append(f"当前 Seedance 2.0 轻量版不支持 {res_low} 分辨率（最高 720p）")
        if eff_img > 9 or eff_vid > 3 or eff_aud > 3 or (eff_img + eff_vid + eff_aud) > 15:
            reasons.append(
                "参考素材超出 Seedance 2.0 上限（最多 9 图 / 3 视 / 3 音、总计 ≤15，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if eff_aud > 0 and eff_img == 0 and eff_vid == 0 and not has_param_frames:
            reasons.append(
                "Seedance 2.0 不支持纯音频参考（须至少包含 1 张参考图或 1 段参考视频），请保持 Seedance 2.5"
            )
        if reasons:
            return False, "；".join(reasons)
        return True, None

    is_2_5_flash = "flash" in t_low
    if is_2_5_flash:
        reasons_f: list[str] = []
        if draft_task_id:
            reasons_f.append("Seedance 2.5 Flash 不支持样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons_f.append("Seedance 2.5 Flash 不支持样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if dur_val > 30:
            reasons_f.append(f"Seedance 2.5 Flash 最长仅支持 30 秒视频（当前 {dur_val} 秒）")
        if res_low in ("1080p", "4k"):
            reasons_f.append(f"Seedance 2.5 Flash 仅支持 480p / 720p 分辨率，不支持 {res_low}")
        if eff_img > 10 or eff_vid > 5 or eff_aud > 5 or (eff_img + eff_vid + eff_aud) > 20:
            reasons_f.append(
                "参考素材超出 Seedance 2.5 Flash 上限（最多 10 图 / 5 视 / 5 音、总计 ≤20，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_f:
            return False, "；".join(reasons_f)
        return True, None

    reasons_25: list[str] = []
    if dur_val > 30:
        reasons_25.append(f"Seedance 2.5 旗舰版最长仅支持 30 秒视频（当前 {dur_val} 秒）")
    if eff_img > 30 or eff_vid > 10 or eff_aud > 10 or (eff_img + eff_vid + eff_aud) > 50:
        reasons_25.append(
            "参考素材超出 Seedance 2.5 旗舰版上限（最多 30 图 / 10 视 / 10 音、总计 ≤50，"
            f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
        )
    if reasons_25:
        return False, "；".join(reasons_25)
    return True, None


def can_downgrade_audio_model(
    target_model: str | None,
    *,
    ref_image_count: int = 0,
    ref_video_count: int = 0,
    ref_audio_count: int = 0,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate whether an audio task/node can safely switch/downgrade to `target_model`.

    Blocks downgrading Seed Audio 1.5 exclusive features (separate/dubbing, reference video,
    >3 reference audios, `speaker://`/`file://` URIs, and voice+image TI2A) to Seed Audio 1.0
    or DeepSeek TTS. Returns `(allowed, chinese_reason_or_None)`.
    """
    from app.providers.volcengine.audio import is_seed_audio_1_5_model

    p = dict(params) if isinstance(params, dict) else {}
    raw_t = str(target_model or "").strip()
    if not raw_t:
        return True, None
    norm_t, _ = normalize_node_model_spec("audio", raw_t)
    eff_t = (norm_t or raw_t).strip()
    if is_seed_audio_1_5_model(eff_t):
        return True, None

    target_label = format_node_model_label(eff_t) or eff_t
    reasons: list[str] = []

    raw_task = str(p.get("audio_task_type") or "").strip().lower()
    raw_purpose = str(p.get("purpose") or "").strip().lower()
    sep_tokens = ("separate", "split", "stem", "stems")
    dub_tokens = ("dubbing", "dub", "translate_dub")
    dub_cfg = p.get("dubbing_config")
    has_non_empty_dub_cfg = (
        (isinstance(dub_cfg, dict) and len(dub_cfg) > 0)
        or (isinstance(dub_cfg, str) and bool(dub_cfg.strip()))
        or (bool(dub_cfg) and not isinstance(dub_cfg, (dict, str)))
    )
    if raw_task in sep_tokens or raw_purpose in sep_tokens:
        reasons.append(f"{target_label} 不支持音频分轨（separate），请保持 Seed Audio 1.5")
    if (
        raw_task in dub_tokens
        or raw_purpose in dub_tokens
        or (has_non_empty_dub_cfg and raw_task != "generate")
    ):
        reasons.append(f"{target_label} 不支持视频翻配（dubbing），请保持 Seed Audio 1.5")

    p_vids = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_videos")),
                *_as_str_list(p.get("reference_video_url")),
            ]
        )
    )
    eff_vid = max(int(ref_video_count or 0), len(p_vids))
    if eff_vid > 0:
        reasons.append(f"{target_label} 不支持参考视频配音（TV2A/TAV2A），请保持 Seed Audio 1.5")

    p_auds = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_audios")),
                *_as_str_list(p.get("reference_audio_url")),
                *_as_str_list(p.get("reference_audio_urls")),
                *_as_str_list(p.get("voice_reference_audio_url")),
            ]
        )
    )
    eff_aud = max(int(ref_audio_count or 0), len(p_auds))
    eff_t_low = eff_t.lower().replace("_", "-")
    is_mm_speech = eff_t_low.startswith("minimax:speech-") or eff_t_low.startswith("speech-2.8")
    is_mm_music = eff_t_low.startswith("minimax:music-") or eff_t_low.startswith("music-3.0")
    is_target_vc = is_voice_clone_audio_model(eff_t)
    if is_mm_speech:
        if raw_purpose in ("music", "bgm", "sfx", "sound_effect"):
            reasons.append(f"{target_label} 仅支持人声配音（voice），不支持音乐/音效生成")
        if eff_aud > 0:
            reasons.append(f"{target_label} 不支持接入参考音频（声音复刻请选用 CosyVoice v3 / Qwen3-TTS）")
    elif is_mm_music:
        if raw_purpose in ("voice", "tts", "speech", "narration", "dialogue", "sfx", "sound_effect"):
            reasons.append(f"{target_label} 仅支持歌曲/配乐生成（music），不支持配音或拟音音效")
        if eff_aud > 0:
            reasons.append(f"{target_label} 不支持接入参考音频")
    elif is_target_vc:
        if raw_purpose in ("music", "bgm", "sfx", "sound_effect"):
            reasons.append(f"{target_label} 仅支持人声声音复刻（voice），不支持纯音乐/音效生成")
        if eff_aud > 1:
            reasons.append(
                f"{target_label} 每次仅支持 1 段参考音频（当前 {eff_aud} 段），请保留最清晰的 1 段人声"
            )
        elif eff_aud == 0:
            raw_vcl_vc = str(p.get("voice_clone_id") or "").strip()
            raw_spk_vc = str(p.get("speaker_id") or "").strip()
            raw_vid_vc = str(p.get("voice_id") or "").strip()
            any_vcl_vc = any(
                tok.lower().startswith("vcl_")
                for tok in (raw_vcl_vc, raw_vid_vc, raw_spk_vc)
                if tok
            )
            is_volc_icl_t = eff_t_low.startswith("volcengine:") or "icl" in eff_t_low
            if is_volc_icl_t:
                if "_vcl_db_compatible" in p and any_vcl_vc:
                    vcl_ok_icl = bool(p.get("_vcl_db_compatible"))
                else:
                    vcl_ok_icl = any_vcl_vc
                has_compat_vc_id = bool(
                    vcl_ok_icl
                    or any(
                        tok.startswith("S_")
                        for tok in (raw_spk_vc, raw_vid_vc, raw_vcl_vc)
                        if tok
                    )
                    or bool(p.get("_has_default_volc_icl_slot"))
                )
            else:
                is_qwen_vc_t = "qwen" in eff_t_low
                is_plus_vc_t = (not is_qwen_vc_t) and ("plus" in eff_t_low)
                if is_qwen_vc_t:
                    mismatch_ds_prefixes: tuple[str, ...] = ("cosyvoice-",)
                elif is_plus_vc_t:
                    mismatch_ds_prefixes = (
                        "qwen-tts-vc-",
                        "qwen3-tts-vc-",
                        "cosyvoice-v3-flash-",
                    )
                else:
                    mismatch_ds_prefixes = (
                        "qwen-tts-vc-",
                        "qwen3-tts-vc-",
                        "cosyvoice-v3-plus-",
                    )
                has_mismatch_ds = any(
                    tok.lower().startswith(mismatch_ds_prefixes)
                    for tok in (raw_vcl_vc, raw_vid_vc, raw_spk_vc)
                    if tok
                )
                if "_vcl_db_compatible" in p and any_vcl_vc and not bool(p.get("_vcl_db_compatible")):
                    has_compat_vc_id = not has_mismatch_ds and any(
                        tok.lower().startswith(("cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-"))
                        for tok in (raw_vid_vc, raw_spk_vc)
                        if tok
                    )
                else:
                    has_compat_vc_id = not has_mismatch_ds and (
                        (bool(raw_vcl_vc) and not raw_vcl_vc.startswith("S_"))
                        or any(
                            tok.lower().startswith(
                                ("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-")
                            )
                            for tok in (raw_vid_vc, raw_spk_vc)
                            if tok
                        )
                    )
            if not has_compat_vc_id:
                if is_volc_icl_t:
                    reasons.append(
                        f"{target_label} 需接入 1 段参考人声音频或绑定已注册的火山 S_ 复刻音色槽位（当前 0 段参考音频）"
                    )
                else:
                    reasons.append(
                        f"{target_label} 需接入 1 段参考人声音频或绑定兼容的百炼复刻音色 ID（当前 0 段参考音频）"
                    )
    elif eff_aud > 3:
        reasons.append(
            f"参考音频数量超出 {target_label} 上限（最多 3 段，当前 {eff_aud} 段），请保持 Seed Audio 1.5"
        )

    uri_candidates: list[str] = [
        *(str(p.get(k) or "").strip() for k in ("voice_id", "voice_type", "speaker", "voice")),
        *p_auds,
    ]
    if any(u.lower().startswith(("speaker://", "file://")) for u in uri_candidates if u):
        reasons.append(
            f"{target_label} 不支持 speaker:// 或 file:// 专属音色/资产引用，请保持 Seed Audio 1.5"
        )

    p_imgs = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_images")),
                *_as_str_list(p.get("reference_image_url")),
                *_as_str_list(p.get("image_url")),
            ]
        )
    )
    eff_img = max(int(ref_image_count or 0), len(p_imgs))
    if (is_target_vc or is_mm_speech or is_mm_music) and eff_img > 0:
        reasons.append(f"{target_label} 不支持参考图片输入")
    elif raw_purpose not in ("music", "sfx") and eff_img > 0:
        reasons.append(
            f"{target_label} 不支持看图配音（TI2A，voice + 参考图），请保持 Seed Audio 1.5 或将用途切为 music"
        )

    if reasons:
        return False, "；".join(reasons)
    return True, None


_IMAGE_CUSTOM_SIZE_RE = re.compile(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$")
_AUDIO_DURATION_MIN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:分钟|min(?:ute)?s?)", re.IGNORECASE)
_AUDIO_DURATION_SEC_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:秒钟?|s(?![a-z]))", re.IGNORECASE)
_IMAGE_CUTOUT_HINT_KEYWORDS = (
    "抠图",
    "透明抠图",
    "去背景",
    "去除背景",
    "透明底",
    "cutout",
    "remove background",
)
_SEEDREAM_5_0_MAX_PIXELS = 4_624_220


def _extract_audio_duration_hint_sec(params: dict[str, Any], text: str) -> float:
    dur_p = _extract_duration_int(params.get("duration"))
    if dur_p > 0:
        return float(dur_p)
    best = 0.0
    if text:
        for m in _AUDIO_DURATION_MIN_RE.finditer(text):
            try:
                best = max(best, float(m.group(1)) * 60.0)
            except ValueError:
                pass
        for m in _AUDIO_DURATION_SEC_RE.finditer(text):
            try:
                best = max(best, float(m.group(1)))
            except ValueError:
                pass
    return best


def can_downgrade_image_model(
    target_model: str | None,
    *,
    ref_image_count: int = 0,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate whether an image task/node can safely switch/downgrade to `target_model`.

    Blocks switching Seedream 5.5 exclusive capabilities (4K / >4,624,220 px, T2RGBA or multi-ref
    or single-image RGB cutout transparent background, 5.5 `layer_decomposition_options`) to
    Seedream 5.0 Pro/Flash, and blocks 5.0 Pro exclusive `optimize_prompt_options.mode='fast'`
    on non-5.0-Pro targets. Returns `(allowed, chinese_reason_or_None)`.
    """
    p = dict(params) if isinstance(params, dict) else {}
    raw_t = str(target_model or "").strip()
    if not raw_t:
        return True, None
    norm_t, _ = normalize_node_model_spec("image", raw_t)
    eff_t = (norm_t or raw_t).strip()
    t_low = eff_t.lower().replace("_", "-")
    target_label = format_node_model_label(eff_t) or eff_t

    is_qwen_img = "qwen-image" in t_low or "qwenimage" in t_low
    is_wan27_img = "wan2.7-image" in t_low or "wan-2.7-image" in t_low or "wan2-7-image" in t_low
    is_dashscope_img = is_qwen_img or is_wan27_img or t_low.startswith(("dashscope:", "bailian:"))
    is_5_5 = (not is_dashscope_img) and ("5-5" in t_low or "5.5" in t_low)
    is_5_0_pro = (not is_dashscope_img) and (not is_5_5) and ("5-0-pro" in t_low or "5.0-pro" in t_low)
    supports_4k = is_5_5 or is_wan27_img
    max_img_refs = 3 if is_qwen_img else (4 if is_wan27_img else 10)

    p_imgs = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_images")),
                *_as_str_list(p.get("reference_image_url")),
                *_as_str_list(p.get("image_url")),
            ]
        )
    )
    eff_img = max(int(ref_image_count or 0), len(p_imgs))

    reasons: list[str] = []
    if eff_img > max_img_refs:
        reasons.append(f"已接入 {eff_img} 张参考图，超出 {target_label} 上限（最多 {max_img_refs} 张）")

    if is_dashscope_img and _coerce_param_bool(p.get("layer_decomposition")):
        reasons.append(f"{target_label} 不支持图层拆分（仅火山 Seedream 系列支持）")

    if not supports_4k:
        for size_key in ("size", "resolution"):
            raw_sz = str(p.get(size_key) or "").strip()
            if not raw_sz:
                continue
            if "4K" in raw_sz.upper():
                reasons.append(
                    f"{target_label} 最高仅支持 2K 分辨率，不支持 4K，请选用 Seedream 5.5 或 Wan 2.7 Image Pro"
                )
                break
            m_wh = _IMAGE_CUSTOM_SIZE_RE.match(raw_sz)
            if m_wh:
                w_px, h_px = int(m_wh.group(1)), int(m_wh.group(2))
                if w_px * h_px > _SEEDREAM_5_0_MAX_PIXELS:
                    reasons.append(
                        f"{target_label} 总像素上限为 2K（≤4,624,220 像素），"
                        f"当前 {w_px}x{h_px} 超限，请保持 Seedream 5.5"
                    )
                    break

    if not is_5_5:
        bg_low = str(p.get("background") or "").strip().lower()
        is_transparent = _coerce_param_bool(p.get("transparent_bg")) or bg_low == "transparent"
        if is_transparent:
            if is_dashscope_img:
                reasons.append(f"{target_label} 不支持透明背景生成（仅火山 Seedream 5.5 支持）")
            elif eff_img != 1:
                reasons.append(
                    f"{target_label} 不支持文生透明底 RGBA 或多图透明抠图（仅 Seedream 5.5 支持），请保持 Seedream 5.5"
                )
            else:
                src_mime = str(p.get("source_mime_type") or p.get("mime_type") or "").strip().lower()
                studio_mode = str(p.get("studio_mode") or p.get("mode") or "").strip().lower()
                prompt_hint = str(p.get("prompt") or "").strip().lower()
                has_cutout_hint = (
                    _coerce_param_bool(p.get("cutout"))
                    or studio_mode == "cutout"
                    or any(k in prompt_hint for k in _IMAGE_CUTOUT_HINT_KEYWORDS)
                )
                is_confirmed_alpha_png = (
                    p.get("source_has_alpha") is True
                    and (not src_mime or src_mime == "image/png")
                    and not has_cutout_hint
                )
                if not is_confirmed_alpha_png:
                    reasons.append(
                        f"{target_label} 仅支持单张已带透明通道 PNG，不支持普通 RGB 抠图，请保持 Seedream 5.5"
                    )

        if (not is_dashscope_img) and _coerce_param_bool(p.get("layer_decomposition")):
            ld_opts = p.get("layer_decomposition_options")
            has_55_ld_opts = (
                (
                    isinstance(ld_opts, dict)
                    and (
                        ld_opts.get("max_images") is not None
                        or ld_opts.get("text_recognition") is not None
                    )
                )
                or p.get("max_images") is not None
                or p.get("text_recognition") is not None
            )
            if has_55_ld_opts:
                reasons.append(
                    f"{target_label} 不支持图层拆解高级选项"
                    "（max_images / text_recognition 仅 Seedream 5.5 支持），请保持 Seedream 5.5"
                )

    opt_prompt = p.get("optimize_prompt_options")
    opt_mode = (
        str(opt_prompt.get("mode") or "").strip().lower()
        if isinstance(opt_prompt, dict)
        else str(p.get("optimize_prompt_mode") or "").strip().lower()
    )
    if opt_mode == "fast" and not is_5_0_pro:
        reasons.append(
            f"{target_label} 不支持 optimize_prompt_options.mode='fast'（仅 Seedream 5.0 Pro 支持）"
        )

    if reasons:
        return False, "；".join(reasons)
    return True, None


def enforce_economy_tier_model_guard(
    modality: str,
    explicit_model: str | None,
    *,
    media_tier: str | None,
    user_text: str = "",
    params: dict[str, Any] | None = None,
    prompt: str = "",
    ref_image_count: int = 0,
    ref_video_count: int = 0,
    ref_audio_count: int = 0,
    has_image_refs: bool | None = None,
) -> tuple[str | None, bool]:
    """When user selected `media_tier == 'economy'`, downshift strictly within the same vendor
    unless the latest user turn explicitly named that flagship model or a hard capability requires it.

    Returns `(effective_model, was_downshifted)`.
    """
    if not explicit_model:
        return explicit_model, False
    mod = str(modality or "").strip().lower()
    if mod not in ("image", "video", "audio"):
        return explicit_model, False
    if normalize_media_tier(media_tier) != "economy":
        return explicit_model, False
    p = dict(params) if isinstance(params, dict) else {}
    norm_m, _ = normalize_node_model_spec(mod, explicit_model)
    eff_m = norm_m or explicit_model
    eff_low = eff_m.lower()
    u_turn = _extract_latest_turn_text(user_text).lower()

    if mod == "image":
        if eff_low.startswith("dashscope:"):
            return explicit_model, False
        if bool(p.get("layer_decomposition")) or "flash" in eff_low:
            return explicit_model, False
        if user_explicitly_named_flagship_model("image", user_text):
            return explicit_model, False
        ok_img_down, _ = can_downgrade_image_model(
            ECONOMY_NODE_MODELS["image"],
            ref_image_count=ref_image_count,
            params={**p, "prompt": prompt or str(p.get("prompt") or "")},
        )
        if not ok_img_down:
            return explicit_model, False
        return ECONOMY_NODE_MODELS["image"], True

    if mod == "video":
        if eff_low.startswith("dashscope:"):
            if "wan2.2-s2v" in eff_low or "wan-2.2-s2v" in eff_low:
                return explicit_model, False
            if "wan3.0-video-prime" in eff_low:
                if any(k in u_turn for k in ("prime", "优速")):
                    return explicit_model, False
                return "dashscope:wan3.0-video", True
            if "happywan-prime" in eff_low:
                if any(
                    k in u_turn
                    for k in (
                        "happywan-prime",
                        "happywan prime",
                        "happy-wan-prime",
                        "happywanprime",
                        "happywan优速",
                        "happywan 优速",
                        "优速版",
                        "prime",
                    )
                ):
                    return explicit_model, False
                return "dashscope:happywan", True
            return explicit_model, False

        if eff_low.startswith("kling:"):
            return explicit_model, False

        if eff_low.startswith("minimax:"):
            if "fast" in eff_low:
                return explicit_model, False
            if "minimax-h3" in eff_low and "h3" in u_turn:
                return explicit_model, False
            if ("hailuo-2.3" in u_turn or "hailuo 2.3" in u_turn) and "fast" not in u_turn:
                return explicit_model, False
            has_ff_p = bool(str(p.get("first_frame_url") or p.get("first_frame") or "").strip())
            has_lf_p = bool(str(p.get("last_frame_url") or p.get("last_frame") or "").strip())
            p_ref_imgs = p.get("reference_images")
            inferred_has_imgs = bool(
                ref_image_count > 0
                or has_ff_p
                or has_lf_p
                or (isinstance(p_ref_imgs, list) and len(p_ref_imgs) > 0)
            )
            if has_image_refs is False and not inferred_has_imgs:
                if "hailuo-2.3" in eff_low or "hailuo-2-3" in eff_low:
                    return explicit_model, False
                ok_mm_std, _ = can_downgrade_video_model(
                    "minimax:MiniMax-Hailuo-2.3",
                    ref_image_count=0,
                    ref_video_count=ref_video_count,
                    ref_audio_count=ref_audio_count,
                    params=p,
                )
                if not ok_mm_std:
                    return explicit_model, False
                return "minimax:MiniMax-Hailuo-2.3", True
            eff_mm_img_cnt = (
                ref_image_count
                if (ref_image_count > 0 or has_ff_p or has_lf_p)
                else 1
            )
            ok_mm_down, _ = can_downgrade_video_model(
                "minimax:MiniMax-Hailuo-2.3-Fast",
                ref_image_count=eff_mm_img_cnt,
                ref_video_count=ref_video_count,
                ref_audio_count=ref_audio_count,
                params=p,
            )
            if not ok_mm_down:
                return explicit_model, False
            return "minimax:MiniMax-Hailuo-2.3-Fast", True

        if "flash" in eff_low or user_explicitly_named_flagship_model("video", user_text):
            return explicit_model, False
        ok_down, _ = can_downgrade_video_model(
            ECONOMY_NODE_MODELS["video"],
            ref_image_count=ref_image_count,
            ref_video_count=ref_video_count,
            ref_audio_count=ref_audio_count,
            params=p,
        )
        if not ok_down:
            return explicit_model, False
        return ECONOMY_NODE_MODELS["video"], True

    # `mod == "audio"` — strict same-vendor economy downshift only
    if eff_low == "minimax:speech-2.8-hd":
        if "hd" in u_turn:
            return explicit_model, False
        return "minimax:speech-2.8-turbo", True
    if eff_low == "dashscope:cosyvoice-v3-plus":
        if "plus" in u_turn:
            return explicit_model, False
        return "dashscope:cosyvoice-v3-flash", True
    return explicit_model, False


def normalize_media_tier(raw_tier: Any) -> str:
    s = str(raw_tier or "").strip().lower()
    if s in ("economy", "flash", "fast", "lite", "save", "cheap", "省钱", "省钱优先"):
        return "economy"
    if s in ("quality", "flagship", "pro", "hd", "旗舰", "画质", "画质优先"):
        return "quality"
    return "auto"


_POSTER_TYPOGRAPHY_CUES: tuple[str, ...] = (
    "海报",
    "排版",
    "文字",
    "字体",
    "标题",
    "封面",
    "名片",
    "宣传单",
    "信息图",
    "菜单",
    "标语",
    "banner",
    "poster",
    "typography",
    "infographic",
    "logo",
)
_VOCAL_SONG_LYRICS_CUES: tuple[str, ...] = (
    "歌词",
    "[verse",
    "[chorus",
    "[主歌",
    "[副歌",
    "演唱",
    "人声歌曲",
    "唱一首",
    "主题曲",
    "片尾曲",
    "插曲",
)


def resolve_smart_default_node_model(
    modality: str,
    *,
    media_tier: str | None = "auto",
    user_text: str = "",
    title: str = "",
    prompt: str = "",
    params: dict[str, Any] | None = None,
    batch_modality_count: int = 1,
    batch_has_video: bool = False,
    has_inpaint_mask: bool = False,
    upstream_image_ref_count: int = 0,
    upstream_video_ref_count: int = 0,
    upstream_audio_ref_count: int = 0,
    has_multimodal_video_ref: bool = False,
    has_explicit_characters: bool = False,
    is_refining_existing_output: bool = False,
    remaining_budget_cny: float | None = None,
    dashscope_enabled: bool | None = None,
    dashscope_audio_enabled: bool | None = None,
    dashscope_key_enabled: bool = False,
    ark_enabled: bool | None = None,
    speech_enabled: bool | None = None,
    volcengine_icl_enabled: bool | None = None,
    minimax_enabled: bool = False,
    kling_enabled: bool = False,
    deepseek_enabled: bool | None = None,
) -> str:
    """Resolve the optimal default `<provider>:<model_id>` when a node has no user-pinned model."""
    from app.core.pricing import estimate_generation_cost_cny

    mod = str(modality or "").strip().lower()
    p = dict(params) if isinstance(params, dict) else {}
    u_low = _extract_latest_turn_text(user_text).lower()
    tier = normalize_media_tier(media_tier)
    eff_ds_key = bool(dashscope_key_enabled or dashscope_audio_enabled or dashscope_enabled)

    if mod == "text":
        if any(k in u_low for k in ("doubao-seed-evolving", "seed-evolving", "seed evolving")):
            return "volcengine:doubao-seed-evolving"
        if any(k in u_low for k in ("qwen3.8", "qwen 3.8", "omni-flash", "qwen-omni")):
            return "dashscope:qwen3.8-omni-flash"
        if any(k in u_low for k in ("minimax-m4", "minimax m4")):
            return "minimax:MiniMax-M4"
        if deepseek_enabled is False:
            if ark_enabled:
                return "volcengine:doubao-seed-2-1-pro-260915"
            if eff_ds_key:
                return "dashscope:qwen3.8-omni-flash"
            if minimax_enabled:
                return "minimax:MiniMax-M4"
        return DEFAULT_NODE_MODELS["text"]

    if mod == "audio":
        raw_purpose = str(p.get("purpose") or "").strip().lower()
        raw_task_a = str(p.get("audio_task_type") or "").strip().lower()
        purpose_a = raw_task_a or raw_purpose
        u_aud_10 = _NEGATED_AUDIO_1_0_RE.sub("", u_low)
        u_aud_15 = _NEGATED_AUDIO_1_5_RE.sub("", u_low)
        u_vc_clean = _NEGATED_VOICE_CLONE_MODEL_RE.sub("", u_low)

        ref_img_items = list(
            dict.fromkeys(
                [
                    *_as_str_list(p.get("reference_images")),
                    *_as_str_list(p.get("reference_image_url")),
                    *_as_str_list(p.get("image_url")),
                ]
            )
        )
        eff_img_ref_cnt = max(int(upstream_image_ref_count or 0), len(ref_img_items))

        ref_vid_items = list(
            dict.fromkeys(
                [
                    *_as_str_list(p.get("reference_videos")),
                    *_as_str_list(p.get("reference_video_url")),
                ]
            )
        )
        eff_vid_ref_cnt = max(int(upstream_video_ref_count or 0), len(ref_vid_items))

        ref_aud_items = list(
            dict.fromkeys(
                [
                    *_as_str_list(p.get("reference_audios")),
                    *_as_str_list(p.get("reference_audio_url")),
                    *_as_str_list(p.get("reference_audio_urls")),
                ]
            )
        )
        if ref_aud_items:
            param_aud_cnt = len(ref_aud_items)
        elif str(p.get("voice_reference_audio_url") or "").strip():
            param_aud_cnt = 1
        else:
            param_aud_cnt = 0
        eff_aud_ref_cnt = max(int(upstream_audio_ref_count or 0), param_aud_cnt)

        uri_candidates = [
            *(
                str(p.get(k) or "").strip()
                for k in (
                    "voice_id",
                    "speaker_id",
                    "voice_type",
                    "speaker",
                    "voice",
                    "voice_reference_audio_url",
                )
            ),
            *ref_aud_items,
        ]
        has_1_5_exclusive_uri = any(
            u.lower().startswith(("speaker://", "file://")) for u in uri_candidates if u
        )
        dub_cfg = p.get("dubbing_config")
        has_non_empty_dub_cfg = (
            (isinstance(dub_cfg, dict) and len(dub_cfg) > 0)
            or (isinstance(dub_cfg, str) and bool(dub_cfg.strip()))
            or (bool(dub_cfg) and not isinstance(dub_cfg, (dict, str)))
        )
        has_explicit_voice_purpose = (
            purpose_a in ("voice", "tts", "speech", "narration", "dialogue")
            or raw_purpose in ("voice", "tts", "speech", "narration", "dialogue")
        )

        node_requires_1_5 = (
            purpose_a in ("separate", "split", "stem", "stems", "dubbing", "dub", "translate_dub")
            or raw_purpose in ("separate", "split", "stem", "stems", "dubbing", "dub", "translate_dub")
            or has_multimodal_video_ref
            or eff_vid_ref_cnt > 0
            or eff_aud_ref_cnt > 3
            or has_1_5_exclusive_uri
            or (eff_img_ref_cnt > 0 and has_explicit_voice_purpose)
            or (has_non_empty_dub_cfg and raw_task_a != "generate")
        )
        if node_requires_1_5:
            return "volcengine:doubao-seed-audio-1-5-261128"

        has_quoted_dialogue = bool(_QUOTED_DIALOGUE_RE.search(prompt or ""))
        has_audio_ref = bool(
            ref_aud_items
            or p.get("reference_audio_url")
            or p.get("reference_audio_urls")
            or p.get("reference_audios")
            or str(p.get("voice_reference_audio_url") or "").strip()
            or str(p.get("voice_clone_id") or "").strip()
            or str(p.get("voice_id") or "").strip()
            or str(p.get("speaker_id") or "").strip()
            or str(p.get("voice_type") or "").strip()
            or str(p.get("speaker") or "").strip()
            or eff_aud_ref_cnt > 0
        )
        node_tp_low = f"{title or ''} {prompt or ''}".strip().lower()
        node_tp_dialogue_clean = _NEGATED_SPOKEN_DIALOGUE_RE.sub("", node_tp_low)
        has_lyrics_param = bool(str(p.get("lyrics") or "").strip())
        is_explicit_instrumental = _coerce_param_bool(p.get("is_instrumental"))
        has_vocal_song_cue = has_lyrics_param or (
            not is_explicit_instrumental
            and any(k in node_tp_low or k in u_low for k in _VOCAL_SONG_LYRICS_CUES)
            and not any(
                nk in node_tp_low
                for nk in ("纯音乐", "无人声", "无歌词", "纯伴奏", "instrumental")
            )
        )
        is_pure_bgm_or_sfx_node = (
            raw_purpose in ("music", "bgm", "sfx", "sound_effect")
            or (
                purpose_a in ("", "generate")
                and not has_audio_ref
                and not has_quoted_dialogue
                and bool(node_tp_low)
                and any(k in node_tp_low for k in _PURE_MUSIC_SFX_NODE_KEYWORDS)
                and not any(k in node_tp_dialogue_clean for k in _SPOKEN_DIALOGUE_CUES)
            )
        )

        node_dur_hint = _extract_audio_duration_hint_sec(p, f"{title or ''} {prompt or ''}")
        dur_hint_a = (
            node_dur_hint
            if node_dur_hint > 0
            else _extract_audio_duration_hint_sec(p, u_low)
        )
        if dur_hint_a > 120.0:
            if (
                ark_enabled is False
                and minimax_enabled
                and raw_purpose not in ("sfx", "sound_effect")
                and (
                    raw_purpose in ("music", "bgm")
                    or has_lyrics_param
                    or has_vocal_song_cue
                    or is_pure_bgm_or_sfx_node
                )
            ):
                return "minimax:music-3.0"
            return "volcengine:doubao-seed-audio-1-5-261128"

        explicit_1_0 = any(
            k in u_aud_10
            for k in (
                "seed-audio-1.0",
                "seed-audio-1-0",
                "seedaudio1.0",
                "seed audio 1.0",
                "音频1.0",
                "音频 1.0",
                "audio 1.0",
                "audio-1.0",
            )
        ) or bool(_EXPLICIT_BARE_AUDIO_1_0_RE.search(u_aud_10))
        explicit_1_5 = any(
            k in u_aud_15
            for k in (
                "seed-audio-1.5",
                "seed-audio-1-5",
                "seedaudio1.5",
                "seed audio 1.5",
                "音频1.5",
                "音频 1.5",
                "doubao-seed-audio-1-5",
                "doubao-seed-audio-1.5",
                "1-5-261128",
            )
        )

        if any(k in u_low for k in ("music-3.0", "music 3.0", "minimax music", "海螺音乐")):
            return "minimax:music-3.0"
        if any(k in u_low for k in ("speech-2.8-turbo", "speech 2.8 turbo")):
            return "minimax:speech-2.8-turbo"
        if any(k in u_low for k in ("speech-2.8", "speech 2.8", "minimax配音", "minimax tts")):
            return "minimax:speech-2.8-turbo" if tier == "economy" else "minimax:speech-2.8-hd"

        raw_vid_preset = str(p.get("voice_id") or "").strip()
        if get_voice_preset_provider(raw_vid_preset) == "minimax" and (
            minimax_enabled or (ark_enabled is not True and speech_enabled is not True)
        ):
            return "minimax:speech-2.8-turbo" if tier == "economy" else "minimax:speech-2.8-hd"

        if (
            minimax_enabled
            and ark_enabled is False
            and speech_enabled is False
            and (raw_purpose in ("music", "bgm") or has_lyrics_param)
            and has_vocal_song_cue
            and eff_img_ref_cnt == 0
            and eff_vid_ref_cnt == 0
            and eff_aud_ref_cnt == 0
            and not explicit_1_0
            and not explicit_1_5
        ):
            return "minimax:music-3.0"

        # When Speech Key is available (or unspecified) and user didn't pick 1.5, keep <=120s pure
        # BGM/SFX nodes on Seed Audio 1.0 for lower cost (or 1.5 when Ark-only without Speech Key).
        if is_pure_bgm_or_sfx_node and not (
            raw_purpose in ("music", "bgm", "sfx", "sound_effect") and has_quoted_dialogue
        ):
            if ark_enabled is False and speech_enabled is False:
                if minimax_enabled and raw_purpose not in ("sfx", "sound_effect"):
                    return "minimax:music-3.0"
            if (explicit_1_5 and not explicit_1_0) or (
                ark_enabled is True and speech_enabled is False and not explicit_1_0
            ):
                return "volcengine:doubao-seed-audio-1-5-261128"
            return "volcengine:seed-audio-1.0"

        raw_vid_tok = str(p.get("voice_id") or "").strip()
        raw_spk_tok = str(p.get("speaker_id") or "").strip()
        s_slot_prefixed = (
            str(p.get("speaker_id") or p.get("voice_id") or "").strip().startswith("S_")
            or raw_vid_tok.startswith("S_")
        )
        has_vc_binding = bool(
            str(p.get("voice_clone_id") or "").strip()
            or str(p.get("voice_id") or p.get("speaker_id") or "").strip().startswith(
                ("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_")
            )
            or raw_spk_tok.startswith(
                ("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_")
            )
        )

        _sep_dub_strict_kws = (
            "音频分轨",
            "人声分离",
            "分轨",
            "拆轨",
            "分离人声",
            "提取伴奏",
            "视频翻配",
            "多语种翻配",
            "翻配",
            "转英文配音",
            "视频翻译配音",
        )
        _has_turn_vc_kw = "cosyvoice" in u_vc_clean or any(
            k in u_vc_clean
            for k in (
                "qwen3-tts",
                "qwen-tts",
                "qwen3_tts",
                "qwen_tts",
                "qwen-vc",
                "seed-icl",
                "seed_icl",
                "icl 2.0",
                "icl-2.0",
                "icl2.0",
            )
        )
        if (
            purpose_a in ("", "generate")
            and raw_purpose in ("", "generate")
            and not has_explicit_voice_purpose
            and not has_vc_binding
            and not explicit_1_0
        ):
            node_targets_sep_or_dub = bool(node_tp_low) and (
                any(k in node_tp_low for k in _sep_dub_strict_kws)
                or ("视频配音" in node_tp_low and not has_quoted_dialogue)
            )
            user_targets_sep_or_dub = (not node_tp_low or not has_quoted_dialogue) and (
                (
                    any(k in u_low for k in _sep_dub_strict_kws)
                    and not (bool(node_tp_low) and _has_turn_vc_kw)
                )
                or ("视频配音" in u_low and not _has_turn_vc_kw and eff_aud_ref_cnt == 0)
            )
            if node_targets_sep_or_dub or user_targets_sep_or_dub:
                return "volcengine:doubao-seed-audio-1-5-261128"

        can_use_turn_vc_model = (
            (not is_pure_bgm_or_sfx_node)
            and eff_img_ref_cnt == 0
            and eff_vid_ref_cnt == 0
            and eff_aud_ref_cnt <= 1
        )
        if can_use_turn_vc_model:
            if "cosyvoice" in u_vc_clean:
                if "plus" in u_vc_clean:
                    return "dashscope:cosyvoice-v3-plus"
                return "dashscope:cosyvoice-v3-flash"

            if any(
                k in u_vc_clean
                for k in (
                    "qwen3-tts",
                    "qwen-tts",
                    "qwen3_tts",
                    "qwen_tts",
                    "qwen-vc",
                )
            ):
                return "dashscope:qwen3-tts-vc-realtime-2026-01-15"

            if any(
                k in u_vc_clean
                for k in (
                    "seed-icl",
                    "seed_icl",
                    "icl 2.0",
                    "icl-2.0",
                    "icl2.0",
                )
            ):
                return "volcengine:seed-icl-2.0"

        if explicit_1_0:
            return "volcengine:seed-audio-1.0"

        if explicit_1_5:
            return "volcengine:doubao-seed-audio-1-5-261128"

        is_single_ref_voice_clone = (
            (not is_pure_bgm_or_sfx_node)
            and purpose_a in ("", "generate", "voice", "tts", "speech", "narration", "dialogue")
            and eff_img_ref_cnt == 0
            and eff_vid_ref_cnt == 0
            and not has_multimodal_video_ref
            and ((eff_aud_ref_cnt == 1) or (eff_aud_ref_cnt == 0 and has_vc_binding))
        )
        if is_single_ref_voice_clone:
            negated_bailian = bool(_NEGATED_HAPPYWAN_RE.search(u_low)) or any(
                k in u_low
                for k in (
                    "不要cosyvoice",
                    "不用cosyvoice",
                    "别用cosyvoice",
                    "不要百炼",
                    "不用百炼",
                    "别用百炼",
                )
            )
            if (
                eff_ds_key
                and not negated_bailian
                and not s_slot_prefixed
            ):
                return "dashscope:cosyvoice-v3-flash"
            if volcengine_icl_enabled is True and (
                s_slot_prefixed or (not eff_ds_key) or negated_bailian
            ):
                return "volcengine:seed-icl-2.0"

        if ark_enabled is False and speech_enabled is False:
            if minimax_enabled:
                if raw_purpose in ("music", "bgm") or has_lyrics_param:
                    return "minimax:music-3.0"
                return "minimax:speech-2.8-turbo" if tier == "economy" else "minimax:speech-2.8-hd"
            if eff_ds_key and (eff_aud_ref_cnt >= 1 or has_vc_binding):
                return "dashscope:cosyvoice-v3-flash"
            if not deepseek_enabled and bool(dashscope_audio_enabled or dashscope_key_enabled):
                return "dashscope:cosyvoice-v3-flash"

        if ark_enabled is True and speech_enabled is False:
            return "volcengine:doubao-seed-audio-1-5-261128"

        return DEFAULT_NODE_MODELS["audio"]

    if mod not in ("image", "video"):
        return DEFAULT_NODE_MODELS.get(mod, DEFAULT_NODE_MODELS["image"])

    # Parse intent strictly against the latest user turn (never stale concatenated history!)
    u_clean = _NEGATED_ECONOMY_RE.sub("", u_low)
    u_hw_clean = _NEGATED_HAPPYWAN_RE.sub("", u_low)
    tp_low = f"{title or ''} {prompt or ''}".strip().lower()
    tp_clean = _NEGATED_ECONOMY_RE.sub("", tp_low)

    # Capability hard-requirement: layer decomposition requires Seedream 5.5
    if mod == "image" and bool(p.get("layer_decomposition")):
        return QUALITY_NODE_MODELS["image"]
    img_check_params = {**p, "prompt": prompt or str(p.get("prompt") or "")}
    if mod == "image":
        if any(k in u_hw_clean for k in ("qwen-image", "qwenimage", "千问生图")):
            return "dashscope:qwen-image-3.0-pro"
        if any(k in u_hw_clean for k in ("wan2.7", "wan 2.7", "wan-2.7", "万相2.7", "万相生图")):
            return "dashscope:wan2.7-image-pro"
        opt_prompt_cfg = p.get("optimize_prompt_options")
        opt_mode_val = (
            str(opt_prompt_cfg.get("mode") or "").strip().lower()
            if isinstance(opt_prompt_cfg, dict)
            else str(p.get("optimize_prompt_mode") or "").strip().lower()
        )
        if ark_enabled is not False and opt_mode_val == "fast":
            ok_50_pro, _ = can_downgrade_image_model(
                "volcengine:doubao-seedream-5-0-pro",
                ref_image_count=upstream_image_ref_count,
                params=img_check_params,
            )
            if ok_50_pro:
                return "volcengine:doubao-seedream-5-0-pro"
        if ark_enabled is False and eff_ds_key:
            p_img_refs = list(
                dict.fromkeys(
                    [
                        *_as_str_list(p.get("reference_images")),
                        *_as_str_list(p.get("reference_image_url")),
                        *_as_str_list(p.get("image_url")),
                    ]
                )
            )
            eff_ds_img_cnt = max(int(upstream_image_ref_count or 0), len(p_img_refs))
            ds_size_up = str(p.get("size") or p.get("resolution") or "2K").strip().upper()
            ds_seq_opt = p.get("sequential_image_generation_options")
            ds_seq_cnt = (
                _safe_int(ds_seq_opt.get("max_images"), 1)
                if isinstance(ds_seq_opt, dict)
                else _safe_int(p.get("sequential_count"), 1)
            )
            is_ds_4k = "4K" in ds_size_up or (
                bool(_IMAGE_CUSTOM_SIZE_RE.match(ds_size_up))
                and (
                    int(_IMAGE_CUSTOM_SIZE_RE.match(ds_size_up).group(1))  # type: ignore[union-attr]
                    * int(_IMAGE_CUSTOM_SIZE_RE.match(ds_size_up).group(2))  # type: ignore[union-attr]
                )
                > _SEEDREAM_5_0_MAX_PIXELS
            )
            if is_ds_4k or eff_ds_img_cnt > 3 or ds_seq_cnt > 1:
                return "dashscope:wan2.7-image-pro"
            if any(k in tp_low or k in u_low for k in _POSTER_TYPOGRAPHY_CUES) or tier == "quality":
                return "dashscope:qwen-image-3.0-pro"
            return "dashscope:wan2.7-image-pro"

    is_video_draft_task = mod == "video" and (
        _coerce_param_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
        or bool(str(p.get("draft_task_id") or "").strip())
    )
    if mod == "video":
        dur_val = _extract_duration_int(p.get("duration"))
        vmode_for_route = str(
            p.get("omni_reference_task_type") or p.get("video_mode") or ""
        ).strip().lower()
        p_v_imgs = p.get("reference_images")
        p_v_vids = p.get("reference_videos")
        p_v_auds = p.get("reference_audios")
        has_ff_route = bool(str(p.get("first_frame_url") or p.get("first_frame") or "").strip())
        has_lf_route = bool(str(p.get("last_frame_url") or p.get("last_frame") or "").strip())
        eff_v_img_cnt = max(
            int(upstream_image_ref_count or 0),
            len(p_v_imgs) if isinstance(p_v_imgs, list) else (1 if has_ff_route else 0),
        )
        eff_v_vid_cnt = max(
            int(upstream_video_ref_count or 0),
            len(p_v_vids) if isinstance(p_v_vids, list) else 0,
        )
        eff_v_aud_cnt = max(
            int(upstream_audio_ref_count or 0),
            len(p_v_auds) if isinstance(p_v_auds, list) else 0,
        )

        if any(k in u_hw_clean for k in ("wan2.2-s2v", "wan-2.2-s2v", "wan 2.2", "数字人口型")) or (
            re.search(r"(?<![a-z0-9])s2v(?![a-z0-9])", u_hw_clean) is not None
        ):
            return "dashscope:wan2.2-s2v"
        if any(
            k in u_hw_clean
            for k in ("wan3.0-video-prime", "wan3.0-prime", "wan 3.0 prime", "万相3.0优速", "万相 3.0 优速")
        ):
            return "dashscope:wan3.0-video-prime"
        if any(k in u_hw_clean for k in ("wan3.0", "wan 3.0", "wan-3.0", "万相3.0", "万相 3.0")):
            return "dashscope:wan3.0-video"
        if any(
            k in u_hw_clean
            for k in (
                "happywan-prime",
                "happywan prime",
                "happy-wan-prime",
                "happywanprime",
                "happywan优速",
                "happywan 优速",
                "百炼优速",
            )
        ):
            return "dashscope:happywan-prime"
        if any(k in u_hw_clean for k in ("happywan", "happy-wan", "阿里云百炼", "百炼")):
            return "dashscope:happywan"
        if any(k in u_low for k in ("kling-4.5", "kling 4.5", "kling4.5", "可灵4.5", "可灵 4.5")):
            return "kling:kling-4.5-preview"
        if any(k in u_low for k in ("kling-v3-omni", "kling omni", "kling 3.0 omni", "可灵omni", "可灵 omni")):
            return "kling:kling-v3-omni"
        if any(k in u_low for k in ("kling", "可灵")):
            if eff_v_vid_cnt > 0 or eff_v_img_cnt > 2:
                return "kling:kling-v3-omni"
            return "kling:kling-v3"
        if any(k in u_low for k in ("minimax-h3", "minimax h3", "hailuo-h3", "海螺h3", "海螺 h3")):
            return "minimax:MiniMax-H3"
        if any(k in u_low for k in ("hailuo-2.3-fast", "hailuo 2.3 fast", "海螺fast")):
            return "minimax:MiniMax-Hailuo-2.3-Fast"
        if any(k in u_low for k in ("hailuo", "海螺", "minimax")):
            if (
                (tier == "quality" and "2.3" not in u_low and "2-3" not in u_low)
                or eff_v_vid_cnt > 0
                or eff_v_aud_cnt > 0
                or eff_v_img_cnt > 1
                or has_lf_route
                or dur_val > 10
            ):
                return "minimax:MiniMax-H3"
            if tier == "economy" and (eff_v_img_cnt >= 1 or has_ff_route):
                return "minimax:MiniMax-Hailuo-2.3-Fast"
            return "minimax:MiniMax-Hailuo-2.3"
        if any(k in u_low for k in ("seedance 2.6", "seedance-2.6", "seedance2.6", "doubao-seedance-2-6")):
            return "volcengine:doubao-seedance-2-6-261215"
        if any(k in u_low for k in ("seedance 2.5", "seedance-2.5", "seedance2.5", "doubao-seedance-2-5")):
            if "flash" not in u_low:
                return AUTO_FLAGSHIP_VIDEO_MODEL
        if any(k in u_low for k in ("seedance 2.0", "seedance-2.0", "seedance2.0", "doubao-seedance-2-0")):
            return "volcengine:doubao-seedance-2-0"

        if dashscope_enabled is True:
            negated_hw = bool(_NEGATED_HAPPYWAN_RE.search(u_low))
            if not negated_hw and dur_val > 30 and not (kling_enabled and ark_enabled is False):
                return "dashscope:happywan"

        # Partial-BYOK Cascade when Volcengine Ark is NOT configured (`ark_enabled is False`)
        if ark_enabled is False:
            negated_hw = bool(_NEGATED_HAPPYWAN_RE.search(u_low))
            if (
                eff_ds_key
                and not negated_hw
                and eff_v_vid_cnt == 0
                and eff_v_img_cnt == 1
                and eff_v_aud_cnt == 1
                and not has_lf_route
                and vmode_for_route not in ("edit", "extend")
                and (dur_val <= 20)
            ):
                return "dashscope:wan2.2-s2v"
            if dashscope_enabled is True and not negated_hw:
                if vmode_for_route in ("edit", "extend") and dur_val <= 30:
                    return (
                        "dashscope:wan3.0-video-prime"
                        if tier == "quality"
                        else "dashscope:wan3.0-video"
                    )
                return "dashscope:happywan-prime" if tier == "quality" else "dashscope:happywan"
            elif eff_ds_key and not negated_hw and dur_val <= 30:
                return (
                    "dashscope:wan3.0-video-prime"
                    if tier == "quality"
                    else "dashscope:wan3.0-video"
                )
            if kling_enabled:
                if (
                    dur_val > 15
                    and eff_v_vid_cnt == 0
                    and (
                        eff_v_img_cnt <= 1
                        or (
                            eff_v_img_cnt == 2
                            and (vmode_for_route == "first_last" or has_ff_route or has_lf_route)
                        )
                    )
                ):
                    return "kling:kling-4.5-preview"
                if (
                    eff_v_vid_cnt > 0
                    or eff_v_img_cnt > 2
                    or (
                        eff_v_img_cnt >= 2
                        and vmode_for_route != "first_last"
                        and not (has_ff_route or has_lf_route)
                    )
                ):
                    return "kling:kling-v3-omni"
                return "kling:kling-v3"
            if minimax_enabled:
                if (
                    tier == "quality"
                    or eff_v_vid_cnt > 0
                    or eff_v_aud_cnt > 0
                    or eff_v_img_cnt > 1
                    or has_lf_route
                    or dur_val > 10
                ):
                    return "minimax:MiniMax-H3"
                if tier == "economy" and (eff_v_img_cnt >= 1 or has_ff_route):
                    return "minimax:MiniMax-Hailuo-2.3-Fast"
                return "minimax:MiniMax-Hailuo-2.3"
            if eff_ds_key and not negated_hw:
                return (
                    "dashscope:wan3.0-video-prime"
                    if tier == "quality"
                    else "dashscope:wan3.0-video"
                )

    flash_allowed = True
    if mod == "image":
        flash_allowed, _ = can_downgrade_image_model(
            ECONOMY_NODE_MODELS["image"],
            ref_image_count=upstream_image_ref_count,
            params=img_check_params,
        )
    elif mod == "video":
        flash_allowed, _ = can_downgrade_video_model(
            ECONOMY_NODE_MODELS["video"],
            ref_image_count=upstream_image_ref_count,
            ref_video_count=upstream_video_ref_count,
            ref_audio_count=upstream_audio_ref_count,
            params=p,
        )

    quality_target = (
        AUTO_FLAGSHIP_VIDEO_MODEL
        if (mod == "video" and is_video_draft_task)
        else QUALITY_NODE_MODELS[mod]
    )

    # Explicit user prompt intent on the latest turn overrides ambient tier preference
    if u_low:
        negated_flash = any(neg in u_low for neg in ("不要flash", "不用flash", "非flash", "别用flash"))
        if not negated_flash and any(k in u_clean for k in _USER_ECONOMY_KEYWORDS):
            if flash_allowed:
                return ECONOMY_NODE_MODELS[mod]
            return AUTO_FLAGSHIP_VIDEO_MODEL if mod == "video" else QUALITY_NODE_MODELS[mod]
        if any(k in u_low for k in _USER_QUALITY_KEYWORDS) or (
            ("精修" in u_low or "高清" in u_low) and "草稿" not in u_clean
        ):
            return quality_target

    if tier == "economy":
        if flash_allowed:
            return ECONOMY_NODE_MODELS[mod]
        return AUTO_FLAGSHIP_VIDEO_MODEL if mod == "video" else QUALITY_NODE_MODELS[mod]
    if tier == "quality":
        return quality_target

    # --- `tier == "auto"` (Stage-Aware Smart Tiering; keeps Seedance 2.5 / 2.5 Flash draft workflow) ---
    auto_flagship = AUTO_FLAGSHIP_VIDEO_MODEL if mod == "video" else QUALITY_NODE_MODELS["image"]
    chosen: str
    if mod == "image":
        size_up = str(p.get("size") or p.get("resolution") or "2K").strip().upper()
        bg_low = str(p.get("background") or "").strip().lower()
        seq_opt = p.get("sequential_image_generation_options")
        seq_cnt = (
            _safe_int(seq_opt.get("max_images"), 1)
            if isinstance(seq_opt, dict)
            else _safe_int(p.get("sequential_count"), 1)
        )
        if (
            not flash_allowed
            or _coerce_param_bool(p.get("transparent_bg"))
            or "4K" in size_up
            or bg_low == "transparent"
            or has_inpaint_mask
            or upstream_image_ref_count >= 2
            or has_explicit_characters
            or is_refining_existing_output
            or any(k in tp_low for k in _ANCHOR_ASSET_KEYWORDS)
        ):
            chosen = QUALITY_NODE_MODELS["image"]
        elif (
            batch_modality_count >= 3
            or (batch_modality_count >= 2 and batch_has_video)
            or seq_cnt >= 3
            or "1K" in size_up
            or any(k in tp_clean for k in _CANDIDATE_EXPLORATION_KEYWORDS)
        ):
            chosen = ECONOMY_NODE_MODELS["image"]
        else:
            chosen = QUALITY_NODE_MODELS["image"]
    else:
        # `mod == "video"`
        res_low = str(p.get("resolution") or "720p").strip().lower()
        vmode_low = str(p.get("video_mode") or "").strip().lower()
        if is_video_draft_task or not flash_allowed:
            chosen = AUTO_FLAGSHIP_VIDEO_MODEL
        elif res_low == "480p":
            chosen = ECONOMY_NODE_MODELS["video"]
        else:
            ref_imgs_p = p.get("reference_images")
            ref_vids_p = p.get("reference_videos")
            ref_auds_p = p.get("reference_audios")
            has_rich_omni_ref = (
                has_multimodal_video_ref
                or vmode_low in ("edit", "extend")
                or (vmode_low != "first_last" and upstream_image_ref_count >= 2)
                or (isinstance(ref_imgs_p, list) and len(ref_imgs_p) >= 2)
                or (isinstance(ref_vids_p, list) and len(ref_vids_p) > 0)
                or (isinstance(ref_auds_p, list) and len(ref_auds_p) > 0)
            )
            if (
                has_rich_omni_ref
                or res_low in ("1080p", "4k")
                or (has_explicit_characters and vmode_low != "first_last")
                or any(k in tp_low or k in u_low for k in _VIDEO_AUDIO_SYNC_KEYWORDS)
                or (is_refining_existing_output and batch_modality_count == 1)
            ):
                chosen = AUTO_FLAGSHIP_VIDEO_MODEL
            else:
                # Batch storyboard clips or first-pass motion trials default to Seedance 2.5 Flash
                chosen = ECONOMY_NODE_MODELS["video"]

    # Budget-aware graceful downshift in `auto` mode: if budget cannot afford Flagship but can afford Flash
    if (
        remaining_budget_cny is not None
        and chosen == auto_flagship
        and flash_allowed
    ):
        flagship_cost, _ = estimate_generation_cost_cny(mod, auto_flagship, p)
        flash_cost, _ = estimate_generation_cost_cny(mod, ECONOMY_NODE_MODELS[mod], p)
        if remaining_budget_cny + 1e-6 < flagship_cost and remaining_budget_cny + 1e-6 >= flash_cost:
            return ECONOMY_NODE_MODELS[mod]

    return chosen


def resolve_audio_smart_default_with_cards(
    *,
    media_tier: str | None = "auto",
    user_text: str = "",
    title: str = "",
    prompt: str = "",
    params: dict[str, Any] | None = None,
    batch_modality_count: int = 1,
    batch_has_video: bool = False,
    has_inpaint_mask: bool = False,
    upstream_image_ref_count: int = 0,
    upstream_video_ref_count: int = 0,
    upstream_audio_ref_count: int = 0,
    has_multimodal_video_ref: bool = False,
    has_explicit_characters: bool = False,
    is_refining_existing_output: bool = False,
    remaining_budget_cny: float | None = None,
    dashscope_enabled: bool | None = None,
    dashscope_audio_enabled: bool | None = None,
    dashscope_key_enabled: bool = False,
    ark_enabled: bool | None = None,
    speech_enabled: bool | None = None,
    volcengine_icl_enabled: bool | None = None,
    minimax_enabled: bool = False,
    kling_enabled: bool = False,
    deepseek_enabled: bool | None = None,
    character_cards: list[dict[str, Any]] | None = None,
    explicit_character_ids: list[str] | None = None,
) -> str:
    """Resolve smart default audio model including 0-ref Character-Card voice-clone / multi-speaker routing."""
    from app.agents.character_cards import match_character_cards_in_prompt
    from app.providers.volcengine.audio import is_seed_audio_1_5_model

    p = dict(params) if isinstance(params, dict) else {}
    raw_purpose = str(p.get("purpose") or "").strip().lower()
    raw_task_a = str(p.get("audio_task_type") or "").strip().lower()
    purpose_a = raw_task_a or raw_purpose
    non_voice_p = (
        "music",
        "sfx",
        "bgm",
        "sound_effect",
        "separate",
        "split",
        "stem",
        "stems",
        "dubbing",
        "dub",
        "translate_dub",
    )

    ref_img_items = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_images")),
                *_as_str_list(p.get("reference_image_url")),
                *_as_str_list(p.get("image_url")),
            ]
        )
    )
    eff_img_cnt = max(int(upstream_image_ref_count or 0), len(ref_img_items))
    ref_vid_items = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_videos")),
                *_as_str_list(p.get("reference_video_url")),
            ]
        )
    )
    eff_vid_cnt = max(int(upstream_video_ref_count or 0), len(ref_vid_items))
    ref_aud_items = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_audios")),
                *_as_str_list(p.get("reference_audio_url")),
                *_as_str_list(p.get("reference_audio_urls")),
            ]
        )
    )
    param_aud_cnt = (
        len(ref_aud_items)
        if ref_aud_items
        else (1 if str(p.get("voice_reference_audio_url") or "").strip() else 0)
    )
    eff_aud_cnt = max(int(upstream_audio_ref_count or 0), param_aud_cnt)

    node_tp_low = f"{title or ''} {prompt or ''}".strip().lower()
    node_tp_dialogue_clean = _NEGATED_SPOKEN_DIALOGUE_RE.sub("", node_tp_low)
    has_quoted_dialogue = bool(_QUOTED_DIALOGUE_RE.search(prompt or ""))
    is_pure_bgm_or_sfx = raw_purpose in ("music", "sfx", "bgm", "sound_effect") or (
        purpose_a in ("", "generate")
        and eff_aud_cnt == 0
        and not has_quoted_dialogue
        and bool(node_tp_low)
        and any(k in node_tp_low for k in _PURE_MUSIC_SFX_NODE_KEYWORDS)
        and not any(k in node_tp_dialogue_clean for k in _SPOKEN_DIALOGUE_CUES)
    )

    eff_params_for_routing = p
    eff_aud_cnt_for_routing = upstream_audio_ref_count
    eff_icl_enabled = volcengine_icl_enabled

    if (
        character_cards
        and raw_purpose not in non_voice_p
        and raw_task_a not in non_voice_p
        and not is_pure_bgm_or_sfx
        and eff_img_cnt == 0
        and eff_vid_cnt == 0
        and eff_aud_cnt == 0
        and not has_multimodal_video_ref
        and not str(p.get("voice_clone_id") or "").strip()
        and not str(p.get("speaker_id") or "").strip()
    ):
        matched_cards = match_character_cards_in_prompt(
            prompt or "",
            character_cards,
            explicit_ids=explicit_character_ids or None,
            order_by_appearance=True,
        )
        seen_card_keys: set[str] = set()
        voice_bound_cards: list[dict[str, Any]] = []
        vc_bound_cards: list[dict[str, Any]] = []
        for mc in matched_cards:
            if not isinstance(mc, dict):
                continue
            cid_k = str(mc.get("id") or "").strip()
            cname_k = str(mc.get("name") or "").strip().lstrip("@").strip().lower()
            dedup_k = cid_k or cname_k
            if not dedup_k or dedup_k in seen_card_keys:
                continue
            seen_card_keys.add(dedup_k)

            c_vcl = str(mc.get("voice_clone_id") or "").strip()
            c_vref = str(mc.get("voice_reference_audio_url") or "").strip()
            c_vms = str(mc.get("voice_model_spec") or "").strip()
            c_vid = str(mc.get("voice_id") or "").strip()
            has_vc = bool(
                c_vcl
                or c_vref
                or c_vid.startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_"))
            )
            norm_vms_chk, vms_chk_err = (
                normalize_node_model_spec("audio", c_vms) if c_vms else (None, None)
            )
            has_mm_preset = bool(
                (
                    norm_vms_chk
                    and vms_chk_err is None
                    and norm_vms_chk.startswith("minimax:speech-")
                )
                or get_voice_preset_provider(c_vid) == "minimax"
            )
            has_any_v = bool(has_vc or has_mm_preset or (c_vid and c_vid.lower() != "auto"))
            if has_any_v:
                voice_bound_cards.append(mc)
            if has_vc:
                vc_bound_cards.append(mc)

        raw_param_vid = str(
            p.get("voice_id") or p.get("voice_type") or p.get("speaker") or p.get("voice") or ""
        ).strip()
        has_param_vid = bool(raw_param_vid and raw_param_vid.lower() != "auto")

        u_low = _extract_latest_turn_text(user_text).lower()
        u_aud_10 = _NEGATED_AUDIO_1_0_RE.sub("", u_low)
        u_aud_15 = _NEGATED_AUDIO_1_5_RE.sub("", u_low)
        u_vc_clean = _NEGATED_VOICE_CLONE_MODEL_RE.sub("", u_low)
        explicit_1_0 = any(
            k in u_aud_10
            for k in (
                "seed-audio-1.0",
                "seed-audio-1-0",
                "seedaudio1.0",
                "seed audio 1.0",
                "音频1.0",
                "音频 1.0",
                "audio 1.0",
                "audio-1.0",
            )
        ) or bool(_EXPLICIT_BARE_AUDIO_1_0_RE.search(u_aud_10))
        explicit_1_5 = any(
            k in u_aud_15
            for k in (
                "seed-audio-1.5",
                "seed-audio-1-5",
                "seedaudio1.5",
                "seed audio 1.5",
                "音频1.5",
                "音频 1.5",
                "doubao-seed-audio-1-5",
                "doubao-seed-audio-1.5",
                "1-5-261128",
            )
        )
        explicit_turn_vc = "cosyvoice" in u_vc_clean or any(
            k in u_vc_clean
            for k in (
                "qwen3-tts",
                "qwen-tts",
                "qwen3_tts",
                "qwen_tts",
                "qwen-vc",
                "seed-icl",
                "seed_icl",
                "icl 2.0",
                "icl-2.0",
                "icl2.0",
            )
        )

        if len(voice_bound_cards) >= 2 and not has_param_vid:
            eff_aud_cnt_for_routing = max(2, len(voice_bound_cards))
            if ark_enabled is True and not (explicit_1_0 and eff_aud_cnt_for_routing <= 3):
                return "volcengine:doubao-seed-audio-1-5-261128"
        elif len(voice_bound_cards) == 1 and len(vc_bound_cards) == 1:
            card = vc_bound_cards[0]
            c_vcl = str(card.get("voice_clone_id") or "").strip()
            c_vref = str(card.get("voice_reference_audio_url") or "").strip()
            c_vid = str(card.get("voice_id") or "").strip()
            c_vms_raw = str(card.get("voice_model_spec") or "").strip()
            allowed_vids = {v for v in (c_vid, c_vcl) if v}
            if not has_param_vid or raw_param_vid in allowed_vids:
                norm_c_vms, c_vms_err = (
                    normalize_node_model_spec("audio", c_vms_raw) if c_vms_raw else (None, None)
                )
                node_dur_hint = _extract_audio_duration_hint_sec(p, f"{title or ''} {prompt or ''}")
                dur_hint_a = (
                    node_dur_hint
                    if node_dur_hint > 0
                    else _extract_audio_duration_hint_sec(p, u_low)
                )
                negated_bailian = bool(_NEGATED_HAPPYWAN_RE.search(u_low)) or any(
                    k in u_low
                    for k in (
                        "不要cosyvoice",
                        "不用cosyvoice",
                        "别用cosyvoice",
                        "不要百炼",
                        "不用百炼",
                        "别用百炼",
                    )
                )
                card_has_s_slot = (
                    c_vid.startswith("S_")
                    or c_vcl.startswith("S_")
                    or (
                        c_vcl.lower().startswith("vcl_")
                        and (not norm_c_vms or norm_c_vms == "volcengine:seed-icl-2.0")
                    )
                )
                card_icl_ok = bool(
                    volcengine_icl_enabled is True
                    or (speech_enabled is True and card_has_s_slot)
                )
                if norm_c_vms and c_vms_err is None:
                    eff_ds_audio_ok = bool(
                        dashscope_audio_enabled or dashscope_key_enabled or dashscope_enabled
                    )
                    vms_provider_ok = (
                        (
                            norm_c_vms.startswith("dashscope:")
                            and eff_ds_audio_ok
                            and not negated_bailian
                        )
                        or (norm_c_vms == "volcengine:seed-icl-2.0" and card_icl_ok)
                        or (is_seed_audio_1_5_model(norm_c_vms) and ark_enabled is True)
                        or (norm_c_vms.startswith("minimax:speech-") and minimax_enabled)
                    )
                    if (
                        vms_provider_ok
                        and dur_hint_a <= 120.0
                        and not explicit_1_0
                        and not explicit_1_5
                        and not explicit_turn_vc
                    ):
                        return norm_c_vms

                params_copy = dict(p)
                if c_vcl:
                    params_copy.setdefault("voice_clone_id", c_vcl)
                if c_vref:
                    params_copy.setdefault("voice_reference_audio_url", c_vref)
                if c_vid.startswith("S_") or c_vcl.startswith("S_"):
                    s_slot_val = c_vid if c_vid.startswith("S_") else c_vcl
                    params_copy.setdefault("speaker_id", s_slot_val)
                    params_copy.setdefault("voice_id", s_slot_val)
                elif c_vid.startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-")):
                    params_copy.setdefault("voice_id", c_vid)
                eff_params_for_routing = params_copy
                if card_icl_ok and eff_icl_enabled is not True:
                    eff_icl_enabled = True
        elif len(voice_bound_cards) == 1 and len(vc_bound_cards) == 0:
            card_p = voice_bound_cards[0]
            cp_vid = str(card_p.get("voice_id") or "").strip()
            cp_vms_raw = str(card_p.get("voice_model_spec") or "").strip()
            norm_cp_vms, cp_vms_err = (
                normalize_node_model_spec("audio", cp_vms_raw) if cp_vms_raw else (None, None)
            )
            is_cp_minimax = bool(
                (
                    norm_cp_vms
                    and cp_vms_err is None
                    and norm_cp_vms.startswith("minimax:speech-")
                )
                or get_voice_preset_provider(cp_vid) == "minimax"
            )
            if (
                is_cp_minimax
                and minimax_enabled
                and (not has_param_vid or raw_param_vid == cp_vid)
                and not explicit_1_0
                and not explicit_1_5
                and not explicit_turn_vc
            ):
                if norm_cp_vms and cp_vms_err is None and norm_cp_vms.startswith("minimax:speech-"):
                    if normalize_media_tier(media_tier) == "economy" and "hd" in norm_cp_vms:
                        return "minimax:speech-2.8-turbo"
                    return norm_cp_vms
                return (
                    "minimax:speech-2.8-turbo"
                    if normalize_media_tier(media_tier) == "economy"
                    else "minimax:speech-2.8-hd"
                )

    return resolve_smart_default_node_model(
        "audio",
        media_tier=media_tier,
        user_text=user_text,
        title=title,
        prompt=prompt,
        params=eff_params_for_routing,
        batch_modality_count=batch_modality_count,
        batch_has_video=batch_has_video,
        has_inpaint_mask=has_inpaint_mask,
        upstream_image_ref_count=upstream_image_ref_count,
        upstream_video_ref_count=upstream_video_ref_count,
        upstream_audio_ref_count=eff_aud_cnt_for_routing,
        has_multimodal_video_ref=has_multimodal_video_ref,
        has_explicit_characters=has_explicit_characters,
        is_refining_existing_output=is_refining_existing_output,
        remaining_budget_cny=remaining_budget_cny,
        dashscope_enabled=dashscope_enabled,
        dashscope_audio_enabled=dashscope_audio_enabled,
        dashscope_key_enabled=dashscope_key_enabled,
        ark_enabled=ark_enabled,
        speech_enabled=speech_enabled,
        volcengine_icl_enabled=eff_icl_enabled,
        minimax_enabled=minimax_enabled,
        kling_enabled=kling_enabled,
        deepseek_enabled=deepseek_enabled,
    )

_ALL_MODEL_LABELS: dict[str, str] = {
    spec: label
    for items in NODE_MODEL_CATALOG.values()
    for spec, label in items
}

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


def is_voice_clone_audio_model(
    model_spec_or_provider: Any,
    model_id: str | None = None,
) -> bool:
    """Return True if the audio model/provider pair is a dedicated professional voice-cloning engine.

    Accepts either a single canonical/shorthand spec (`"dashscope:qwen3-tts-vc-realtime-2026-01-15"`,
    `"volcengine:seed-icl-2.0"`, `"cosyvoice-v3-flash"`) or `(provider_or_name, model_id)`.
    """
    from app.providers.dashscope.audio import is_dashscope_voice_clone_model
    from app.providers.volcengine.audio import is_seed_icl_2_0_model

    if model_id is not None:
        prov_name = (
            str(getattr(model_spec_or_provider, "provider_name", model_spec_or_provider) or "")
            .strip()
            .lower()
        )
        mid = str(model_id or "").strip()
        if not mid:
            return False
        spec = f"{prov_name}:{mid}" if (prov_name and ":" not in mid) else mid
        return is_dashscope_voice_clone_model(spec) or is_seed_icl_2_0_model(spec)

    spec = str(model_spec_or_provider or "").strip()
    if not spec:
        return False
    return is_dashscope_voice_clone_model(spec) or is_seed_icl_2_0_model(spec)


def vcl_row_matches_target_audio_model(row: Any, target_model_spec: str | None) -> bool:
    """Return True if a `UserVoiceClone` row can serve `target_model_spec` directly or via `source_audio_url`."""
    if row is None:
        return False
    raw_t = str(target_model_spec or "").strip()
    if not raw_t:
        return False
    norm_t, _ = normalize_node_model_spec("audio", raw_t)
    eff_t = (norm_t or raw_t).strip()
    if not is_voice_clone_audio_model(eff_t):
        return False
    if bool(str(getattr(row, "source_audio_url", "") or "").strip()):
        return True
    if not bool(str(getattr(row, "vendor_voice_id", "") or "").strip()):
        return False
    row_prov = str(getattr(row, "provider", "") or "").strip().lower()
    row_tm = str(getattr(row, "target_model", "") or "").strip().lower().replace("_", "-")
    eff_low = eff_t.lower().replace("_", "-")
    if eff_low.startswith("volcengine:") or "icl" in eff_low:
        return row_prov == "volcengine"
    if row_prov != "dashscope":
        return False
    if "qwen" in eff_low:
        return "qwen" in row_tm
    if "plus" in eff_low:
        return "plus" in row_tm
    return "cosyvoice" in row_tm and "plus" not in row_tm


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
                f"模型 '{raw_s}' 属于 {other_mod} 模态，不能用于 {mod} 节点；"
                f"{mod} 节点可选模型为: {opts_str}"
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


def resolve_seed_audio_1_5_task(
    model_spec: Any,
    params: dict[str, Any] | None = None,
) -> str | None:
    """Return effective Seed Audio 1.5 task (`'generate' | 'separate' | 'dubbing'`) or `None` for non-1.5."""
    from app.providers.volcengine.audio import is_seed_audio_1_5_model

    raw_m = str(model_spec or "").strip()
    norm_m, _ = normalize_node_model_spec("audio", raw_m) if raw_m else (None, None)
    if not is_seed_audio_1_5_model(norm_m or raw_m):
        return None
    p = params if isinstance(params, dict) else {}
    raw_task = str(p.get("audio_task_type") or "").strip().lower()
    if raw_task in ("separate", "split", "stem", "stems"):
        return "separate"
    if raw_task in ("dubbing", "dub", "translate_dub"):
        return "dubbing"
    if raw_task in ("generate", "tts", "voice", "music", "sfx"):
        return "generate"
    raw_purpose = str(p.get("purpose") or "").strip().lower()
    if raw_purpose in ("separate", "split", "stem", "stems"):
        return "separate"
    if raw_purpose in ("dubbing", "dub", "translate_dub"):
        return "dubbing"
    return "generate"


def _as_str_list(val: Any) -> list[str]:
    """Normalize scalar string or iterable to a clean `list[str]` (never iterating string chars!)."""
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance((val), (list, tuple, set)):
        out: list[str] = []
        for item in val:
            if item is None:
                continue
            s = str(item).strip()
            if s:
                out.append(s)
        return out
    s = str(val).strip()
    return [s] if s else []


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 1) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        m = re.search(r"-?\d+", val)
        if m:
            try:
                return int(m.group(0))
            except (ValueError, TypeError):
                return default
    return default


def _parse_iso_utc_ts(raw: str | datetime | None) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, datetime):
        return (raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)).timestamp()
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)).timestamp()
    except ValueError:
        return 0.0


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    import app.agents.canvas_ops as _ops_facade

    try:
        await _ops_facade.publish_canvas_event(canvas_id, event)
    except Exception:
        pass


def _safe_opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


def serialize_node_for_sse(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": _safe_float(n.position_x, 0.0),
        "position_y": _safe_float(n.position_y, 0.0),
        "width": _safe_opt_float(n.width),
        "height": _safe_opt_float(n.height),
        "config": dict(n.config or {}),
        "output": strip_timeline_snapshots(dict(n.output or {})),
        "summary": n.summary or "",
        "version": _safe_int(n.version, 1),
    }


def serialize_edge_for_sse(e: CanvasEdge) -> dict[str, Any]:
    created_at_val = getattr(e, "created_at", None)
    return {
        "id": e.id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
        "created_at": created_at_val.isoformat() if created_at_val is not None else None,
    }


def _node_snapshot(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "canvas_id": n.canvas_id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": _safe_float(n.position_x, 0.0),
        "position_y": _safe_float(n.position_y, 0.0),
        "width": _safe_opt_float(n.width),
        "height": _safe_opt_float(n.height),
        "config": dict(n.config or {}),
        "output": dict(n.output or {}),
        "summary": n.summary or "",
        "version": _safe_int(n.version, 1),
        "updated_at": n.updated_at.isoformat() if n.updated_at else "",
    }


def _edge_snapshot(e: CanvasEdge) -> dict[str, Any]:
    return {
        "id": e.id,
        "canvas_id": e.canvas_id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
    }


def _node_has_content(n: CanvasNode) -> bool:
    if is_group_node(n):
        return False
    out = dict(n.output or {})
    if str(out.get("url") or "").strip():
        return True
    if str(out.get("text") or "").strip():
        return True
    if list(out.get("versions") or []):
        return True
    return False


async def _check_node_writable(
    node: CanvasNode,
    deps: AgentDeps,
) -> str | None:
    """Return error reason if node cannot be mutated right now, else None."""
    import app.agents.canvas_ops as _ops_facade

    cfg = dict(node.config or {})
    if cfg.get("locked"):
        return (
            f"节点「{node.title or node.id}」已锁定，拒绝修改"
            "（Agent 无权解锁，严禁在 suggest_replies 中提议解锁该节点；"
            "请提示用户自行在节点右键菜单解锁，或新建派生节点修改）"
        )
    if node.id in deps.active_node_ids:
        return f"节点「{node.title or node.id}」正由用户拖拽或编辑中，暂不可修改"
    if node.status in ("generating", "queued") or await _ops_facade.is_node_locked(node.id):
        return f"节点「{node.title or node.id}」正在生成中，请等待生成结束后再修改"
    return None


def _is_asset_authorized(
    asset: Asset,
    *,
    canvas: Canvas,
    requester_user_id: str | None,
    asset_canvas: Canvas | None = None,
    authorized_canvas_ids: set[str] | None = None,
    accessible_team_ids: set[str] | None = None,
) -> bool:
    meta = dict(asset.meta or {})
    if meta.get("deleted_from_library"):
        return False
    if asset.canvas_id and asset.canvas_id == canvas.id:
        return True
    if asset.canvas_id and authorized_canvas_ids and asset.canvas_id in authorized_canvas_ids:
        return True
    owner = meta.get("user_id")
    if requester_user_id and owner == requester_user_id:
        # Match `is_asset_owner`: if `asset.canvas_id` points to a different existing canvas,
        # require current access to `asset_canvas` (prevents revoked team members from pulling
        # team-canvas assets onto a personal canvas).
        if asset.canvas_id and asset_canvas is not None:
            if asset_canvas.space_type == "team":
                if asset_canvas.team_id:
                    if accessible_team_ids is not None:
                        return str(asset_canvas.team_id) in accessible_team_ids
                    return bool(
                        canvas.space_type == "team"
                        and canvas.team_id
                        and str(canvas.team_id) == str(asset_canvas.team_id)
                    )
                return asset_canvas.user_id == requester_user_id
            return asset_canvas.user_id == requester_user_id
        return True
    if (
        asset_canvas is not None
        and canvas.folder_id
        and asset_canvas.folder_id == canvas.folder_id
        and asset_canvas.space_type == canvas.space_type
        and asset_canvas.team_id == canvas.team_id
    ):
        if canvas.space_type == "team":
            if not canvas.team_id:
                return False
            if accessible_team_ids is not None and str(canvas.team_id) not in accessible_team_ids:
                return False
        return True
    if (
        canvas.space_type == "team"
        and bool(canvas.team_id)
        and meta.get("space_type") == "team"
        and bool(meta.get("saved"))
    ):
        if accessible_team_ids is not None and str(canvas.team_id) not in accessible_team_ids:
            return False
        eff_tid = str(meta.get("team_id") or "").strip() or (
            str(asset_canvas.team_id).strip()
            if (
                asset_canvas is not None
                and asset_canvas.space_type == "team"
                and asset_canvas.team_id
            )
            else ""
        )
        return bool(eff_tid) and str(eff_tid) == str(canvas.team_id)
    return False


def _is_template_authorized(
    tpl: WorkflowTemplate,
    *,
    canvas: Canvas,
    requester_user_id: str | None,
    accessible_team_ids: set[str] | None = None,
) -> bool:
    if tpl.space_type == "public":
        return True
    if tpl.space_type == "personal":
        return bool(requester_user_id and tpl.user_id == requester_user_id)
    if tpl.space_type == "team":
        tpl_tid = str((tpl.graph_data or {}).get("team_id") or "").strip()
        if tpl_tid:
            if accessible_team_ids is not None:
                return tpl_tid in accessible_team_ids
            return bool(canvas.space_type == "team" and canvas.team_id and canvas.team_id == tpl_tid)
        if requester_user_id and tpl.user_id == requester_user_id:
            return True
        return bool(
            canvas.space_type == "team"
            and not canvas.team_id
            and canvas.user_id
            and tpl.user_id == canvas.user_id
        )
    return bool(requester_user_id and tpl.user_id == requester_user_id)
