"""Reconcile explicit global palette choices with inherited defaults.

Only isolated palette declarations are eligible. A blue coat, a warm lamp or
a reference to a cool background is a local detail and must stay untouched.
"""

from __future__ import annotations

import re
from typing import Any

_WARM = r"(?:暖色调?|暖调)"
_COOL = r"(?:蓝灰(?:色调?|调)|冷色调?|冷调)"
_SEP = r"[\n，,。；;、|｜]"
_PALETTE = re.compile(
    rf"(^|{_SEP})([ \t]*(?:全局|整体|主色调|色调|风格|画面|调色|色彩|基调|prompt)?[ \t]*[:：]?[ \t]*)"
    rf"({_WARM}|{_COOL})(?=[ \t]*(?:$|{_SEP}))",
    re.I,
)


def resolve_visual_overrides(text: str, patch: dict[str, Any], *, visual: bool) -> dict[str, Any]:
    if not re.search(r"(?:例外|这(?:一)?(?:次|张|版)|整体|全局|色调)", text):
        return patch
    chosen = re.search(rf"(?:改为|改成|换为|换成|采用|用|调整为|调成|切换到)({_WARM}|{_COOL})(?=$|[\s，。！,；])", text)
    if not chosen or re.search(r"(?:不|别|无需|不用|不要|禁止)$", text[: chosen.start()]):
        return patch
    if re.search(_WARM, text) and re.search(_COOL, text):
        return patch
    positive = chosen[1]
    opposite = _COOL if re.fullmatch(_WARM, positive) else _WARM
    updated = dict(patch)
    for key in ("prompt", "text", "content"):
        value = patch.get(key)
        if not isinstance(value, str):
            continue
        if key != "prompt" and not re.search(r"(?:^|\n)\s*(?:提示词|prompt)\s*[:：]", value, re.I):
            continue
        if not visual and key == "prompt":
            continue

        # Avoid rewriting a free-standing negative prompt or quoted story text.
        def align(line: str) -> str:
            if re.search("负面|反向|禁止|不要|negative", line, re.I):
                return line
            return _PALETTE.sub(lambda m: m[1] + m[2] + positive if re.fullmatch(opposite, m[3]) else m[0], line)

        updated[key] = "\n".join(align(line) for line in value.split("\n"))
    return updated


def reconcile_palette_defaults(body: str, style: str, negative: str) -> tuple[str, str]:
    """Leave project settings intact. Omit only an unambiguous opposing default."""
    hits = [m[3] for m in _PALETTE.finditer(body)]
    if not hits:
        return style, negative
    warm = any(re.fullmatch(_WARM, tone) for tone in hits)
    cold = any(re.fullmatch(_COOL, tone) for tone in hits)
    if warm == cold:
        return style, negative
    opposite, chosen = (_COOL, _WARM) if warm else (_WARM, _COOL)

    def drop(value: str, conflict: str) -> str:
        return _PALETTE.sub(lambda m: "" if re.fullmatch(conflict, m[3]) else m[0], value).strip(" ，,。；;、|｜")

    return drop(style, opposite), drop(negative, chosen)
