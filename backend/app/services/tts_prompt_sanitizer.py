"""Safe director-prompt to verbatim spoken-script extractor for pure TTS & voice-clone models.

Engines like Alibaba Bailian CosyVoice v3 (`cosyvoice-v3-flash` / `cosyvoice-v3-plus`),
Qwen3-TTS-VC (`qwen3-tts-vc-realtime-2026-01-15`), Volcengine ICL 2.0 (`seed-icl-2.0`),
DeepSeek TTS (`deepseek-tts`), and Seed Audio 1.0 (`purpose="voice"`) are verbatim
text-to-speech synthesizers: every character passed in `text` is spoken aloud literally.

By contrast, Seed Audio 1.5 (`doubao-seed-audio-1-5-261128`) uses LLM-style director prompts
such as:
  `参考 @音频1 中宝宝原本的童声音色...以奶凶的语气说：“可恶，明天又要上班！” 重音落在“可恶”；无配乐。`

When a node authored for Seed Audio 1.5 is switched (e.g. in an Approval Card or Audio Node UI)
to a verbatim TTS / voice-cloning engine, this module extracts ONLY the intended spoken dialogue
while guaranteeing ZERO false-positive mangling on normal spoken sentences, tutorials, or
audiobook narration containing quotation marks.
"""

from __future__ import annotations

import re

# Top-level double / corner quote spans.
# Asymmetric quotes (`“...”`, `「...」`, `『...』`) allow embedded newlines for multi-line poems/scripts;
# straight ASCII quotes (`"..."`) stay single-line while preserving English contractions (`don't`).
_QUOTED_SPAN_RE = re.compile(
    r"“([^”]{1,2000})”"
    r"|「([^」]{1,2000})」"
    r"|『([^』]{1,2000})』"
    r'|"([^"\r\n]{1,2000})"'
)

# Seedance-style inline speech block: `{中文+奶凶童声+小宝宝+{可恶，明天又要上班！}}`
_SEEDANCE_INLINE_SPEECH_RE = re.compile(r"\{[^{}\r\n]{1,120}\+\{([^{}]{1,1000})\}\}")

# Explicit non-spoken director signals outside quotes (uses explicit character ranges so Python & JS match 1:1)
_AT_AUDIO_REF_RE = re.compile(
    r"@(?:音频|视频|Audio|Video)\s*\d+"
    r"|(?:参考|借鉴|沿用|使用|复刻|克隆|模仿)\s*@[A-Za-z0-9_\u4e00-\u9fff-]{1,32}",
    re.IGNORECASE,
)
_DIRECTOR_TIMBRE_CUE_RE = re.compile(
    r"(?:(?:音色|声线|嗓音)\s*(?:严格)?(?:参考|借鉴|沿用|保持|对齐|一致|复刻|克隆)"
    r"|(?:只|仅)(?:借鉴|参考|保留|提取)[^。！？!?\r\n]{0,16}(?:音色|声线|嗓音)"
    r"|参考\s*(?:上传|原片|原|所给|上述|该|这段)?(?:音频|原声|干声|录音|样本|人声|视频|片段)"
    r"[^。！？!?\r\n“”\"「」『』]{0,28}(?:音色|声线|嗓音))",
    re.IGNORECASE,
)
_SPEECH_MANNER_CUE_RE = re.compile(
    r"(?:以|用|带着|按|保持)[^“”\"「」『』\r\n]{1,90}"
    r"(?:语气|口吻|语调|语速|嗓音|童声|男声|女声|音色|情绪)"
    r"[^“”\"「」『』\r\n]{0,40}"
    r"(?:说|道|喊|问|宣布|开口|念|朗读|读出|讲|唱|吼|嚷|叹|低语|嘀咕)\s*[：:]?",
)
_RECORDING_META_CUE_RE = re.compile(
    r"(?:无配乐|不加背景音乐|无背景音乐|无背景音|无\s*BGM|无伴奏|无环境杂音|无混响"
    r"|只有(?:干净|清晰)(?:的)?(?:人声|干声|童声|男声|女声|口播)"
    r"|干净干声|纯干声|纯人声干声|重音(?:轻)?落在|句间(?:只)?留[^，,。；;]{0,12}气口"
    r"|不要(?:带)?哭腔|去掉(?:剧烈)?哭腔)",
    re.IGNORECASE,
)

