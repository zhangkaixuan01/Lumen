"""Normalize word/phrase timestamps and validate SRT before publishing a subtitle node."""

from __future__ import annotations

import re
from dataclasses import dataclass


def _format_srt_ts(sec: float) -> str:
    total_ms = max(0, int(round(max(0.0, float(sec)) * 1000.0)))
    h, rem_ms = divmod(total_ms, 3_600_000)
    m, rem_ms = divmod(rem_ms, 60_000)
    s, ms = divmod(rem_ms, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


# Keep the token independent of the following dialogue so that several tokens
# on the same physical line can be consumed without swallowing subsequent times.
_TIMESTAMP = r"(?:\d{1,3}:){0,2}\d{1,9}(?:[.,]\d{1,6})?"
_MARK = re.compile(
    r"(?:\[(?P<spk>spk\d+|说话人[^\]\r\n]{0,16})\][ \t]*)?"
    rf"\[\s*(?P<start>{_TIMESTAMP})\s*(?P<su>ms|s)?\s*"
    r"(?P<sep>-->|[-~–—:：]|to)\s*"
    rf"(?P<end>{_TIMESTAMP})\s*(?P<eu>ms|s)?\s*\]",
    re.I,
)
_CLOCK = r"(?:\d{1,3}:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?"
_ARROW = re.compile(rf"(?P<start>{_CLOCK})\s*-->\s*(?P<end>{_CLOCK})(?:\s+[A-Za-z]+:[^\r\n]*)?")
_BULLET = re.compile(r"^[-*•]\s+")
# Match a recognizable timing prefix even when the second timestamp is broken.
# Single bracketed numbers and ordinary ranges in dialogue are not timestamps.
_TIMING_PREFIX = re.compile(
    r"\[\s*[+-]?\d{1,9}(?:[.,:]\d+\s*(?:-->|[-~–—]|to)|(?:[.,]\d+)?[ \t]*m?s\s*(?:-->|[-~–—:：]|to))",
    re.I,
)
_HARD_STOP = re.compile(r"[。！？!?；;…\.][”’」』\"']?$")


class SubtitleTimingError(RuntimeError):
    """A structured transcript cannot be safely used as plain-text fallback."""

    def __init__(self, reason: str, sample: str):
        preview = " ".join(sample.split())[:100]
        super().__init__(f"字幕时间轴异常（{reason}），未写入画布。请修改台词或时间码后重试。\n片段预览　{preview}")


@dataclass(frozen=True, slots=True)
class _Cue:
    speaker: str
    start: float
    end: float
    text: str


def _seconds(token: str, unit: str = "") -> float:
    parts = token.replace(",", ".").split(":")
    if any(float(part) >= 60 for part in parts[1:]):
        raise SubtitleTimingError("时间格式错误", token)
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return seconds / 1000 if unit.lower() == "ms" else seconds


def _is_mark(m: re.Match[str]) -> bool:
    # [12:30] may be literal dialogue. The alternative colon format is [1s:2s].
    if m["sep"] in (":", "："):
        return bool(m["su"] and m["eu"])
    return True


def _bare_integers(m: re.Match[str]) -> bool:
    return not m["su"] and not m["eu"] and m["start"].isdigit() and m["end"].isdigit()


def _has_embedded_timing(text: str) -> bool:
    if "-->" in text or _TIMING_PREFIX.search(text):
        return True
    previous_end = None
    for m in _MARK.finditer(text):
        if not _is_mark(m):
            continue
        if m["spk"] or not _bare_integers(m):
            return True
        # One unlabelled range can be a page number. A chain of adjacent
        # [410-540]给[540-750]明 tokens is a word alignment.
        if previous_end == int(m["start"]):
            return True
        previous_end = int(m["end"])
    return False


def validate_caption_body(text: str) -> None:
    if _has_embedded_timing(text):
        raise ValueError(f"字幕正文含未解析的时间码，请核对后重试。片段预览　{text[:100]}")


def target_subtitles(raw: str) -> str:
    """A bilingual project transcript exports its target-language section by default."""
    text = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    section = re.search(r"(?:^|\n)##\s*目标语言字幕\s*\n(.*?)(?=\n##\s+|$)", text, re.S)
    if section:
        text = section.group(1).strip()
    return re.sub(r"\s*```$", "", re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)).strip()


