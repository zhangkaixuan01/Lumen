"""Model capabilities, input budgets and prompt normalization."""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agents.character_cards import (
    VOICE_PRESET_MAP,
)
from app.core.canvas_values import utc_timestamp as _dt_sort_key
from app.core.model_params import parse_provider_flag
from app.models.canvas import CanvasEdge, CanvasNode
from app.services.tts_prompt_sanitizer import sanitize_verbatim_tts_prompt

_coerce_bool = parse_provider_flag


MAX_SPAWNED_LAYER_NODES = 20
_MAX_NODE_VERSIONS = 20
MAX_VIDEO_MIRROR_BYTES = 350 * 1024 * 1024
MAX_TOTAL_INLINE_BYTES_SEEDANCE = 35 * 1024 * 1024
MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5 = 60 * 1024 * 1024
_SEED_AUDIO_1_5_SEPARATE_MAX_BYTES = 90 * 1024 * 1024
_SEED_AUDIO_1_5_TA2A_MAX_BYTES = 15 * 1024 * 1024
_SEED_AUDIO_1_5_TI2A_MAX_BYTES = 10 * 1024 * 1024
_SEED_AUDIO_1_5_MAX_VIDEO_PIXELS = 2_086_876
MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE = int(_SEED_AUDIO_1_5_SEPARATE_MAX_BYTES * 4 / 3) + 4096
_SA15_SUPPORTED_AUDIO_MIMES = frozenset({"audio/wav", "audio/x-wav", "audio/wave", "audio/mpeg", "audio/mp3"})
_SA15_UNSUPPORTED_REMOTE_AUDIO_EXTS = frozenset(
    {".ogg", ".opus", ".oga", ".m4a", ".mp4", ".aac", ".flac", ".webm", ".wma", ".amr", ".aiff", ".aif"}
)
_LAYER_DECOMP_UNSUPPORTED_IMAGE_EXTS = frozenset({".webp", ".gif", ".bmp", ".tiff", ".tif", ".heic", ".heif", ".avif"})
_DEFAULT_AUTO_LAYER_PROMPTS = frozenset(
    {
        "图层拆解",
        "自动拆层",
        "智能拆层",
        "全图拆层",
        "自动图层拆解",
        "拆层",
        "layer decomposition",
        "auto",
        "图片",
        "新建图片",
        "未命名",
    }
)
_QUOTE_SPAN_RE = re.compile(r'“[^”]*”|‘[^’]*’|"[^"\n]*"|「[^」]*」|『[^』]*』|\{[^{}\n]*\}')
_SPATIAL_TAG_SPAN_RE = re.compile(r"<(?:point|bbox)>.*?</(?:point|bbox)>", re.IGNORECASE | re.DOTALL)
_SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR = (
    "Seed Audio 1.5 参考视频/翻配仅支持公网 HTTP(S) 或 tos:// 链接，"
    "当前本地存储视频无法通过 Base64 上传，请配置公网访问地址或云存储/TOS 后重试"
)
_SEEDANCE_LOCAL_VIDEO_ERROR = (
    "Seedance 不支持 Base64 视频输入（也不可读取本机/内网视频地址），"
    "请在系统设置中配置 TOS/OSS 公网对象存储，或使用公网 HTTP(S) 视频链接 / 方舟 asset:// 资产 ID"
)
_KLING_LOCAL_VIDEO_ERROR = (
    "可灵 Kling 参考视频仅支持公网 http(s):// 链接（不支持本地 Base64 视频直传），"
    "请配置 S3/OSS/TOS 公网对象存储或 STORAGE_PUBLIC_BASE_URL，或使用公网视频链接"
)
_MINIMAX_LOCAL_VIDEO_ERROR = (
    "海螺 MiniMax 参考视频仅支持公网 http(s):// 链接（不支持本地 Base64 视频直传），"
    "请配置 S3/OSS/TOS 公网对象存储或 STORAGE_PUBLIC_BASE_URL，或使用公网视频链接"
)
_MINIMAX_LOCAL_AUDIO_ERROR = (
    "海螺 MiniMax-H3 参考音频仅支持公网 http(s):// 链接（不支持本地 Base64 音频直传），"
    "请配置 S3/OSS/TOS 公网对象存储或 STORAGE_PUBLIC_BASE_URL，或使用公网音频链接"
)
_LOCAL_INLINE_BUDGET_EXCEEDED_ERROR = (
    "本地存储模式下当前参考素材总体积超过云端请求体上限，请减少参考素材数量或在系统设置中配置 TOS/OSS 公网存储"
)
_SEED_AUDIO_1_5_TASK_GATE_ERROR = "音频分轨与视频翻配仅支持 Seed Audio 1.5，请先将音频节点模型切换为 Seed Audio 1.5"
_RAW_ARK_ASSET_LEAK_RE = re.compile(r"asset://[^\s\"'<>，。,；;）)]+|asset-[0-9]{4,}[^\s\"'<>，。,；;）)]*")
_CANONICAL_MODALITY_TOKEN_RE = re.compile(r"^(?:图片|视频|音频)\s*\d+$")