# Preceding context indicating a quote is a meta-instruction (`重音落在“可恶”“取消”`) rather than dialogue
_META_QUOTE_PREFIX_RE = re.compile(
    r"(?:重音(?:轻)?落在|强调|突出(?:关键词)?|不要(?:念|读|说)|勿(?:念|读|说)|禁(?:念|读|说)|避免(?:念出)?|关键词(?:为|是)?)"
    r"\s*[：:]?\s*$"
)
_CHAINED_QUOTE_GLUE_RE = re.compile(r"^[\s、，,和与及或/]+$")
_CHAINED_DIALOGUE_GLUE_RE = re.compile(r"^[\s、，,。；;！？!?…—\-]+$")

# Simile / naming context (`像“老朋友”一样`) that describes tone rather than spoken words
_DESCRIPTIVE_QUOTE_PREFIX_RE = re.compile(
    r"(?:像|如同?|仿佛|好似|类似|所谓|名为|叫做|称为)\s*$"
)
_DESCRIPTIVE_QUOTE_SUFFIX_RE = re.compile(
    r"^\s*(?:一样|一般|似的|般|的?(?:风格|感觉|质感|腔调|口吻))"
)

# Preceding context indicating a quote is explicitly introduced as spoken dialogue (`说：“...”`)
_SPEECH_VERB_PREFIX_RE = re.compile(
    r"(?:说|说道|喊|喊道|大吼|怒吼|吼|吼道|嚷|嚷道|喝问|质问|追问|反问|问|问道|宣布"
    r"|开口(?:说)?|念(?:道|出)?|朗读|读出|讲(?:述|道)?|唱(?:道|出)?|叹(?:气|道)|嘀咕|低语|轻声(?:说)?|冷笑(?:道)?|哽咽(?:道)?|咆哮(?:道)?|呢喃|喃喃(?:道)?"
    r"|回应|回答|补一句|接着(?:说)?|台词(?:内容)?(?:为|是|逐字为|逐字是)?)"
    r"\s*[：:]?\s*$"
)
_COLON_INTRO_PREFIX_RE = re.compile(r"[：:]\s*$")

# Unquoted fallback when prompt starts with `@音频1 ... 说：...` or `参考 @角色 ... 说：...`
_UNQUOTED_AT_AUDIO_PREFIX_RE = re.compile(
    r"^\s*(?:参考\s*)?[^。！？!?\r\n]{0,80}"
    r"(?:@(?:音频|视频|Audio|Video)\s*\d+|(?:参考|借鉴|沿用|使用|复刻|克隆)\s*@[A-Za-z0-9_\u4e00-\u9fff-]{1,32})"
    r"[^：:\r\n]{0,90}"
    r"(?:说|说道|喊|问|宣布|念|朗读|唱|吼|嚷|台词(?:内容)?(?:为|是)?)\s*[：:]\s*(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_TRAILING_RECORDING_CLAUSE_RE = re.compile(
    r"[；;。！？!?][”\"」』]?\s*"
    r"(?:(?:只有(?:干净|清晰)[^。；;\r\n]{0,20}|干净干声|纯干声)[，,、\s]*)?"
    r"(?:无配乐|不加背景音乐|无背景音乐|无背景音|无\s*BGM)(?:[、，,\s]*无其他声音)?[。！!]?\s*$",
    re.IGNORECASE,
)
_TERMINAL_PUNCT_CHARS = frozenset("。！？!?…；;，,、：:.")
_ASCII_ALNUM_RE = re.compile(r"^[A-Za-z0-9]")