def has_timing(text: str) -> bool:
    if _has_embedded_timing(text):
        return True
    for line in text.splitlines():
        m = _MARK.match(_BULLET.sub("", line.strip()))
        if m and _is_mark(m):
            return True
    return False


def _srt_cues(lines: list[str]) -> list[_Cue]:
    cues: list[_Cue] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line or line.startswith("#") or line.isdigit():
            continue
        m = _ARROW.fullmatch(line)
        if not m:
            raise SubtitleTimingError("需要标准 SRT 时间区间", line)
        parts = []
        while i < len(lines) and lines[i] and not _ARROW.fullmatch(lines[i]):
            if lines[i].isdigit() and i + 1 < len(lines) and _ARROW.fullmatch(lines[i + 1]):
                break
            parts.append(lines[i])
            i += 1
        cues.append(_Cue("", _seconds(m["start"]), _seconds(m["end"]), "\n".join(parts)))
    return cues


def _bracket_cues(lines: list[str], duration: float) -> list[_Cue]:
    cues: list[_Cue] = []
    implicit_integers = True
    for line in lines:
        if not line or line.startswith("#"):
            continue
        line = _BULLET.sub("", line)
        marks: list[re.Match[str]] = []
        for m in _MARK.finditer(line):
            if not _is_mark(m):
                continue
            # Do not turn page numbers or years in the body of a timed line
            # (e.g. "[0.1-1.9]请看[1-3]页") into extra speech.
            if marks and _bare_integers(m) and not m["spk"]:
                start, end = int(m["start"]), int(m["end"])
                if (
                    1800 <= start <= 2200
                    and 1800 <= end <= 2200
                    and (not _bare_integers(marks[-1]) or int(marks[-1]["end"]) != start)
                    and (not _bare_integers(marks[0]) or int(marks[0]["end"]) < 100)
                ):
                    continue
                if end < 100 and re.match(r"\s*[页章册]", line[m.end() :]):
                    continue
            if marks and _bare_integers(m) and not m["spk"] and not _bare_integers(marks[0]):
                if int(m["start"]) < _seconds(marks[-1]["end"], marks[-1]["eu"] or marks[-1]["su"] or "") or (
                    duration > 0 and int(m["end"]) > duration
                ):
                    continue
            marks.append(m)
        if not marks or marks[0].start() > 0:
            raise SubtitleTimingError("缺少起止时间", line)
        speaker = ""
        for i, m in enumerate(marks):
            speaker = m["spk"] or speaker
            unit = m["su"] or m["eu"] or ""
            start = _seconds(m["start"], unit)
            end = _seconds(m["end"], m["eu"] or unit)
            implicit_integers &= _bare_integers(m)
            text = line[m.end() : marks[i + 1].start() if i + 1 < len(marks) else None].strip()
            cues.append(_Cue(speaker, start, end, text))
    # Explicit seconds (including clock notation) must never be "repaired" as milliseconds.
    if implicit_integers and duration > 0 and max((c.end for c in cues), default=0) >= max(100, duration * 2.5):
        return [_Cue(c.speaker, c.start / 1000, c.end / 1000, c.text) for c in cues]
    return cues


def _word(cue: _Cue) -> bool:
    return cue.end - cue.start <= 0.8 and (len(cue.text) <= 3 or bool(re.fullmatch(r"[a-zA-Z0-9'-]+[,.?!]?", cue.text)))


def _group_words(cues: list[_Cue]) -> list[_Cue]:
    groups: list[_Cue] = []
    for i, cue in enumerate(cues):
        if groups and _word(cues[i - 1]) and _word(cue):
            prev = groups[-1]
            if (
                cue.speaker == prev.speaker
                and cue.start - prev.end < 0.22
                and cue.end - prev.start <= 5.0
                and len(prev.text) + len(cue.text) <= 24
                and not _HARD_STOP.search(prev.text)
            ):
                space = " " if re.search(r"[\w,]$", prev.text, re.ASCII) and re.match(r"\w", cue.text, re.ASCII) else ""
                groups[-1] = _Cue(prev.speaker, prev.start, cue.end, prev.text + space + cue.text)
                continue
        groups.append(cue)
    return groups