def _is_seedream_5_5_model(model_id: str | None) -> bool:
    try:
        from app.providers.volcengine import image as _volc_img

        fn = getattr(_volc_img, "is_seedream_5_5_model", None)
        if callable(fn):
            return bool(fn(model_id))
    except Exception:
        pass
    low = (model_id or "").strip().lower()
    if ":" in low:
        low = low.split(":", 1)[1].strip()
    return "seedream-5-5" in low or "seedream-5.5" in low or "seedream5.5" in low or "seedream5-5" in low


def _is_seedream_5_0_model(model_id: str | None) -> bool:
    try:
        from app.providers.volcengine import image as _volc_img

        fn = getattr(_volc_img, "is_seedream_5_0_model", None)
        if callable(fn):
            return bool(fn(model_id))
    except Exception:
        pass
    low = (model_id or "").strip().lower()
    if ":" in low:
        low = low.split(":", 1)[1].strip()
    return "seedream-5-0" in low or "seedream-5.0" in low or "seedream5.0" in low or "seedream5-0" in low


def _is_seedance_2_0_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    if ":" in low:
        prov, low = low.split(":", 1)
        if prov.strip() != "volcengine":
            return False
    low = low.strip()
    return "seedance-2-0" in low or "seedance-2.0" in low or "seedance2.0" in low or "seedance2-0" in low


def _is_seedance_2_5_flash_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    if ":" in low:
        prov, low = low.split(":", 1)
        if prov.strip() != "volcengine":
            return False
    low = low.strip()
    return ("seedance-2-5" in low or "seedance-2.5" in low) and "flash" in low


def _is_seedance_2_6_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    if ":" in low:
        prov, low = low.split(":", 1)
        if prov.strip() not in ("volcengine", "ark", "doubao"):
            return False
    low = low.strip()
    return "seedance-2-6" in low or "seedance-2.6" in low or "seedance2.6" in low or "seedance2-6" in low


def _infer_video_provider_name(model_spec: str | None) -> str:
    low = (model_spec or "").strip().lower()
    if ":" in low:
        prov = low.split(":", 1)[0].strip()
        if prov in ("bailian", "aliyun", "dashscope"):
            return "dashscope"
        if prov in ("minimax", "hailuo"):
            return "minimax"
        if prov == "kling":
            return "kling"
        if prov in ("volcengine", "ark", "doubao"):
            return "volcengine"
    if "kling" in low:
        return "kling"
    if any(k in low for k in ("minimax", "hailuo")):
        return "minimax"
    if any(k in low for k in ("happywan", "happy-wan", "wan3", "wan2", "wanx", "wan-")):
        return "dashscope"
    return "volcengine"


def _is_happywan_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    return "happywan" in low or "happy-wan" in low


def _is_wan3_video_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    if ":" in low:
        low = low.split(":", 1)[1].strip()
    return low.startswith(("wan3.0", "wan3-0", "wan-3.0", "wan3"))


