"""Resolve media references without loading files or invoking any model."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from app.agents.execution_scope import bind_scope, current_scope
from app.models.canvas import CanvasNode

DEFAULT_GENERIC_TITLES = frozenset(
    {
        "图片",
        "文本",
        "视频",
        "音频",
        "新建图片",
        "新建文本",
        "新建视频",
        "新建音频",
        "未命名",
        "image",
        "text",
        "video",
        "audio",
    }
)


def _is_generic_upload_summary(node: CanvasNode) -> bool:
    summary = (getattr(node, "summary", None) or "").strip()
    if not summary:
        return True
    return summary.startswith(("上传素材", "本地上传", "Uploaded"))


_REVIEW = re.compile(
    r"审阅|审片|检查画布|看看当前画布|看看画布|整体检查|全局检查|巡检|验收画布|复盘画布"
    r"|(?<![a-z0-9_])(?:review|critique)(?![a-z0-9_])",
    re.I,
)


def is_review_request(prompt: str, *, steer: bool = False) -> bool:
    return bool(prompt and (_REVIEW.search(prompt) or (steer and ("质检" in prompt or "检查画面" in prompt))))


_CJK_NUMERALS = frozenset("一二三四五六七八九十百零")


def _find_title_mention_spans(
    prompt_text: str,
    title: str,
    *,
    claimed_mask: list[bool],
    allow_prose: bool,
) -> list[tuple[int, int]]:
    """Find non-overlapping case-insensitive `@Title` / `[Title]` (or prose) spans with right-boundary check."""
    if not prompt_text or not title:
        return []
    low_prompt = prompt_text.lower()
    low_title = title.lower()
    hits: list[tuple[int, int]] = []
    last_ch = low_title[-1]
    ends_alnum = last_ch.isascii() and (last_ch.isalnum() or last_ch == "_")
    ends_cjk_num = last_ch in _CJK_NUMERALS

    def _right_boundary_ok(end_pos: int) -> bool:
        if end_pos >= len(low_prompt):
            return True
        nxt = low_prompt[end_pos]
        if nxt.isascii() and (nxt.isalnum() or nxt == "_"):
            return False
        if ends_alnum and nxt in _CJK_NUMERALS:
            return False
        if ends_cjk_num and nxt in _CJK_NUMERALS:
            return False
        return True

    # 1. Bracketed `[Title]` (exact right bracket boundary)
    br_pat = f"[{low_title}]"
    idx = low_prompt.find(br_pat)
    while idx >= 0:
        end_i = idx + len(br_pat)
        if not any(claimed_mask[idx:end_i]):
            hits.append((idx, end_i))
        idx = low_prompt.find(br_pat, idx + 1)

    # 2. `@Title` mention with right-boundary check (so `@分镜10` never false-matches `@分镜1`)
    at_pat = f"@{low_title}"
    idx = low_prompt.find(at_pat)
    while idx >= 0:
        end_i = idx + len(at_pat)
        if _right_boundary_ok(end_i) and not any(claimed_mask[idx:end_i]):
            hits.append((idx, end_i))
        idx = low_prompt.find(at_pat, idx + 1)

    # 3. Prose mention (`len >= 3` and non-generic) with right & left alnum boundary check
    if allow_prose:
        idx = low_prompt.find(low_title)
        while idx >= 0:
            end_i = idx + len(low_title)
            left_ok = True
            if idx > 0 and low_title[0].isascii() and (low_title[0].isalnum() or low_title[0] == "_"):
                prev = low_prompt[idx - 1]
                if prev.isascii() and (prev.isalnum() or prev == "_"):
                    left_ok = False
            if left_ok and _right_boundary_ok(end_i) and not any(claimed_mask[idx:end_i]):
                hits.append((idx, end_i))
            idx = low_prompt.find(low_title, idx + 1)

    return hits


def _node_in_viewport(nd: CanvasNode, vp: dict[str, float] | None) -> bool:
    if not vp:
        return False
    vx1 = float(vp.get("x", -1e9))
    vy1 = float(vp.get("y", -1e9))
    vx2 = vx1 + float(vp.get("w", 1400))
    vy2 = vy1 + float(vp.get("h", 900))
    nx1, ny1 = float(nd.position_x), float(nd.position_y)
    nx2 = nx1 + float(nd.width or 272)
    ny2 = ny1 + float(nd.height or 255)
    return bool(nx2 >= vx1 and nx1 <= vx2 and ny2 >= vy1 and ny1 <= vy2)


def _node_sort_ts(nd: CanvasNode) -> float:
    dt = getattr(nd, "updated_at", None) or getattr(nd, "created_at", None)
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC).timestamp()
        return dt.astimezone(UTC).timestamp()
    return 0.0


def select_referenced_media_nodes(
    *,
    all_nodes: list[CanvasNode],
    selected_node_ids: list[str],
    prompt_text: str = "",
    viewport_rect: dict[str, float] | None = None,
    spatial_annotations: Sequence[dict[str, Any]] | None = None,
    deps: Any = None,
    notices: list[str] | None = None,
    steer: bool = False,
    has_other_targets: bool = False,
) -> list[CanvasNode]:
    """Identify media nodes referenced via selection, longest-first `@title` mention, `/review` fallback, or upload."""
    eff_vp = viewport_rect if viewport_rect is not None else getattr(deps, "viewport_rect", None)
    eff_anns = spatial_annotations if spatial_annotations is not None else getattr(deps, "spatial_annotations", None)
    alias_reg = getattr(deps, "aliases", None)
    direct = list(dict.fromkeys(str(s).strip() for s in selected_node_ids if str(s or "").strip()))
    selected = set(direct)
    for ann in eff_anns or ():
        if not isinstance(ann, dict):
            continue
        targets = ann.get("target_node_ids")
        raw_ids = [ann.get(k) for k in ("source_node_id", "target_node_id", "node_id")]
        if isinstance(targets, (list, tuple, set)):
            raw_ids.extend(targets)
        for raw in raw_ids:
            target = str(raw or "").strip()
            if not target:
                continue
            if alias_reg is not None and hasattr(alias_reg, "resolve"):
                target = alias_reg.resolve(target) or target
            if target not in selected:
                selected.add(target)
                direct.append(target)

    scope = bind_scope(prompt_text, all_nodes, selected, eff_anns or (), getattr(deps, "turn_binding", None))
    if deps is not None:
        scope.excluded.update(current_scope(deps).excluded)
    if scope.text_references_only or (deps is not None and current_scope(deps).text_references_only):
        return []
    media = {
        n.id: n
        for n in all_nodes
        if n.id not in scope.excluded and n.node_type in ("image", "video", "audio") and (n.output or {}).get("url")
    }
    picked = {key: media[key] for key in direct if key in media}
    review = is_review_request(prompt_text, steer=steer)
    matched_titles = {(n.title or "").strip().lower() for n in all_nodes if n.id in selected}
    if review and selected:
        groups = {
            n.id: n.config
            for n in all_nodes
            if n.id in selected and isinstance(getattr(n, "config", None), dict) and n.config.get("is_group")
        }
        for key in direct:
            members = (groups.get(key) or {}).get("member_node_ids")
            if not isinstance(members, list):
                continue
            for member in members:
                if isinstance(member, str) and member in media:
                    picked[member] = media[member]

    # Explicit title mentions outrank prose. Prefer bound IDs over every other
    # member of a same-title set, even when the bound item is newest.
    if prompt_text and media:
        low = prompt_text.lower()
        mask = [False] * len(low)
        titles: dict[str, list[CanvasNode]] = {}
        for node in media.values():
            title = (node.title or "").strip().lower()
            if title:
                titles.setdefault(title, []).append(node)
        matches: list[tuple[bool, int, str]] = []
        # A selected text or group title may contain a shorter media title.
        # Reserve its span too, so “@月球表面文案” cannot load “月球表面”.
        for title in sorted(dict.fromkeys([*titles, *sorted(matched_titles)]), key=len, reverse=True):
            spans = _find_title_mention_spans(
                low, title, claimed_mask=mask, allow_prose=len(title) >= 3 and title not in DEFAULT_GENERIC_TITLES
            )
            for start, end in spans:
                mask[start:end] = [True] * (end - start)
            if spans and title in titles:
                prose, pos = min((low[start] not in "@[", start) for start, _ in spans)
                matches.append((prose, pos, title))
        for _, _, title in sorted(matches):
            nodes = titles[title]
            if title not in matched_titles and not any(n.id in picked for n in nodes):
                for node in nodes:
                    picked[node.id] = node

    has_target = bool(
        selected
        or eff_anns
        or re.search(r"@[^\s@\[\],，。！？；：]+|\[[^\[\]]+\]", prompt_text or "")
        or has_other_targets
    )
    if not picked and not has_target and not scope.excluded:
        if review:
            done = [(i, n) for i, n in enumerate(media.values()) if n.status == "done"]
            done.sort(key=lambda pair: (not _node_in_viewport(pair[1], eff_vp), -_node_sort_ts(pair[1]), -pair[0]))
            return [n for _, n in done[:4]]
        uploads = [
            n for n in media.values() if not (n.output or {}).get("media_caption") and _is_generic_upload_summary(n)
        ]
        if len(uploads) <= 2:
            return uploads

    if notices is not None and len(picked) > 16:
        notices.append(
            f"本轮匹配到 {len(picked)} 个媒体节点，首轮感知最多选择 16 个。其余节点请按需查看，不要声称已看完。"
        )
    return list(picked.values())[:16]