# MiniMax Speech 2.8 inline paralinguistic vocalization tags & `<#seconds#>` pause markers.
# Preserved when `preserve_paralinguistic_tags=True`; stripped for verbatim voice-clone / Bailian / Volcengine TTS.
_PARALINGUISTIC_TAG_PATTERN = (
    r"\(\s*(?:laughs?|sighs?|gasps?|coughs?|chuckles?|sniffs?|groans?|yawns?)\s*\)"
    r"|<#\d+(?:\.\d+)?#>"
)
_PARALINGUISTIC_TAG_RE = re.compile(_PARALINGUISTIC_TAG_PATTERN, re.IGNORECASE)
_CHAINED_DIALOGUE_GLUE_WITH_TAGS_RE = re.compile(
    rf"^(?:[\s、，,。；;！？!?…—\-]|{_PARALINGUISTIC_TAG_PATTERN})+$",
    re.IGNORECASE,
)
_LEADING_ATTACHED_TAGS_RE = re.compile(
    rf"(?:^|[：:\s])((?:(?:{_PARALINGUISTIC_TAG_PATTERN})\s*)+)$",
    re.IGNORECASE,
)
_TRAILING_ATTACHED_TAGS_RE = re.compile(
    rf"^\s*((?:(?:{_PARALINGUISTIC_TAG_PATTERN})\s*)+)",
    re.IGNORECASE,
)
_CJK_PUNCT_SPACE_LEFT_RE = re.compile(r"[ \t]+([，。！？；：、）】》」』”])")
_CJK_PUNCT_SPACE_RIGHT_RE = re.compile(r"([（【《「『“])[ \t]+")


def _strip_paralinguistic_tags(text: str) -> tuple[str, bool]:
    """Strip English paralinguistic tags `(laughs)` and `<#0.5#>` pause markers for non-MiniMax TTS."""
    if not text or not _PARALINGUISTIC_TAG_RE.search(text):
        return text, False
    cleaned = _PARALINGUISTIC_TAG_RE.sub(" ", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = _CJK_PUNCT_SPACE_LEFT_RE.sub(r"\1", cleaned)
    cleaned = _CJK_PUNCT_SPACE_RIGHT_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned).strip()
    return cleaned, cleaned != text


def _join_dialogue_pieces(pieces: list[str]) -> str:
    cleaned: list[str] = []
    for p in pieces:
        s = p.strip()
        if s:
            cleaned.append(s)
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    buf: list[str] = []
    for idx, seg in enumerate(cleaned):
        if idx > 0:
            last_ch = buf[-1][-1]
            prev_ends_with_tag = buf[-1].endswith((")", "#>"))
            next_starts_with_tag = seg.startswith(("(", "<#"))
            if prev_ends_with_tag or next_starts_with_tag:
                buf.append(" ")
            else:
                both_ascii = ord(last_ch) < 128 and bool(_ASCII_ALNUM_RE.match(seg))
                if last_ch not in _TERMINAL_PUNCT_CHARS:
                    buf.append(", " if both_ascii else "，")
                elif both_ascii:
                    buf.append(" ")
        buf.append(seg)
    return "".join(buf)


def _finalize_extracted_tts(
    candidate: str,
    original_text: str,
    was_extracted: bool,
    *,
    preserve_paralinguistic_tags: bool,
) -> tuple[str, bool]:
    if preserve_paralinguistic_tags:
        return candidate, was_extracted or (candidate != original_text)
    stripped, tag_removed = _strip_paralinguistic_tags(candidate)
    return stripped, was_extracted or tag_removed or (stripped != original_text)


