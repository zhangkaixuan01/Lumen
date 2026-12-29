"""Find editable body spans while keeping the rest of the document byte-for-byte intact."""

import re

_MARK = re.compile(
    r"^[ \t]*(?:[①-⑩]|(?:\d{1,2}|[一二三四五六七八九十])(?:(?:\.(?!\d)|[、．)）])[ \t]*|(?=[｜| \t]|$)))"
    r"[ \t]*(?:[^。！？!?\n]{1,16}?[ \t]+[—–-][ \t]+)?"
)
_END = re.compile(r"[。！？!?]+[」』”’）】]*")
_PAIRS = {"「": "」", "『": "』", "“": "”", "‘": "’", '"': '"'}


def _body(value: str, start: int, end: int) -> tuple[int, int]:
    while start < end and value[start].isspace():
        start += 1
    while end > start and value[end - 1].isspace():
        end -= 1
    if start + 1 < end and _PAIRS.get(value[start]) == value[end - 1]:
        return start + 1, end - 1
    return start, end


def _spans(value: str, by_line: bool) -> list[tuple[int, int]]:
    rows = list(re.finditer(r"[^\r\n]+", value))
    rows = [r for r in rows if r[0].strip()]
    if by_line:
        return [r.span() for r in rows]
    items = []
    for i, row in enumerate(rows):
        mark = _MARK.match(row[0])
        if not mark:
            continue
        rest = row[0][mark.end() :]
        if not rest.strip() or rest.startswith(("｜", "|")):
            # A number or short label on its own precedes the actual copy.
            if len(rest) > 24 or i + 1 == len(rows) or _MARK.match(rows[i + 1][0]):
                continue
            items.append(_body(value, *rows[i + 1].span()))
        else:
            items.append(_body(value, row.start() + mark.end(), row.end()))
    if len(items) >= 2:
        return items
    spans = []
    for row in rows:
        start = row.start()
        for match in _END.finditer(value, start, row.end()):
            spans.append(_body(value, start, match.end()))
            start = match.end()
        if value[start : row.end()].strip():
            spans.append(_body(value, start, row.end()))
    return spans


def verify_body_change(old: str, new: str, selected: int | None, *, by_line: bool) -> None:
    if not old or old == new:
        return
    spans = _spans(old, by_line)
    index = len(spans) - 1 if selected is None else selected
    if 0 <= index < len(spans):
        start, end = spans[index]
        after = len(new) - (len(old) - end)
        if after > start and old[:start] == new[:start] and old[end:] == new[after:]:
            replacement = new[start:after]
            if (
                replacement.strip()
                and len(replacement.splitlines(keepends=True)) == 1
                and not replacement.endswith(("\n", "\r"))
                and (by_line or len(_spans(replacement, False)) == 1)
                and len(_spans(new, by_line)) == len(spans)
            ):
                return
    raise ValueError("本次仅修改指定句子，请逐字保留其余各行，包括标题、编号、换行和字数等附注。")
