"""Shared policy for spoken scripts and audio model changes before dispatch."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from app.agents.character_cards import VOICE_PRESET_MAP
from app.agents.model_policy import is_voice_clone_audio_model, resolve_seed_audio_1_5_task
from app.core.audio_limits import audio_text_limit
from app.core.model_catalog import normalize_node_model_spec
from app.models.canvas import CanvasNode
from app.providers.volcengine.audio import is_seed_audio_1_5_model
from app.services.tts_prompt_sanitizer import extract_spoken_script_for_verbatim_tts

_NON_VERBATIM_SEED_AUDIO_10_PURPOSES = (
    "music",
    "sfx",
    "bgm",
    "song",
    "sound_effect",
    "separate",
    "split",
    "stem",
    "stems",
    "dubbing",
    "dub",
    "translate_dub",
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


def filter_voice_id_for_audio_provider(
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


def extract_spoken_script_for_target(raw_prompt: str | None, norm_model: str | None) -> tuple[str, bool]:
    """Apply the same TTS sanitizer as the audio engine, before the user approves."""
    return extract_spoken_script_for_verbatim_tts(
        raw_prompt,
        preserve_paralinguistic_tags=str(norm_model or "").lower().startswith("minimax:speech-"),
    )


def is_verbatim_tts_audio_target(
    modality: str,
    norm_model: str | None,
    merged_params: dict[str, Any] | None,
) -> bool:
    if str(modality or "").strip().lower() != "audio" or not norm_model:
        return False
    norm_low = str(norm_model).strip().lower()
    if (
        is_voice_clone_audio_model(norm_model)
        or norm_low == "deepseek:deepseek-tts"
        or norm_low.startswith("minimax:speech-")
    ):
        return True
    if norm_low == "volcengine:seed-audio-1.0":
        mp = merged_params if isinstance(merged_params, dict) else {}
        raw_task = str(mp.get("audio_task_type") or "").strip().lower()
        raw_purp = str(mp.get("purpose") or "").strip().lower()
        eff_p = raw_purp if raw_task in ("", "generate") else (raw_task or raw_purp)
        return (
            eff_p not in _NON_VERBATIM_SEED_AUDIO_10_PURPOSES and raw_purp not in _NON_VERBATIM_SEED_AUDIO_10_PURPOSES
        )
    return False


_VOICE_KEYS = ("voice_id", "voice_type", "speaker", "voice")
_CLONE_KEYS = ("speaker_id", "voice_clone_id", "voice_reference_audio_url")
_SHARED_SEED_PRESETS = frozenset((*VOICE_PRESET_MAP, *VOICE_PRESET_MAP.values()))


def drop_stale_voice_bindings(merged: dict[str, Any], node_params: dict[str, Any] | None) -> None:
    """A saved node carries the full voice selection, including deliberate removals.

    An ordinary dict merge revives old task aliases and clone bindings. Keep the
    task-only fallback for legacy nodes without a parameter snapshot.
    """
    if isinstance(node_params, dict):
        for key in (*_VOICE_KEYS, *_CLONE_KEYS):
            if key not in node_params:
                merged.pop(key, None)


def reconcile_voice_params(
    params: dict[str, Any],
    previous_model: str | None,
    target_model: str | None,
    previous_params: dict[str, Any],
    patch: dict[str, Any] | None = None,
) -> bool:
    """Keep compatible presets and intentional replacements, not incidental carry-over.

    A provider match alone is insufficient: Seed Audio 1.0 and 1.5 do
    not necessarily provision the same raw speaker IDs for an account.
    """
    if patch is not None and any(k in patch for k in _VOICE_KEYS):
        # An explicit change/clear via one alias must not revive a stale sibling.
        for key in _VOICE_KEYS:
            if key not in patch:
                params.pop(key, None)
    if not target_model:
        return False
    old = (normalize_node_model_spec("audio", previous_model)[0] or previous_model) if previous_model else ""
    new = normalize_node_model_spec("audio", target_model)[0] or target_model
    if old == new or not old:
        return False
    seed_transition = (old == "volcengine:seed-audio-1.0" and is_seed_audio_1_5_model(new)) or (
        is_seed_audio_1_5_model(old) and new == "volcengine:seed-audio-1.0"
    )
    old_ids = {str(previous_params.get(k) or "").strip() for k in _VOICE_KEYS}
    previous_provider, next_provider = old.partition(":")[0], new.partition(":")[0]
    clone_target = is_voice_clone_audio_model(new)
    removed = False
    for key in _VOICE_KEYS:
        voice = str(params.get(key) or "").strip()
        if not voice or voice.lower() == "auto":
            continue
        inherited = voice in old_ids
        if (
            filter_voice_id_for_audio_provider(voice, next_provider, is_voice_clone_model=clone_target) is None
            or (inherited and seed_transition and voice not in _SHARED_SEED_PRESETS)
            or (inherited and previous_provider != next_provider)
            or (inherited and clone_target != is_voice_clone_audio_model(old))
            or new.startswith("minimax:music-")
        ):
            params.pop(key, None)
            removed = True
    if not clone_target:
        for key in _CLONE_KEYS:
            if key in params and params[key] == previous_params.get(key):
                params.pop(key)
                removed = True
    return removed


# Only unambiguous, single, directly quoted instructions qualify. A title,
# quoted mood or arbitrary example in the message must not supply TTS text.
_EXACT_DIRECTIVE = re.compile(
    r"(?<![不别勿用要])(?:只(?:朗读|读|念|说)|(?:只做|只要|只生成|只录|只配)(?:封面和)?一句|逐字(?:朗读|读|念|配音)|原样(?:朗读|读|念)|照读|"
    r"read\s+(?:only|verbatim))\s*"
    r"(?:[^，。；\n“「『\"]{0,20}(?:原句|原文|台词|旁白|这句|这句话|内容))?\s*[:：]?\s*"
    r'(?:“([^”]+)”|「([^」]+)」|『([^』]+)』|"([^"]+)")',
    re.IGNORECASE,
)
# More than one quoted line makes the intended boundaries ambiguous. Do
# not mistake the first piece of a list for the complete requested script.
_MORE_QUOTED_COPY = re.compile(
    r'^(?:[\s，、,。；;：:.!?！？]|以及|和|与|及|跟|再|然后|还有|或者|或|并|and\b|or\b|then\b)*[“「『"]',
    re.IGNORECASE,
)
_TITLE_DIRECTIVE = re.compile(r"(?:^|[\s，。；,.!：:])(?:请|帮我|只|就|直接|逐字|原样)*(?:朗读|读|念)(?:节点)?标题")


def validate_spoken_script(
    prompt: str,
    title: str | None,
    user_text: str,
    *,
    single_voice: bool,
    verbatim: bool,
) -> str | None:
    """Return an actionable tool error instead of approving guesses about user copy."""
    if not prompt:
        return "朗读原文为空。请从用户指定的原稿读取完整台词写入 prompt，不能用标题代替。"
    exact = None
    if single_voice:
        from app.agents.model_hints import USER_TURN_DELIMITER

        for part in reversed(user_text.split(USER_TURN_DELIMITER)):
            quotes = list(_EXACT_DIRECTIVE.finditer(part))
            if quotes:
                break
        if len(quotes) == 1:
            hit = quotes[0]
            if not _MORE_QUOTED_COPY.match(part[hit.end() :]):
                exact = next(x for x in hit.groups() if x).strip()
    if exact and (prompt != exact if verbatim else exact not in prompt):
        return "朗读内容与用户指定的逐字原文不一致，请核对引文及标点并重新填写 prompt。"
    if exact and not verbatim:
        # Descriptive speech models accept direction as well as dialogue. The
        # requested sentence merely being a substring of a longer script is unsafe.
        lines = [
            a or b or c or d for a, b, c, d in re.findall(r'“([^”]+)”|「([^」]+)」|『([^』]+)』|"([^"]+)"', prompt)
        ]
        if lines and (any(exact in s and s.strip() != exact for s in lines) or (exact in lines and len(lines) > 1)):
            return "待生成的引文含其他台词，请仅保留用户指定的单句原文，表演说明不要放进引文。"
        if prompt.count(exact) != 1:
            return "请只朗读用户原文一次，不要重复。"
    if not verbatim and re.search(r"干声|另放一轨|另[一分]轨|雨声分开|不要混入", user_text):
        directions = prompt.replace(exact, "") if exact else prompt
        for clause in re.split(r"[,，。;；\n]", directions):
            if re.search(r"(?:不(?:要|含|带|加|混)|禁止|别|无|没有|去除|避免|另放)", clause):
                continue
            if re.search(
                r"(?:混入|混合|叠加|铺[在入]|加入|伴有|伴随).{0,12}(?:雨|环境|底噪|音乐|音效|配乐)"
                r"|(?:底噪|背景音|环境声|背景音乐)[：:].{0,30}(?:雨声|音乐|风声|音效|环境音)"
                r"|(?:雨声|音乐|环境音).{0,20}(?:底声|背景|铺在|混入)",
                clause,
            ):
                return "用户要求单独干声，当前提示词仍要求混入环境音。请移除混音要求，保留独立音轨。"
    if prompt == str(title or "").strip() and not (
        exact == prompt or user_text.strip() == prompt or _TITLE_DIRECTIVE.search(user_text)
    ):
        return "朗读内容仅为节点标题。请核对并补齐台词，若用户确实只想朗读标题，请先确认。"
    return None


def is_minimax_music_spec(model: str | None) -> bool:
    # Approval overrides may still be short names (e.g. "music-3.0").
    normalized = normalize_node_model_spec("audio", model)[0] if model else None
    low = str(normalized or model or "").strip().lower().replace("_", "-")
    return "music-3" in low or low.startswith("minimax:music-")


def is_spoken_request(model: str | None, params: dict[str, Any]) -> bool:
    if is_minimax_music_spec(model):
        return False
    normalized = normalize_node_model_spec("audio", model)[0] if model else None
    if str(normalized or model or "").startswith("minimax:speech-"):
        # direct_audio always routes Speech to TTS, even after switching away from music.
        return True
    return all(
        str(params.get(k) or "").strip().lower() not in _NON_VERBATIM_SEED_AUDIO_10_PURPOSES
        for k in ("purpose", "audio_task_type")
    )


def check_spoken_script_length(prompt: str, model: str | None, params: dict[str, Any] | None = None) -> None:
    """Reject oversized requests early. The adapter also checks after dynamic slot resolution."""
    if not model:
        return
    normalized = normalize_node_model_spec("audio", model)[0] or model
    limit = audio_text_limit(normalized)
    if not limit or len(prompt) <= limit.maximum:
        return
    if resolve_seed_audio_1_5_task(normalized, params) == "dubbing":
        return
    script = prompt
    if is_verbatim_tts_audio_target("audio", normalized, params):
        script, _ = extract_spoken_script_for_target(prompt, normalized)
        if script.lstrip().startswith("@"):
            # Only the resolved character cards can distinguish speaker labels from literal copy.
            return
    elif is_seed_audio_1_5_model(normalized) and "@" in script:
        # Long labels may get shorter when converted to provider reference slots.
        return
    limit.check(script.strip())


def prepare_agent_audio(
    node: CanvasNode,
    model: str | None,
    params: dict[str, Any],
    patch: Any,
    prompt: str,
) -> tuple[str, bool]:
    """Normalize a script and voice before validating the entire resolved batch."""
    cfg = node.config or {}
    removed = reconcile_voice_params(
        params, cfg.get("model"), model, cfg.get("params") or {}, patch if isinstance(patch, dict) else None
    )
    if is_spoken_request(model, params) and is_verbatim_tts_audio_target("audio", model, params):
        prompt, _ = extract_spoken_script_for_target(prompt, model)
    return prompt, removed


def wants_pause_extension(text: str) -> bool:
    return bool(
        re.search(r"多停|(?:延长|增加|加长).{0,4}(?:停顿|间隙)|(?:停顿|间隙).{0,4}(?:延长|增加|加长)", text)
        and re.search(r"原声|母带|原录音|现有录音|只(?:把|改|动|调|将|需|要|延长|增加|加长)|这(?:条|段|句)旁白", text)
    )


def validate_audio_batch(
    items: Iterable[tuple[CanvasNode, str | None, dict[str, Any], str]], user_text: str
) -> list[int]:
    """Only other spoken tasks can make a quoted instruction ambiguous."""
    spoken = []
    for idx, (node, model, params, prompt) in enumerate(items):
        if node.node_type != "audio":
            continue
        check_spoken_script_length(prompt, model, params)
        if is_spoken_request(model, params):
            spoken.append((idx, node.title, prompt, is_verbatim_tts_audio_target("audio", model, params)))
    if spoken:
        from app.agents.execution_scope import instruction_scope

        request = instruction_scope(user_text).text
        if re.search(r"(?:不(?:要|用|许)?|别)(?:整句|整段)?重新?(?:录|配|合成)", request) or (
            wants_pause_extension(request) and not re.search(r"(?:重新?|新)(?:录|配|合成)", request)
        ):
            raise ValueError("请保留原声，用 audio_clip(mode='extend_pause') 定点延长停顿，不要重新配音。")
    for _, title, prompt, verbatim in spoken:
        problem = validate_spoken_script(prompt, title, user_text, single_voice=len(spoken) == 1, verbatim=verbatim)
        if problem:
            raise ValueError(f"配音节点「{title}」{problem}")
    return [idx for idx, *_ in spoken]


def voice_continuity_notice(text: str, voices: list[dict]) -> str:
    if re.search(
        r"同一(?:个|种)?(?:音色|声音)|(?:沿用|保持|保留|不换)(?:原来|之前|原)?的?(?:音色|声音|原声)|音色不变", text
    ):
        for params in voices:
            if not any(str(params.get(k) or "").strip().lower() not in ("", "auto") for k in _VOICE_KEYS + _CLONE_KEYS):
                return "无法确认沿用原音色，请在审批卡中核对或选择音色后再批准。"
    return ""
