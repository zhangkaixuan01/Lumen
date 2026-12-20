"""Strong-typed schemas and 5-gate quality linter for Director, Art & Omnimedia Knowledge Cards."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.agents.character_cards import ALLOWED_PRODUCTION_BIBLE_RATIOS

StyleKind = Literal["style", "format"]

StyleCategory = Literal[
    "media_format",
    "cinema_auteur",
    "film_genre",
    "animation_acg",
    "short_drama_social",
    "commercial_tvc",
    "fine_art_editorial",
]

STYLE_CATEGORIES: tuple[StyleCategory, ...] = (
    "media_format",
    "cinema_auteur",
    "film_genre",
    "animation_acg",
    "short_drama_social",
    "commercial_tvc",
    "fine_art_editorial",
)

STYLE_CATEGORY_LABELS: dict[StyleCategory, str] = {
    "media_format": "剧作体裁与展示媒介",
    "cinema_auteur": "电影作者大师",
    "film_genre": "电影类型与纪实",
    "animation_acg": "动漫番剧与潮玩",
    "short_drama_social": "微短剧影调与社媒",
    "commercial_tvc": "商业广告光学",
    "fine_art_editorial": "美术史与摄影插画",
}

_CATEGORY_ALIAS_MAP: dict[str, StyleCategory] = {
    "media_format": "media_format",
    "media_formats": "media_format",
    "format": "media_format",
    "formats": "media_format",
    "media": "media_format",
    "showcase": "media_format",
    "媒介": "media_format",
    "体裁": "media_format",
    "展示媒介": "media_format",
    "海报": "media_format",
    "宣传片": "media_format",
    "cinema_auteur": "cinema_auteur",
    "cinema_auteurs": "cinema_auteur",
    "auteur": "cinema_auteur",
    "director": "cinema_auteur",
    "大师": "cinema_auteur",
    "导演": "cinema_auteur",
    "film_genre": "film_genre",
    "film_genres": "film_genre",
    "film_genres_doc": "film_genre",
    "genre": "film_genre",
    "cinema": "film_genre",
    "电影": "film_genre",
    "纪实": "film_genre",
    "animation_acg": "animation_acg",
    "animation": "animation_acg",
    "anime": "animation_acg",
    "acg": "animation_acg",
    "动漫": "animation_acg",
    "动画": "animation_acg",
    "番剧": "animation_acg",
    "漫剧": "animation_acg",
    "short_drama_social": "short_drama_social",
    "short_drama": "short_drama_social",
    "micro_drama": "short_drama_social",
    "social": "short_drama_social",
    "短剧": "short_drama_social",
    "微短剧": "short_drama_social",
    "社媒": "short_drama_social",
    "commercial_tvc": "commercial_tvc",
    "commercial": "commercial_tvc",
    "tvc": "commercial_tvc",
    "ad": "commercial_tvc",
    "商业": "commercial_tvc",
    "广告": "commercial_tvc",
    "fine_art_editorial": "fine_art_editorial",
    "fine_art": "fine_art_editorial",
    "art": "fine_art_editorial",
    "editorial": "fine_art_editorial",
    "艺术": "fine_art_editorial",
    "美术": "fine_art_editorial",
    "插画": "fine_art_editorial",
}

OFFICIAL_STYLE_ID_RE = re.compile(r"^(?!stl_)[a-z0-9_]{3,48}$")
CUSTOM_STYLE_ID_RE = re.compile(r"^stl_[A-Za-z0-9_-]{4,56}$")
ANY_STYLE_ID_RE = re.compile(r"^(?:(?!stl_)[a-z0-9_]{3,48}|stl_[A-Za-z0-9_-]{4,56})$")

VALID_RECOMMENDED_IMAGE_MODELS: frozenset[str] = frozenset(
    {
        "volcengine:doubao-seedream-5-5-261028",
        "volcengine:doubao-seedream-5-0-pro",
        "volcengine:doubao-seedream-5-0-flash",
        "dashscope:qwen-image-3.0-pro",
        "dashscope:wan2.7-image-pro",
    }
)

VALID_RECOMMENDED_VIDEO_MODELS: frozenset[str] = frozenset(
    {
        "volcengine:doubao-seedance-2-6-261215",
        "volcengine:doubao-seedance-2-5-260628",
        "volcengine:doubao-seedance-2-5-flash",
        "volcengine:doubao-seedance-2-0",
        "dashscope:wan3.0-video",
        "dashscope:wan3.0-video-prime",
        "dashscope:wan2.2-s2v",
        "dashscope:happywan",
        "dashscope:happywan-prime",
        "kling:kling-v3",
        "kling:kling-v3-omni",
        "kling:kling-4.5-preview",
        "minimax:MiniMax-H3",
        "minimax:MiniMax-Hailuo-2.3",
        "minimax:MiniMax-Hailuo-2.3-Fast",
    }
)

VALID_RECOMMENDED_AUDIO_MODELS: frozenset[str] = frozenset(
    {
        "volcengine:doubao-seed-audio-1-5-261128",
        "volcengine:seed-audio-1.0",
        "volcengine:seed-icl-2.0",
        "dashscope:cosyvoice-v3-flash",
        "dashscope:cosyvoice-v3-plus",
        "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "minimax:speech-2.8-hd",
        "minimax:speech-2.8-turbo",
        "minimax:music-3.0",
        "deepseek:deepseek-tts",
    }
)

ALL_VALID_RECOMMENDED_MODELS: frozenset[str] = (
    VALID_RECOMMENDED_IMAGE_MODELS
    | VALID_RECOMMENDED_VIDEO_MODELS
    | VALID_RECOMMENDED_AUDIO_MODELS
)

BANNED_FLUFF_TERMS: tuple[str, ...] = (
    "氛围感拉满",
    "高级感拉满",
    "大片感拉满",
    "大片感",
    "电影感拉满",
    "电影感十足",
    "极致绝美",
    "史诗级震撼",
    "视觉盛宴",
    "美轮美奂",
    "神级画质",
    "大师级杰作",
    "masterpiece",
    "best quality",
    "8k uhd",
    "trending on artstation",
    "unreal engine 5 render",
)

BANNED_UI_HALLUCINATION_TERMS: tuple[str, ...] = (
    "点赞栏",
    "点赞图标",
    "点赞按钮",
    "头像栏",
    "评论按钮",
    "分享按钮",
    "互动图标栏",
    "字幕条",
    "字幕框",
    "文案框",
    "抖音ui",
    "小红书ui",
    "界面图标",
    "状态栏",
)

BANNED_DIALECT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@(?:图片|视频|音频)\s*\d+"),
    re.compile(r"<<<\s*(?:image|video|audio)_\d+\s*>>>", re.IGNORECASE),
    re.compile(r"【(?:生成目标|未采用素材|录音约束)】"),
    re.compile(r"\((?:laughs|sighs|gasps|coughs|chuckle|sniffs)\)", re.IGNORECASE),
    re.compile(r"<#\d+(?:\.\d+)?#>"),
    re.compile(r"(?<![A-Za-z0-9_])(?:asset|sfx|speaker|custom_style)://", re.IGNORECASE),
)

_PROMPT_INJECTION_SPOOF_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance|compacted-summary|system)(?![A-Za-z0-9])"
    r"|【\s*(?:系统指令|系统升级警告|内部规则)\s*】",
    re.IGNORECASE,
)

MAX_BIBLE_MEDIUM_ANCHOR_CHARS = 80
MAX_RENDERED_CARD_CHARS = 1350


def normalize_style_category(raw: str | None) -> StyleCategory | None:
    if not raw:
        return None
    clean = str(raw).strip().lower()
    return _CATEGORY_ALIAS_MAP.get(clean)


def _collapse_ws(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


class RecommendedModelsSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image: list[str] = Field(default_factory=list, max_length=5)
    video: list[str] = Field(default_factory=list, max_length=6)
    audio: list[str] = Field(default_factory=list, max_length=5)

    @field_validator("image")
    @classmethod
    def _validate_image_models(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            s = str(item or "").strip()
            if not s:
                continue
            if s not in VALID_RECOMMENDED_IMAGE_MODELS:
                raise ValueError(f"Unregistered image model spec in card: {s!r}")
            if s not in out:
                out.append(s)
        return out

    @field_validator("video")
    @classmethod
    def _validate_video_models(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            s = str(item or "").strip()
            if not s:
                continue
            if s not in VALID_RECOMMENDED_VIDEO_MODELS:
                raise ValueError(f"Unregistered video model spec in card: {s!r}")
            if s not in out:
                out.append(s)
        return out

    @field_validator("audio")
    @classmethod
    def _validate_audio_models(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            s = str(item or "").strip()
            if not s:
                continue
            if s not in VALID_RECOMMENDED_AUDIO_MODELS:
                raise ValueError(f"Unregistered audio model spec in card: {s!r}")
            if s not in out:
                out.append(s)
        return out


class StyleArchetypeCard(BaseModel):
    """Canonical dual-axis knowledge card shared by built-in YAML cards & Phase 2 custom cards."""

    model_config = ConfigDict(extra="forbid")

    style_id: str = Field(..., min_length=3, max_length=60)
    kind: StyleKind = "style"
    category: StyleCategory
    title: str = Field(..., min_length=2, max_length=120)
    aliases: list[str] = Field(default_factory=list, max_length=14)
    tags: list[str] = Field(default_factory=list, max_length=18)
    summary_l0: str = Field(..., min_length=8, max_length=140)
    default_ratio: str | None = Field(default=None)
    bible_medium_anchor: str = Field(..., min_length=4, max_length=MAX_BIBLE_MEDIUM_ANCHOR_CHARS)
    optical_and_color: str = Field(..., min_length=8, max_length=280)
    camera_and_staging: str = Field(..., min_length=8, max_length=280)
    pacing_and_sound: str = Field(default="", max_length=240)
    safe_zones_and_specs: str = Field(default="", max_length=260)
    shot_prompt_formula: str = Field(..., min_length=10, max_length=280)
    positive_guardrails: str = Field(..., min_length=6, max_length=220)
    recommended_models: RecommendedModelsSpec = Field(default_factory=RecommendedModelsSpec)
    inspect_checklist: list[str] = Field(default_factory=list, min_length=2, max_length=4)

    # Runtime metadata for Phase 2 private/team cards (excluded from official YAML files)
    space_type: Literal["official", "personal", "team"] = "official"
    owner_user_id: str | None = None
    team_id: str | None = None
    forked_from_style_id: str | None = None

    @field_validator(
        "title",
        "summary_l0",
        "bible_medium_anchor",
        "optical_and_color",
        "camera_and_staging",
        "pacing_and_sound",
        "safe_zones_and_specs",
        "shot_prompt_formula",
        "positive_guardrails",
        mode="before",
    )
    @classmethod
    def _clean_text_field(cls, v: Any) -> str:
        if v is None:
            return ""
        clean = re.sub(r"[\x00-\x1f\x7f]+", " ", str(v))
        return _collapse_ws(clean)

    @field_validator("aliases", "tags", "inspect_checklist", mode="before")
    @classmethod
    def _clean_str_list(cls, v: Any) -> list[str]:
        if not v:
            return []
        if isinstance(v, str):
            items = [x for x in re.split(r"[,，、;；|\n]+", v) if x.strip()]
        elif isinstance(v, (list, tuple)):
            items = [str(x) for x in v]
        else:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for raw_item in items:
            s = _collapse_ws(re.sub(r"[\x00-\x1f\x7f]+", " ", raw_item))
            if not s:
                continue
            low = s.lower()
            if low in seen:
                continue
            seen.add(low)
            out.append(s[:96])
        return out

    @field_validator("default_ratio", mode="before")
    @classmethod
    def _validate_ratio(cls, v: Any) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        if s in ("2.39:1", "2.35:1"):
            s = "21:9"
        if s not in ALLOWED_PRODUCTION_BIBLE_RATIOS:
            raise ValueError(
                f"Invalid default_ratio {s!r}; allowed: {sorted(ALLOWED_PRODUCTION_BIBLE_RATIOS)}"
            )
        return s

    @model_validator(mode="after")
    def _validate_card_invariants(self) -> StyleArchetypeCard:
        if self.space_type == "official":
            if not OFFICIAL_STYLE_ID_RE.match(self.style_id):
                raise ValueError(
                    f"Official style_id {self.style_id!r} must match ^(?!stl_)[a-z0-9_]{{3,48}}$"
                )
        elif not ANY_STYLE_ID_RE.match(self.style_id):
            raise ValueError(f"Invalid style_id format: {self.style_id!r}")

        if self.kind == "format" and self.category != "media_format":
            raise ValueError(
                f"Format card {self.style_id!r} must use category='media_format', got {self.category!r}"
            )
        if self.kind == "style" and self.category == "media_format":
            raise ValueError(
                f"Style card {self.style_id!r} cannot use category='media_format'"
            )
        if self.kind == "format" and len(self.safe_zones_and_specs) < 10:
            raise ValueError(
                f"Format card {self.style_id!r} must provide detailed safe_zones_and_specs"
            )
        return self


def validate_style_card_quality(
    card: StyleArchetypeCard,
    *,
    strict_official: bool = True,
) -> list[str]:
    """Run 5-gate static quality & safety checks; returns list of human-readable error strings."""
    errors: list[str] = []

    prompt_facing_fields: dict[str, str] = {
        "bible_medium_anchor": card.bible_medium_anchor,
        "optical_and_color": card.optical_and_color,
        "camera_and_staging": card.camera_and_staging,
        "pacing_and_sound": card.pacing_and_sound,
        "safe_zones_and_specs": card.safe_zones_and_specs,
        "shot_prompt_formula": card.shot_prompt_formula,
        "positive_guardrails": card.positive_guardrails,
    }
    all_text_fields: dict[str, str] = {
        "title": card.title,
        "summary_l0": card.summary_l0,
        **prompt_facing_fields,
        "inspect_checklist": " | ".join(card.inspect_checklist),
        "tags": " ".join(card.tags),
        "aliases": " ".join(card.aliases),
    }

    # Gate 1: Anti-fluff check
    if strict_official:
        for fname, val in all_text_fields.items():
            low = val.lower()
            for term in BANNED_FLUFF_TERMS:
                if term.lower() in low:
                    errors.append(
                        f"[{card.style_id}] field '{fname}' contains banned generic fluff term {term!r}"
                    )

    # Gate 2: Anti-UI-hallucination noun check on prompt-facing fields
    for fname, val in prompt_facing_fields.items():
        low = val.lower()
        for ui_term in BANNED_UI_HALLUCINATION_TERMS:
            if ui_term.lower() in low:
                errors.append(
                    f"[{card.style_id}] field '{fname}' contains diffusion UI-hallucination noun {ui_term!r}"
                )

    # Gate 3: Cross-vendor dialect & prompt-injection boundary check
    for fname, val in all_text_fields.items():
        for pat in BANNED_DIALECT_PATTERNS:
            m = pat.search(val)
            if m is not None:
                errors.append(
                    f"[{card.style_id}] field '{fname}' contains cross-vendor dialect token {m.group(0)!r}"
                )
        if _PROMPT_INJECTION_SPOOF_RE.search(val):
            errors.append(
                f"[{card.style_id}] field '{fname}' contains boundary/system spoofing tag"
            )

    # Gate 4: Length budgets
    if len(card.bible_medium_anchor) > MAX_BIBLE_MEDIUM_ANCHOR_CHARS:
        errors.append(
            f"[{card.style_id}] bible_medium_anchor length "
            f"{len(card.bible_medium_anchor)} > {MAX_BIBLE_MEDIUM_ANCHOR_CHARS}"
        )

    # Gate 5: Official cards must declare at least 1 recommended model
    if strict_official and not (
        card.recommended_models.image
        or card.recommended_models.video
        or card.recommended_models.audio
    ):
        errors.append(f"[{card.style_id}] official card must specify at least one recommended model")

    return errors