def _is_wan22_s2v_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    if ":" in low:
        low = low.split(":", 1)[1].strip()
    return "wan2.2-s2v" in low or "wan2-2-s2v" in low or low == "s2v"


def _is_minimax_h3_model(model_spec: str | None) -> bool:
    if _infer_video_provider_name(model_spec) != "minimax":
        return False
    low = (model_spec or "").strip().lower()
    if ":" in low:
        low = low.split(":", 1)[1].strip()
    return "h3" in low


def _is_minimax_hailuo_23_model(model_spec: str | None) -> bool:
    return _infer_video_provider_name(model_spec) == "minimax" and not _is_minimax_h3_model(model_spec)


def _is_kling_omni_model(model_spec: str | None) -> bool:
    if _infer_video_provider_name(model_spec) != "kling":
        return False
    return "omni" in (model_spec or "").strip().lower()


def _is_kling_45_model(model_spec: str | None) -> bool:
    if _infer_video_provider_name(model_spec) != "kling":
        return False
    low = (model_spec or "").strip().lower()
    return "4.5" in low or "4-5" in low


def _is_kling_v3_std_model(model_spec: str | None) -> bool:
    return (
        _infer_video_provider_name(model_spec) == "kling"
        and not _is_kling_omni_model(model_spec)
        and not _is_kling_45_model(model_spec)
    )


def _is_non_omni_single_i2v_video_model(model_spec: str | None) -> bool:
    return (
        _is_kling_v3_std_model(model_spec)
        or _is_kling_45_model(model_spec)
        or _is_minimax_hailuo_23_model(model_spec)
        or _is_wan22_s2v_model(model_spec)
    )


def _image_model_max_refs(model_spec: str | None, *, has_mask: bool = False) -> int:
    low = (model_spec or "").strip().lower()
    if "qwen-image" in low:
        return 2 if has_mask else 3
    if "wan2.7-image" in low or "wan-2.7-image" in low or "wanx" in low:
        return 3 if has_mask else 4
    return 9 if has_mask else 10


_CANONICAL_IMAGE_RATIO_BUCKETS: tuple[tuple[str, float], ...] = (
    ("1:1", 1.0),
    ("16:9", 16.0 / 9.0),
    ("9:16", 9.0 / 16.0),
    ("4:3", 4.0 / 3.0),
    ("3:4", 3.0 / 4.0),
    ("4:5", 4.0 / 5.0),
    ("3:2", 3.0 / 2.0),
    ("2:3", 2.0 / 3.0),
    ("21:9", 21.0 / 9.0),
)
_CANONICAL_IMAGE_RATIO_SET: frozenset[str] = frozenset(k for k, _ in _CANONICAL_IMAGE_RATIO_BUCKETS)

_STUDIO_SKIP_BIBLE_MODES: frozenset[str] = frozenset(
    {
        "erase",
        "cutout",
        "relight",
        "multi_angle",
        "annotate",
        "inpaint",
        "outpaint",
        "upscale",
    }
)

_DANGLING_TAG_TAIL_RE = re.compile(
    r"(?:[（(]\s*(?:参考|见)?\s*)?(?:"
    r"<<<(?:image|video)_\d+>{0,2}"
    r"|<<<[a-z_]*"
    r"|<(?:"
    r"(?:point|bbox)\b(?:(?!</(?:point|bbox)>).)*"
    r"|p(?:o(?:i(?:n(?:t)?)?)?)?"
    r"|b(?:b(?:o(?:x)?)?)?"
    r")"
    r"|</(?:"
    r"p(?:o(?:i(?:n(?:t)?)?)?)?"
    r"|b(?:b(?:o(?:x)?)?)?"
    r")?"
    r"|<{1,2}"
    r"|@(?:图片?|视频?|音频?)?\s*"
    r")$",
    re.IGNORECASE | re.DOTALL,
)


def _image_vendor_prompt_max_chars(prov_name: str, model_id: str) -> int:
    p_low = (prov_name or "").strip().lower()
    m_low = (model_id or "").strip().lower()
    if p_low == "dashscope" or "qwen-image" in m_low or "wan2.7-image" in m_low:
        return 2000
    return 5000


