"""Interpret model intent, dialogue and duration hints shared by tier checks and default selection."""

from __future__ import annotations

import math
import re
from typing import Any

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