def timed_cues(
    text: str,
    duration: float,
    *,
    window: tuple[float, float | None] | None = None,
    validate_duration: bool = True,
) -> list[_Cue]:
    """Return empty for untimed text. Raise on unsafe timings so no tier reuses them verbatim."""
    if not has_timing(text):
        return []
    lines = [line.strip() for line in text.lstrip("\ufeff").splitlines()]
    is_srt = any(_ARROW.fullmatch(line) for line in lines)
    cues = _srt_cues(lines) if is_srt else _bracket_cues(lines, duration)
    if not cues:
        raise SubtitleTimingError("缺少有效字幕", text)
    checked: list[_Cue] = []
    for cue in cues:
        sample = f"[{cue.start:g}-{cue.end:g}] {cue.text}"
        if not cue.text or _has_embedded_timing(cue.text):
            raise SubtitleTimingError("正文为空或残留时间码", sample)
        if checked and cue.start < checked[-1].start:
            raise SubtitleTimingError("时间倒序", sample)
        if checked and cue.speaker == checked[-1].speaker and cue.start < checked[-1].end - 0.001 and not is_srt:
            raise SubtitleTimingError("相邻时间段重叠", sample)
        end = cue.end
        if validate_duration and duration > 0 and end > duration:
            if end > duration + 0.05:
                raise SubtitleTimingError("超出音频时长", sample)
            end = duration
        if round(end * 1000) <= round(cue.start * 1000):
            raise SubtitleTimingError("结束时间必须晚于开始时间", sample)
        checked.append(_Cue(cue.speaker, cue.start, end, cue.text))
    if window is not None:
        # Slice before joining words. A cut in the middle of a sentence must
        # not keep the words which belong to the preceding shot.
        low, high = window
        checked = [c for c in checked if c.end > low and (high is None or c.start < high)]
    # SRT carries deliberate line and cue boundaries. Only combine short ASR fragments.
    return checked if is_srt else _group_words(checked)


def slice_timed_track(
    text: str,
    *,
    start: float,
    end: float | None,
    speed: float = 1,
    duration: float = 0,
    output_duration: float = 0,
    validate_duration: bool = True,
) -> str:
    """Clip timestamps to a source window and remap them onto the output timebase."""
    result = []
    cues = timed_cues(text, duration, window=(start, end), validate_duration=validate_duration)
    speakers = {cue.speaker.lower() for cue in cues if cue.speaker}
    for cue in cues:
        st = max(0.0, cue.start - start) / speed
        ed = ((min(cue.end, end) if end is not None else cue.end) - start) / speed
        if output_duration:
            ed = min(ed, output_duration)
        if round(ed * 1000) <= round(st * 1000):
            continue
        label = _speaker_label(cue.speaker, speakers)
        result.append(f"{len(result) + 1}\n{_format_srt_ts(st)} --> {_format_srt_ts(ed)}\n{label}{cue.text}\n")
    return "\n".join(result)


def _speaker_label(speaker: str, speakers: set[str]) -> str:
    name = re.sub(r"^spk(\d+)$", r"说话人\1", speaker, flags=re.I)
    return f"[{name}] " if len(speakers) > 1 and name else ""


def parse_timed_text(text: str, duration: float) -> tuple[str, str]:
    groups = timed_cues(text, duration)
    if not groups:
        return "", ""
    speakers = {cue.speaker.lower() for cue in groups if cue.speaker}
    body = ["# 音频字幕 (SRT 时间轴)\n"]
    for i, cue in enumerate(groups, 1):
        label = _speaker_label(cue.speaker, speakers)
        body.extend([str(i), f"{_format_srt_ts(cue.start)} --> {_format_srt_ts(cue.end)}", f"{label}{cue.text}\n"])
    return "\n".join(body), "\n".join(cue.text for cue in groups)


def insert_timed_gap(text: str, duration: float, at: float, delta: float) -> str:
    """Shift later cues, extend spanning cues, and leave a cue ending at the insertion untouched."""
    cues = timed_cues(text, duration)
    speakers = {cue.speaker.lower() for cue in cues if cue.speaker}
    lines = []
    for i, cue in enumerate(cues, 1):
        st = cue.start + (delta if cue.start >= at else 0)
        end = cue.end + (delta if cue.end > at else 0)
        label = _speaker_label(cue.speaker, speakers)
        lines.append(f"{i}\n{_format_srt_ts(st)} --> {_format_srt_ts(end)}\n{label}{cue.text}\n")
    return "\n".join(lines)