def _video_vendor_prompt_max_chars(prov_name: str, model_id: str) -> int:
    p_low = (prov_name or "").strip().lower()
    m_low = (model_id or "").strip().lower()
    if p_low == "minimax" or "hailuo" in m_low or "minimax" in m_low:
        if "h3" in m_low:
            return 4000
        return 2000
    if p_low == "kling" or m_low.startswith("kling"):
        return 2500
    if p_low == "dashscope" or "wan" in m_low or "happywan" in m_low:
        return 20000
    return 5000


def _trim_prompt_preserving_tags(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    sliced = text[:max_len]
    rewound_tag = False
    # Avoid slicing inside parenthesized ref tags, `<<<image_N>>>`, `<point>/<bbox>`, or `@?图N` spans
    for tag_re in (
        re.compile(
            r"[（(]\s*(?:参考|见)?\s*(?:<<<(?:image|video)_\d+>>>|@?(?:图片?|视频|音频)\s*\d+)\s*[）)]",
            re.IGNORECASE,
        ),
        re.compile(r"<<<(?:image|video)_\d+>>>", re.IGNORECASE),
        _SPATIAL_TAG_SPAN_RE,
        re.compile(r"@?(?:图片?|视频|音频)\s*\d+"),
    ):
        for tm in tag_re.finditer(text):
            if tm.start() < max_len < tm.end():
                sliced = text[: tm.start()]
                rewound_tag = True
                break
    prev_sliced = sliced
    sliced = _DANGLING_TAG_TAIL_RE.sub("", sliced)
    if rewound_tag or len(sliced) < len(prev_sliced):
        sliced = re.sub(r"[（(]\s*(?:参考|见)?\s*$", "", sliced)
    return sliced.rstrip()


def _sub_outside_quotes(
    pattern: str | re.Pattern[str],
    repl: Callable[[re.Match[str]], str] | str,
    text: str,
) -> str:
    if not text:
        return text
    compiled = re.compile(pattern) if isinstance(pattern, str) else pattern
    quote_spans = [(qm.start(), qm.end()) for qm in _QUOTE_SPAN_RE.finditer(text)]
    if not quote_spans:
        return compiled.sub(repl, text)

    def _guarded(m: re.Match[str]) -> str:
        st = m.start()
        if any(qs <= st < qe for qs, qe in quote_spans):
            return m.group(0)
        if callable(repl):
            return repl(m)
        return m.expand(repl)

    return compiled.sub(_guarded, text)


def _assemble_budgeted_media_prompt(
    *,
    body: str,
    max_chars: int,
    upstream_context: str = "",
    anchor_specs: Sequence[tuple[str, str, str, str]] = (),
    bible_style: str = "",
    bible_neg: str = "",
    mandatory_tail_blocks: Sequence[tuple[str, str]] = (),
) -> str:
    """Assemble final media prompt under `max_chars` without breaking control tags or brackets.

    `anchor_specs` items are `(head, cdesc, img_ref_suffix, cneg)` producing
    `[{head}：{cdesc}{img_ref_suffix}；禁止项：{cneg}]`.
    Presentation order stays identical to legacy assembly (`body -> 参考上下文 -> 角色设定锚点 ->
    全片视觉风格 -> 全片画面禁令 -> mandatory_tail_blocks`), while budget scarcity trims lowest-priority
    optional enrichments (`参考上下文` -> `圣经` -> `冗长角色描述`) first and reserves mandatory
    control blocks (`<bbox>`, `<point>`, `inpaint_cn_instruction`) unconditionally.
    """
    valid_tails = [(sep, blk) for sep, blk in mandatory_tail_blocks if blk]
    tail_str = "".join(f"{sep}{blk}" for sep, blk in valid_tails)
    tail_budget = len(tail_str)
    if tail_budget >= max_chars:
        return _trim_prompt_preserving_tags(tail_str.lstrip(), max_chars)

    avail_for_body_and_opts = max_chars - tail_budget
    if len(body) >= avail_for_body_and_opts:
        trimmed_body = _trim_prompt_preserving_tags(body, avail_for_body_and_opts)
        return f"{trimmed_body}{tail_str}"

    rem = avail_for_body_and_opts - len(body)

    def _fmt_anchor(
        spec: tuple[str, str, str, str],
        desc_cap: int | None = None,
        neg_cap: int | None = None,
    ) -> str:
        head, cdesc, img_sfx, cneg = spec
        d_use = cdesc if desc_cap is None else cdesc[: max(0, desc_cap)].rstrip("，,、；; ")
        n_use = cneg if neg_cap is None else cneg[: max(0, neg_cap)].rstrip("，,、；; ")
        inner = f"{head}：{d_use}" if d_use else head
        if img_sfx:
            inner = f"{inner}{img_sfx}"
        if n_use:
            inner = f"{inner}；禁止项：{n_use}"
        return f"[{inner}]"

    # 1. Priority-1 optional block: Character anchors
    anchors_block = ""
    if anchor_specs and rem >= 12:
        full_lines = [_fmt_anchor(sp) for sp in anchor_specs]
        cand_full = "\n\n" + "\n".join(full_lines)
        if len(cand_full) <= rem:
            anchors_block = cand_full
            rem -= len(anchors_block)
        else:
            per_budget = max(0, (rem - 2) // max(1, len(anchor_specs)))
            compact_lines: list[str] = []
            used_len = 2
            for sp in anchor_specs:
                min_line = _fmt_anchor(sp, desc_cap=0, neg_cap=0)
                if used_len + len(min_line) + (1 if compact_lines else 0) > rem:
                    break
                overhead = len(min_line) + (1 if compact_lines else 0)
                extra_room = max(0, min(per_budget, rem - used_len) - overhead)
                if extra_room >= 10:
                    d_cap = int(extra_room * 0.72) if sp[3] else max(0, extra_room - 2)
                    n_cap = max(0, extra_room - d_cap - 6) if sp[3] else 0
                    line_s = _fmt_anchor(sp, desc_cap=d_cap, neg_cap=n_cap)
                    if used_len + len(line_s) + (1 if compact_lines else 0) > rem:
                        if not sp[2]:
                            continue
                        line_s = min_line
                else:
                    if not sp[2]:
                        continue
                    line_s = min_line
                used_len += len(line_s) + (1 if compact_lines else 0)
                compact_lines.append(line_s)
            if compact_lines:
                anchors_block = "\n\n" + "\n".join(compact_lines)
                rem -= len(anchors_block)

    # 2. Priority-2 optional block: ProductionBible visual_style & negative_constraints
    clean_up = (upstream_context or "").strip()
    probe_text = f"{body}\n{anchors_block}"
    bible_style_block = ""
    clean_bs = (bible_style or "").strip()
    if clean_bs and clean_bs[:80] not in probe_text and rem >= 20:
        bs_cap = min(160, rem - len("\n\n[全片视觉风格：]"))
        if bs_cap >= 8:
            bible_style_block = f"\n\n[全片视觉风格：{clean_bs[:bs_cap].rstrip()}]"
            rem -= len(bible_style_block)
            probe_text += bible_style_block

    bible_neg_block = ""
    clean_bn = (bible_neg or "").strip()
    if clean_bn and clean_bn[:80] not in probe_text and rem >= 20:
        bn_cap = min(160, rem - len("\n\n[全片画面禁令：]"))
        if bn_cap >= 8:
            bible_neg_block = f"\n\n[全片画面禁令：{clean_bn[:bn_cap].rstrip()}]"
            rem -= len(bible_neg_block)

    # 3. Priority-3 optional block: Upstream text context (placed immediately after body)
    upstream_block = ""
    if clean_up and rem >= len("\n\n参考上下文:\n") + 16:
        up_cap = rem - len("\n\n参考上下文:\n")
        upstream_block = f"\n\n参考上下文:\n{clean_up[:up_cap].rstrip()}"

    return f"{body}{upstream_block}{anchors_block}{bible_style_block}{bible_neg_block}{tail_str}"


def _closest_canonical_image_ratio(width: int | float, height: int | float) -> str | None:
    try:
        w_f = float(width)
        h_f = float(height)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(w_f) and math.isfinite(h_f)) or w_f <= 0.0 or h_f <= 0.0:
        return None
    ar = w_f / h_f
    best_lbl = "1:1"
    best_dist = float("inf")
    for lbl, target_ar in _CANONICAL_IMAGE_RATIO_BUCKETS:
        dist = abs(math.log(ar / target_ar))
        if dist < best_dist:
            best_dist = dist
            best_lbl = lbl
    return best_lbl


_KLING_VIDEO_RATIO_MAP: dict[str, str] = {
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
_SEEDANCE_CONTROL_BOILERPLATE_RE = re.compile(
    r"请注意[，,]?这不是视频编辑[。！!]?\s*"
    r"|【未采用素材】[^\r\n【]*\s*"
    r"|【生成目标】[：:]?\s*"
)
_MINIMAX_PARALINGUISTIC_TAG_RE = re.compile(
    r"\((?:laughs|sighs|gasps|coughs|chuckle)\)|<#\d+(?:\.\d+)?#>",
    re.IGNORECASE,
)
_VOLC_ONLY_AUDIO_VOICE_PREFIXES = (
    "speaker://",
    "file://",
    "zh_",
    "icl_",
    "s_",
    "saturn_",
    "uranus_",
    "bv",
    "en_female_",
    "en_male_",
    "multi_",
)
_MINIMAX_ONLY_AUDIO_VOICE_PREFIXES = (
    "chinese (mandarin)_",
    "chinese (yue)_",
    "cantonese_",
    "english_",
    "japanese_",
    "korean_",
    "male-qn-",
    "female-",
    "presenter_",
    "audiobook_",
)
_MINIMAX_ONLY_AUDIO_VOICE_EXACT = frozenset(
    {
        "clever_boy",
        "cute_boy",
        "lovely_girl",
        "cartoon_pig",
        "bingjiao_dd",
        "junlang_nanyou",
        "chunzhen_xuedi",
        "lengdan_xiongzhang",
        "badao_shaoye",
        "tianxin_xiaoling",
        "qiaopi_mengmei",
        "wumei_yujie",
        "diadia_xuemei",
        "danya_xuejie",
    }
)
_BAILIAN_ONLY_AUDIO_VOICE_PREFIXES = ("cosyvoice-", "qwen-tts-vc-", "qwen3-tts-")


def _filter_voice_id_for_audio_provider(
    voice_id: str | None,
    provider_name: str | None,
    *,
    is_voice_clone_model: bool | None = None,
) -> str | None:
    """Strip cross-vendor incompatible `voice_id` tokens before provider dispatch."""
    v = (voice_id or "").strip()
    if not v:
        return None
    vlow = v.lower()
    pname = (provider_name or "").strip().lower()
    if pname == "minimax":
        if (
            vlow.startswith(_VOLC_ONLY_AUDIO_VOICE_PREFIXES)
            or vlow.startswith(_BAILIAN_ONLY_AUDIO_VOICE_PREFIXES)
            or vlow.startswith("vcl_")
        ):
            return None
    elif pname == "volcengine":
        if (
            vlow.startswith(_MINIMAX_ONLY_AUDIO_VOICE_PREFIXES)
            or vlow in _MINIMAX_ONLY_AUDIO_VOICE_EXACT
            or vlow.startswith(_BAILIAN_ONLY_AUDIO_VOICE_PREFIXES)
            or (is_voice_clone_model is False and vlow.startswith("vcl_"))
        ):
            return None
    elif pname == "dashscope":
        if (
            vlow.startswith(_VOLC_ONLY_AUDIO_VOICE_PREFIXES)
            or vlow.startswith(_MINIMAX_ONLY_AUDIO_VOICE_PREFIXES)
            or vlow in _MINIMAX_ONLY_AUDIO_VOICE_EXACT
        ):
            return None
    return v


def _sanitize_verbatim_tts_for_engine(
    raw_prompt: str | None,
    *,
    preserve_paralinguistic_tags: bool,
) -> str:
    """Sanitize spoken TTS prompt while preserving or stripping MiniMax paralinguistic tags."""
    sig = inspect.signature(sanitize_verbatim_tts_prompt)
    if "preserve_paralinguistic_tags" in sig.parameters:
        cleaned = sanitize_verbatim_tts_prompt(
            raw_prompt,
            preserve_paralinguistic_tags=preserve_paralinguistic_tags,
        )
    else:
        cleaned = sanitize_verbatim_tts_prompt(raw_prompt)
    text_out = cleaned or (raw_prompt or "")
    if not preserve_paralinguistic_tags and text_out:
        stripped = _MINIMAX_PARALINGUISTIC_TAG_RE.sub("", text_out)
        stripped = re.sub(r"[ \t]{2,}", " ", stripped).strip()
        if stripped:
            text_out = stripped
    return text_out


def _is_processed_thumbnail_url(url: str | None) -> bool:
    low = (url or "").strip().lower()
    return "x-tos-process=" in low or "x-oss-process=" in low


def sort_incoming_edges_deterministically(
    edges: Sequence[CanvasEdge],
    nodes_by_id: dict[str, CanvasNode],
) -> list[CanvasEdge]:
    """Sort incoming edges deterministically by `(edge.created_at, source_node.created_at, edge.id)`."""

    def _key(e: CanvasEdge) -> tuple[float, float, str]:
        sn = nodes_by_id.get(e.source_node_id)
        return (
            _dt_sort_key(getattr(e, "created_at", None)),
            _dt_sort_key(getattr(sn, "created_at", None) if sn is not None else None),
            str(e.id or ""),
        )

    return sorted(edges, key=_key)


def _extract_card_clean_aliases(card: dict[str, Any]) -> list[str]:
    """Extract normalized non-empty unique aliases from a character card (excluding primary name)."""
    cname_low = str(card.get("name") or "").strip().lstrip("@").strip().lower()
    out: list[str] = []
    seen_low: set[str] = {cname_low} if cname_low else set()
    raw_aliases = card.get("aliases")
    if isinstance(raw_aliases, (list, tuple)):
        for ra in raw_aliases:
            ca = re.sub(r"\s+", " ", str(ra or "").strip()).lstrip("@").strip()
            ca = _RAW_ARK_ASSET_LEAK_RE.sub("", ca).strip()
            if ca and ca.lower() not in seen_low:
                seen_low.add(ca.lower())
                out.append(ca)
    return out


@dataclass
class _InlinePayloadBudget:
    limit_bytes: int
    used_bytes: int = 0
    seen_uris: set[str] = field(default_factory=set)

    def consume_data_uri(self, uri: str | None) -> None:
        s = (uri or "").strip()
        if not s or not s.startswith("data:") or s in self.seen_uris:
            return
        self.seen_uris.add(s)
        self.used_bytes += len(s.encode("ascii", errors="ignore"))
        if self.used_bytes > self.limit_bytes:
            raise RuntimeError(_LOCAL_INLINE_BUDGET_EXCEEDED_ERROR)


def _enforce_inline_payload_budget(
    urls: Sequence[str | None],
    *,
    limit_bytes: int,
) -> None:
    budget = _InlinePayloadBudget(limit_bytes=limit_bytes)
    for u in urls:
        budget.consume_data_uri(u)


def _video_model_ref_limits(model_spec: str | None) -> tuple[int, int, int]:
    vid_prov = _infer_video_provider_name(model_spec)
    if vid_prov == "dashscope":
        if _is_wan22_s2v_model(model_spec):
            return (1, 0, 1)
        if _is_wan3_video_model(model_spec):
            return (10, 5, 5)
        return (50, 10, 10)
    if vid_prov == "minimax":
        if _is_minimax_h3_model(model_spec):
            return (4, 1, 1)
        return (1, 0, 0)
    if vid_prov == "kling":
        if _is_kling_omni_model(model_spec):
            return (7, 1, 0)
        return (2, 0, 0)
    if _is_seedance_2_0_model(model_spec):
        return (9, 3, 3)
    if _is_seedance_2_5_flash_model(model_spec):
        return (10, 5, 5)
    return (30, 10, 10)


def _normalize_audio_task_token(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s in ("separate", "split", "stem", "stems"):
        return "separate"
    if s in ("dubbing", "dub", "translate_dub"):
        return "dubbing"
    if s == "generate":
        return "generate"
    return ""


_SEEDANCE_VIDEO_RATIO_FALLBACKS: dict[str, str] = {
    "2:3": "3:4",
    "4:5": "3:4",
    "3:2": "4:3",
}
_SEEDANCE_SUPPORTED_VIDEO_RATIOS = frozenset({"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"})


def _safe_num(val: Any, default: float) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _coerce_seed_int(raw_seed: Any) -> int | None:
    if raw_seed is None or isinstance(raw_seed, bool):
        return None
    if isinstance(raw_seed, str) and not raw_seed.strip():
        return None
    try:
        f_val = float(raw_seed)
        if not math.isfinite(f_val):
            return None
        return int(f_val)
    except (TypeError, ValueError, OverflowError):
        return None


_VOLC_PRESET_VOICE_VALUES = frozenset(VOICE_PRESET_MAP.values())


def _is_volcengine_preset_voice(raw_voice: str | None) -> bool:
    v = (raw_voice or "").strip()
    if not v:
        return False
    low = v.lower()
    if v in VOICE_PRESET_MAP or v in _VOLC_PRESET_VOICE_VALUES:
        return True
    if low.endswith("_bigtts") or low.startswith(("speaker://", "file://", "zh_female_", "zh_male_")):
        return True
    return False


def _guess_audio_ext_for_vc(url_or_data: str | None, *, fallback: str = ".wav") -> str:
    s = (url_or_data or "").strip()
    if not s:
        return fallback
    if s.startswith("data:"):
        mime = s[5:].split(";", 1)[0].strip().lower()
        return {
            "audio/wav": ".wav",
            "audio/x-wav": ".wav",
            "audio/mpeg": ".mp3",
            "audio/mp3": ".mp3",
            "audio/mp4": ".m4a",
            "audio/x-m4a": ".m4a",
            "audio/aac": ".aac",
            "audio/ogg": ".ogg",
            "audio/flac": ".flac",
            "audio/webm": ".webm",
            "video/mp4": ".mp4",
            "video/quicktime": ".mov",
            "video/webm": ".webm",
        }.get(mime, fallback)
    clean_path = s.split("?", 1)[0].split("#", 1)[0].lower()
    ext = Path(clean_path).suffix.lower()
    if ext in (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".webm", ".mp4", ".mov", ".mkv"):
        return ext
    return fallback


def _strip_leading_verbatim_speaker_tag(text: str, matched_cards: Sequence[dict[str, Any]]) -> str:
    """Strip a leading `@<card.name>` / `@<alias>` speaker prefix on verbatim TTS."""
    if not text or not matched_cards:
        return text
    tokens: list[str] = []
    seen_low: set[str] = set()
    for mc in matched_cards:
        if not isinstance(mc, dict):
            continue
        cname = str(mc.get("name") or "").strip().lstrip("@").strip()
        if cname and cname.lower() not in seen_low:
            seen_low.add(cname.lower())
            tokens.append(cname)
        for al in _extract_card_clean_aliases(mc):
            if al and al.lower() not in seen_low:
                seen_low.add(al.lower())
                tokens.append(al)
    if not tokens:
        return text
    sorted_tokens = sorted(tokens, key=lambda s: (-len(s), s))
    prefix_re = re.compile(
        r"^\s*@(?:" + "|".join(re.escape(t) for t in sorted_tokens) + r")(?:\s*[：:]\s*|\s+)",
        re.IGNORECASE,
    )
    stripped = prefix_re.sub("", text, count=1)
    return stripped if stripped.strip() else text