def extract_spoken_script_for_verbatim_tts(
    raw_prompt: str | None,
    preserve_paralinguistic_tags: bool = False,
) -> tuple[str, bool]:
    """Extract pure spoken dialogue when `raw_prompt` is an LLM/Seed-Audio-1.5 director prompt.

    Returns `(spoken_text, was_extracted)`:
    - If `raw_prompt` is a normal spoken script (including emphasis quotes, tutorials, or
      audiobook narration), returns `(raw_prompt.strip(), False)` untouched (unless
      `preserve_paralinguistic_tags=False` strips `(laughs)` / `<#0.5#>` tags).
    - If `raw_prompt` contains explicit director framing (`@音频1`, `参考 @角色 音色`,
      `参考原视频...音色...说：“...”`, Seedance `{...+...+{...}}`, etc.), strips all non-spoken
      instructions and meta-emphasis quotes (`重音落在“...”`) and returns `(extracted_dialogue, True)`.
    - When `preserve_paralinguistic_tags=True` (`minimax:speech-2.8-*`), inline vocalizations
      `(laughs)`, `(sighs)`, `(gasps)`, `(coughs)`, `(chuckle)` and `<#...#>` pauses are preserved
      even when placed outside/around dialogue quotes.
    """
    text = (raw_prompt or "").strip()
    if not text:
        return "", False

    # 1. Seedance inline speech blocks `{lang+style+role+{dialogue}}`
    seedance_matches = [m.group(1).strip() for m in _SEEDANCE_INLINE_SPEECH_RE.finditer(text)]
    seedance_matches = [s for s in seedance_matches if s]
    if seedance_matches:
        joined_sd = _join_dialogue_pieces(seedance_matches)
        if joined_sd and joined_sd != text:
            return _finalize_extracted_tts(
                joined_sd,
                text,
                True,
                preserve_paralinguistic_tags=preserve_paralinguistic_tags,
            )

    # 2. Quoted dialogue inside director-framed prompt
    matches = list(_QUOTED_SPAN_RE.finditer(text))
    if matches:
        outside_parts: list[str] = []
        cursor = 0
        for m in matches:
            outside_parts.append(text[cursor : m.start()])
            outside_parts.append(" ")
            cursor = m.end()
        outside_parts.append(text[cursor:])
        outside_text = "".join(outside_parts)

        has_at_audio = bool(_AT_AUDIO_REF_RE.search(outside_text))
        has_director_timbre = bool(_DIRECTOR_TIMBRE_CUE_RE.search(outside_text))
        has_manner_and_meta = bool(
            _SPEECH_MANNER_CUE_RE.search(outside_text)
            and _RECORDING_META_CUE_RE.search(outside_text)
        )
        is_director_prompt = has_at_audio or has_director_timbre or has_manner_and_meta

        if is_director_prompt:
            speech_verb_pieces: list[str] = []
            non_meta_pieces: list[str] = []
            prev_was_meta = False
            prev_was_speech = False
            saw_speech_intro = False
            prev_end = -1
            glue_re = _CHAINED_DIALOGUE_GLUE_WITH_TAGS_RE

            for idx_m, m in enumerate(matches):
                inner = next((g for g in m.groups() if g is not None), "").strip()
                if not inner:
                    continue
                between = text[prev_end : m.start()] if prev_end >= 0 else text[: m.start()]
                prefix_window = text[max(0, m.start() - 48) : m.start()]
                suffix_window = text[m.end() : min(len(text), m.end() + 24)]
                next_start = matches[idx_m + 1].start() if idx_m + 1 < len(matches) else len(text)
                after_until_next = text[m.end() : next_start]

                # Strip paralinguistic tags from `prefix_window` solely for speech-verb / meta detection
                prefix_for_detect = _PARALINGUISTIC_TAG_RE.sub("", prefix_window)

                is_chained_meta = (
                    prev_was_meta
                    and prev_end >= 0
                    and bool(_CHAINED_QUOTE_GLUE_RE.fullmatch(between))
                )
                is_direct_meta = bool(_META_QUOTE_PREFIX_RE.search(prefix_for_detect))

                if is_direct_meta or is_chained_meta:
                    prev_was_meta = True
                    prev_was_speech = False
                    prev_end = m.end()
                    continue

                prev_was_meta = False
                is_speech_intro = bool(_SPEECH_VERB_PREFIX_RE.search(prefix_for_detect))
                is_descriptive = (
                    not is_speech_intro
                    and (
                        bool(_DESCRIPTIVE_QUOTE_PREFIX_RE.search(prefix_for_detect))
                        or bool(_DESCRIPTIVE_QUOTE_SUFFIX_RE.search(suffix_window))
                    )
                )
                if is_descriptive:
                    prev_was_speech = False
                    prev_end = m.end()
                    continue

                is_followup_speech = saw_speech_intro and (
                    bool(_COLON_INTRO_PREFIX_RE.search(prefix_for_detect))
                    or (
                        prev_was_speech
                        and prev_end >= 0
                        and bool(glue_re.fullmatch(between))
                    )
                )

                piece = inner
                if preserve_paralinguistic_tags:
                    # Capture paralinguistic tags immediately preceding this quote (without duplicating
                    # tags already captured as trailing tags of the previous quote!).
                    lead_scan = between if (prev_was_speech and prev_end >= 0) else prefix_window
                    if not (prev_was_speech and prev_end >= 0):
                        m_lead = _LEADING_ATTACHED_TAGS_RE.search(lead_scan)
                        if m_lead:
                            lead_tags = " ".join(
                                t.strip() for t in _PARALINGUISTIC_TAG_RE.findall(m_lead.group(1))
                            )
                            if lead_tags:
                                piece = f"{lead_tags} {piece}"
                    # Capture paralinguistic tags immediately following this quote (including tags between
                    # chained dialogue quotes so order `quote1 + tags + quote2` is preserved verbatim).
                    m_trail = _TRAILING_ATTACHED_TAGS_RE.match(after_until_next)
                    if m_trail:
                        trail_tags = " ".join(
                            t.strip() for t in _PARALINGUISTIC_TAG_RE.findall(m_trail.group(1))
                        )
                        if trail_tags:
                            piece = f"{piece} {trail_tags}"

                prev_end = m.end()
                non_meta_pieces.append(piece)
                if is_speech_intro or is_followup_speech:
                    saw_speech_intro = True
                    prev_was_speech = True
                    speech_verb_pieces.append(piece)
                else:
                    prev_was_speech = False

            chosen = speech_verb_pieces if speech_verb_pieces else non_meta_pieces
            joined = _join_dialogue_pieces(chosen)
            if joined and joined != text:
                return _finalize_extracted_tts(
                    joined,
                    text,
                    True,
                    preserve_paralinguistic_tags=preserve_paralinguistic_tags,
                )

    # 3. Unquoted `@音频1 ... 说：...` fallback
    m_unq = _UNQUOTED_AT_AUDIO_PREFIX_RE.match(text)
    if m_unq:
        body = m_unq.group(1).strip()
        body = _TRAILING_RECORDING_CLAUSE_RE.sub("", body).strip()
        if body and body != text:
            return _finalize_extracted_tts(
                body,
                text,
                True,
                preserve_paralinguistic_tags=preserve_paralinguistic_tags,
            )

    return _finalize_extracted_tts(
        text,
        text,
        False,
        preserve_paralinguistic_tags=preserve_paralinguistic_tags,
    )


def sanitize_verbatim_tts_prompt(
    raw_prompt: str | None,
    preserve_paralinguistic_tags: bool = False,
) -> str:
    """Convenience wrapper returning the cleaned spoken script string."""
    cleaned, _ = extract_spoken_script_for_verbatim_tts(
        raw_prompt,
        preserve_paralinguistic_tags=preserve_paralinguistic_tags,
    )
    return cleaned
