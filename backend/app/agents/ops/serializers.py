"""Node/edge SSE serializers, snapshot builders, and canvas op write/authorization guards."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from app.agents.aliases import is_group_node
from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate

MODALITY_BADGES: dict[str, dict[str, str]] = {
    "text": {"name": "Agent", "role_label": "文案分镜", "color": "#F59E0B"},
    "image": {"name": "Agent", "role_label": "视觉图像", "color": "#EF4444"},
    "video": {"name": "Agent", "role_label": "动态影像", "color": "#10B981"},
    "audio": {"name": "Agent", "role_label": "声音设计", "color": "#8B5CF6"},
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
    ),
    "video": (
        ("volcengine:doubao-seedance-2-5-260628", "Seedance 2.5"),
        ("volcengine:doubao-seedance-2-5-flash", "Seedance 2.5 Flash"),
        ("volcengine:doubao-seedance-2-0", "Seedance 2.0"),
    ),
    "audio": (
        ("volcengine:seed-audio-1.0", "Seed Audio 1.0"),
        ("deepseek:deepseek-tts", "DeepSeek TTS"),
    ),
    "text": (
        ("deepseek:deepseek-flash", "DeepSeek V4 Flash"),
        ("deepseek:deepseek-v4-pro", "DeepSeek V4 Pro"),
        ("volcengine:doubao-seed-2-1-pro-260915", "Doubao Seed 2.1 Pro"),
        ("volcengine:doubao-seed-2-1-lite-260915", "Doubao Seed 2.1 Lite"),
        ("volcengine:deepseek-v3-1", "DeepSeek V3.1"),
    ),
}

DEFAULT_NODE_MODELS: dict[str, str] = {
    mod: items[0][0] for mod, items in NODE_MODEL_CATALOG.items()
}

MEDIA_QUALITY_TIERS = ("auto", "economy", "quality")

ECONOMY_NODE_MODELS: dict[str, str] = {
    "image": "volcengine:doubao-seedream-5-0-flash",
    "video": "volcengine:doubao-seedance-2-5-flash",
    "audio": "volcengine:seed-audio-1.0",
    "text": "deepseek:deepseek-flash",
}

QUALITY_NODE_MODELS: dict[str, str] = {
    "image": "volcengine:doubao-seedream-5-5-261028",
    "video": "volcengine:doubao-seedance-2-5-260628",
    "audio": "volcengine:seed-audio-1.0",
    "text": "deepseek:deepseek-flash",
}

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
            )
        )
    if mod == "video":
        return any(
            k in u_turn
            for k in (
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
            )
        )
    return False


def enforce_economy_tier_model_guard(
    modality: str,
    explicit_model: str | None,
    *,
    media_tier: str | None,
    user_text: str = "",
    params: dict[str, Any] | None = None,
) -> tuple[str | None, bool]:
    """When user explicitly selected `media_tier == 'economy'`, ignore LLM flagship model overrides
    unless the latest user turn explicitly named that flagship model (or a hard capability requires it).

    Returns `(effective_model, was_downshifted)`.
    """
    if not explicit_model:
        return explicit_model, False
    mod = str(modality or "").strip().lower()
    if mod not in ("image", "video"):
        return explicit_model, False
    if normalize_media_tier(media_tier) != "economy":
        return explicit_model, False
    p = dict(params) if isinstance(params, dict) else {}
    if mod == "image" and bool(p.get("layer_decomposition")):
        return explicit_model, False
    if "flash" in explicit_model.lower():
        return explicit_model, False
    if user_explicitly_named_flagship_model(mod, user_text):
        return explicit_model, False
    return ECONOMY_NODE_MODELS[mod], True


def normalize_media_tier(raw_tier: Any) -> str:
    s = str(raw_tier or "").strip().lower()
    if s in ("economy", "flash", "fast", "lite", "save", "cheap", "省钱", "省钱优先"):
        return "economy"
    if s in ("quality", "flagship", "pro", "hd", "旗舰", "画质", "画质优先"):
        return "quality"
    return "auto"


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
    has_multimodal_video_ref: bool = False,
    has_explicit_characters: bool = False,
    is_refining_existing_output: bool = False,
    remaining_budget_cny: float | None = None,
) -> str:
    """Resolve the optimal default `<provider>:<model_id>` when a node has no user-pinned model."""
    from app.core.pricing import estimate_generation_cost_cny

    mod = str(modality or "").strip().lower()
    if mod not in ("image", "video"):
        return DEFAULT_NODE_MODELS.get(mod, DEFAULT_NODE_MODELS["image"])

    p = dict(params) if isinstance(params, dict) else {}
    tier = normalize_media_tier(media_tier)
    # Parse intent strictly against the latest user turn (never stale concatenated history!)
    u_low = _extract_latest_turn_text(user_text).lower()
    u_clean = _NEGATED_ECONOMY_RE.sub("", u_low)
    tp_low = f"{title or ''} {prompt or ''}".strip().lower()
    tp_clean = _NEGATED_ECONOMY_RE.sub("", tp_low)

    # Capability hard-requirement: layer decomposition requires Seedream 5.5
    if mod == "image" and bool(p.get("layer_decomposition")):
        return QUALITY_NODE_MODELS["image"]

    # Explicit user prompt intent on the latest turn overrides ambient tier preference
    if u_low:
        negated_flash = any(neg in u_low for neg in ("不要flash", "不用flash", "非flash", "别用flash"))
        if not negated_flash and any(k in u_clean for k in _USER_ECONOMY_KEYWORDS):
            return ECONOMY_NODE_MODELS[mod]
        if any(k in u_low for k in _USER_QUALITY_KEYWORDS) or (
            ("精修" in u_low or "高清" in u_low) and "草稿" not in u_clean
        ):
            return QUALITY_NODE_MODELS[mod]

    if tier == "economy":
        return ECONOMY_NODE_MODELS[mod]
    if tier == "quality":
        return QUALITY_NODE_MODELS[mod]

    # --- `tier == "auto"` (Stage-Aware Smart Tiering) ---
    chosen: str
    if mod == "image":
        size_up = str(p.get("size") or p.get("resolution") or "2K").strip().upper()
        bg_low = str(p.get("background") or "").strip().lower()
        seq_opt = p.get("sequential_image_generation_options")
        seq_cnt = (
            int(seq_opt.get("max_images") or 1)
            if isinstance(seq_opt, dict)
            else int(p.get("sequential_count") or 1)
        )
        if (
            "4K" in size_up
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
        is_draft = bool(p.get("is_draft")) or res_low == "480p"
        if is_draft:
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
                or res_low == "1080p"
                or (has_explicit_characters and vmode_low != "first_last")
                or any(k in tp_low or k in u_low for k in _VIDEO_AUDIO_SYNC_KEYWORDS)
                or (is_refining_existing_output and batch_modality_count == 1)
            ):
                chosen = QUALITY_NODE_MODELS["video"]
            else:
                # Batch storyboard clips or first-pass motion trials default to Seedance 2.5 Flash
                chosen = ECONOMY_NODE_MODELS["video"]

    # Budget-aware graceful downshift in `auto` mode: if budget cannot afford Flagship but can afford Flash
    if remaining_budget_cny is not None and chosen == QUALITY_NODE_MODELS[mod]:
        flagship_cost, _ = estimate_generation_cost_cny(mod, QUALITY_NODE_MODELS[mod], p)
        flash_cost, _ = estimate_generation_cost_cny(mod, ECONOMY_NODE_MODELS[mod], p)
        if remaining_budget_cny + 1e-6 < flagship_cost and remaining_budget_cny + 1e-6 >= flash_cost:
            return ECONOMY_NODE_MODELS[mod]

    return chosen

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
        "pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream-pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream5.0pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream-5.0-pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream-5-0-pro": "volcengine:doubao-seedream-5-0-pro",
        "doubao-seedream-5.0-pro": "volcengine:doubao-seedream-5-0-pro",
        "seedream": "volcengine:doubao-seedream-5-5-261028",
        "seedream5.5": "volcengine:doubao-seedream-5-5-261028",
        "seedream-5.5": "volcengine:doubao-seedream-5-5-261028",
        "seedream-5-5": "volcengine:doubao-seedream-5-5-261028",
        "doubao-seedream-5-5": "volcengine:doubao-seedream-5-5-261028",
        "doubao-seedream-5.5": "volcengine:doubao-seedream-5-5-261028",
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
        "pro": "volcengine:doubao-seedance-2-5-260628",
        "seedance": "volcengine:doubao-seedance-2-5-260628",
        "seedance2.5": "volcengine:doubao-seedance-2-5-260628",
        "seedance-2.5": "volcengine:doubao-seedance-2-5-260628",
        "seedance-2-5": "volcengine:doubao-seedance-2-5-260628",
        "doubao-seedance-2-5": "volcengine:doubao-seedance-2-5-260628",
        "doubao-seedance-2.5": "volcengine:doubao-seedance-2-5-260628",
        "seedance2.0": "volcengine:doubao-seedance-2-0",
        "seedance-2.0": "volcengine:doubao-seedance-2-0",
        "seedance-2-0": "volcengine:doubao-seedance-2-0",
        "doubao-seedance-2.0": "volcengine:doubao-seedance-2-0",
    },
    "audio": {
        "flash": "volcengine:seed-audio-1.0",
        "seed-audio": "volcengine:seed-audio-1.0",
        "seedaudio1.0": "volcengine:seed-audio-1.0",
        "seed-audio-1": "volcengine:seed-audio-1.0",
        "deepseek-tts": "deepseek:deepseek-tts",
        "tts": "volcengine:seed-audio-1.0",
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
    },
}

_ALLOWED_PROVIDER_PREFIXES_BY_MODALITY: dict[str, set[str]] = {
    "image": {"volcengine"},
    "video": {"volcengine"},
    "audio": {"volcengine", "deepseek"},
    "text": {"deepseek", "volcengine", "openai"},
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
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        m = re.search(r"-?\d+", val)
        if m:
            return int(m.group(0))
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


def serialize_node_for_sse(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": float(n.position_x),
        "position_y": float(n.position_y),
        "width": float(n.width) if n.width is not None else None,
        "height": float(n.height) if n.height is not None else None,
        "config": dict(n.config or {}),
        "output": dict(n.output or {}),
        "summary": n.summary or "",
        "version": int(n.version or 1),
    }


def serialize_edge_for_sse(e: CanvasEdge) -> dict[str, Any]:
    return {
        "id": e.id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
    }


def _node_snapshot(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "canvas_id": n.canvas_id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": float(n.position_x),
        "position_y": float(n.position_y),
        "width": float(n.width) if n.width is not None else None,
        "height": float(n.height) if n.height is not None else None,
        "config": dict(n.config or {}),
        "output": dict(n.output or {}),
        "summary": n.summary or "",
        "version": int(n.version or 1),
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
        return f"节点「{node.title or node.id}」已锁定，拒绝修改（如需修改请提示用户在节点菜单中解锁）"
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
    owner = meta.get("user_id")
    if requester_user_id and owner == requester_user_id:
        return True
    if asset.canvas_id and asset.canvas_id == canvas.id:
        return True
    if asset.canvas_id and authorized_canvas_ids and asset.canvas_id in authorized_canvas_ids:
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
        eff_tid = (
            str(asset_canvas.team_id).strip()
            if (asset_canvas is not None and asset_canvas.team_id)
            else str(meta.get("team_id") or "").strip()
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
