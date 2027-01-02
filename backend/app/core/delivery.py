"""Only measured file attributes belong in the delivery report."""

import math
import re
from typing import Any


def file_summary(output: dict[str, Any]) -> str:
    labels = []
    w, h = output.get("width"), output.get("height")
    if type(w) is int and type(h) is int and w > 0 and h > 0:
        labels.append(f"{w}×{h} 像素")
    duration = output.get("duration_sec")
    if type(duration) in (int, float) and 0 < duration < 10**9 and math.isfinite(duration):
        labels.append(f"{duration:g} 秒")
    if output.get("has_audio") is False:
        labels.append("无音轨")
    elif output.get("has_audio") is True:
        if output.get("has_audio_signal") is False:
            labels.append("有静音音轨")
        elif output.get("has_audio_signal") is True:
            labels.append(
                "视频仍含声音，可在视频工坊导出无音轨副本" if output.get("audio_mismatch") else "有音轨且含声音"
            )
        else:
            labels.append("有音轨，声音未核实")
    return "，".join(labels)


def delivery_reply(reply: str, files: list[tuple[str, str]]) -> str:
    """Keep creative feedback, replace speculative technical claims with file facts."""
    if not files:
        return reply
    # Review may include several different outputs. Never assign a preview size
    # or the audio state of one item to another by proximity.
    technical = re.compile(
        r"\d{2,5}\s*[xX×*]\s*\d{2,5}|\d{2,5}\s*(?:px|像素)|音轨|音軌|[静靜]音(?!感)|[无無][声聲](?!的|胜|勝)|仍含声音|"
        r"(?:没[有检测到]*|无|未[听检识发现别出到测]*)(?:声音|音频|语音|人声|对白)|"
        r"\b(?:silent|muted|no (?:sound|speech|audio|voices?)|audio tracks?)\b",
        re.I,
    )

    def claim(text: str) -> bool:
        # A title such as 《无声》 is not a statement about the delivered track.
        text = re.sub(r"《[^》\n]{1,120}》", "", text)
        return bool(technical.search(text))

    if not claim(reply) and not any("仍含声音" in desc for _, desc in files):
        return reply
    kept = []
    for sentence in re.split(r"(?<=[。！？!?；;\n])|(?<=\. )", reply):
        if not claim(sentence):
            kept.append(sentence)
            continue
        # Keep adjacent creative feedback, partial failures and cost notes.
        text = sentence.rstrip("。！？!?；;. \n")
        clauses = re.split(r"(?<=[，,])", text)
        remaining = "".join(part for part in clauses if not claim(part)).rstrip("，, ")
        if remaining.strip():
            kept.append(remaining + sentence[len(text) :])
    body = "".join(kept).strip()
    lines = [body] if body else []
    for label, desc in files:
        title = re.sub(r"[\x00-\x1f\[\]<>*_\x60#|]+", " ", label).strip()[:80] or "作品"
        lines.append(f"{title} · {desc or '已生成'}")
    return "\n".join(lines)
