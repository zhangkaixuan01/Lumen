"""Stateless deterministic short aliases (`n0xxx` / `g0xxx`) and outgoing reply alias sanitizer."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from datetime import UTC
from typing import Any

from app.models.canvas import CanvasNode

_BASE36_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _node_updated_ts(node: Any) -> float:
    dt = getattr(node, "updated_at", None) or getattr(node, "created_at", None)
    if dt is None:
        return 0.0
    if isinstance(dt, (int, float)):
        return float(dt)
    if hasattr(dt, "timestamp"):
        try:
            if getattr(dt, "tzinfo", None) is None:
                return float(dt.replace(tzinfo=UTC).timestamp())
            return float(dt.timestamp())
        except Exception:
            return 0.0
    return 0.0


def _to_base36(value: int, length: int = 8) -> str:
    chars: list[str] = []
    n = max(0, value)
    while n:
        n, rem = divmod(n, 36)
        chars.append(_BASE36_ALPHABET[rem])
    encoded = "".join(reversed(chars)) or "0"
    return encoded.rjust(length, "0")[:length]


def is_group_node(node: CanvasNode) -> bool:
    return bool(dict(node.config or {}).get("is_group"))


def compute_node_alias(node_id: str, *, is_group: bool = False, width: int = 4) -> str:
    """Generate a deterministic alias guaranteed to start with `[ng][0-9]` so English words never collide."""
    prefix = "g" if is_group else "n"
    digest = hashlib.blake2b(node_id.encode("utf-8"), digest_size=6).digest()
    lead_digit = str(digest[0] % 10)
    tail = _to_base36(int.from_bytes(digest[1:], "big"), length=8)
    tail_len = max(3, min(7, width - 1))
    return f"{prefix}{lead_digit}{tail[:tail_len]}"


class AliasRegistry:
    """Bidirectional resolver supporting short aliases (`n3a2`), batch `ref`s (`p1`), and raw IDs."""

    def __init__(
        self,
        nodes: Iterable[CanvasNode] = (),
        *,
        saved_refs: dict[str, str] | None = None,
        preferred_ids: Sequence[str] | None = None,
    ) -> None:
        self.id_to_alias: dict[str, str] = {}
        self.alias_to_id: dict[str, str] = {}
        self.id_to_title: dict[str, str] = {}
        self.title_to_ids: dict[str, list[str]] = {}
        self.id_to_updated_ts: dict[str, float] = {}
        self.ref_to_id: dict[str, str] = {}
        self.node_order: list[str] = []
        self.preferred_ids: list[str] = [str(x) for x in (preferred_ids or ()) if x]
        self._retired_alias_to_title: dict[str, str] = {}
        for nd in nodes:
            self.register_node(nd)
        if saved_refs:
            self.import_refs(saved_refs)

    def _rebuild_title_index(self) -> None:
        self.title_to_ids = {}
        ordered = [*self.node_order, *[nid for nid in self.id_to_title if nid not in self.node_order]]
        for nid in ordered:
            t = self.id_to_title.get(nid, "").strip()
            if t:
                bucket = self.title_to_ids.setdefault(t, [])
                if nid not in bucket:
                    bucket.append(nid)

    def snapshot(
        self,
    ) -> tuple[
        dict[str, str],
        dict[str, str],
        dict[str, str],
        dict[str, str],
        list[str],
        dict[str, float],
        dict[str, str],
    ]:
        return (
            dict(self.id_to_alias),
            dict(self.alias_to_id),
            dict(self.id_to_title),
            dict(self.ref_to_id),
            list(self.preferred_ids),
            dict(self.id_to_updated_ts),
            dict(self._retired_alias_to_title),
        )

    def restore(self, snap: tuple[Any, ...]) -> None:
        self.id_to_alias, self.alias_to_id, self.id_to_title, self.ref_to_id = (
            dict(snap[0]),
            dict(snap[1]),
            dict(snap[2]),
            dict(snap[3]),
        )
        if len(snap) >= 5 and snap[4] is not None:
            self.preferred_ids = [str(x) for x in snap[4] if x]
        if len(snap) >= 6 and isinstance(snap[5], dict):
            self.id_to_updated_ts = {str(k): float(v) for k, v in snap[5].items()}
        if len(snap) >= 7 and isinstance(snap[6], dict):
            self._retired_alias_to_title = {str(k): str(v) for k, v in snap[6].items()}
        else:
            self._retired_alias_to_title = {}
        self.node_order = list(self.id_to_title.keys())
        self._rebuild_title_index()

    def export_refs(self) -> dict[str, str]:
        return {k: v for k, v in self.ref_to_id.items() if v in self.id_to_alias}

    def import_refs(self, refs: dict[str, Any] | None) -> None:
        if not isinstance(refs, dict):
            return
        for k, v in refs.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs and vs in self.id_to_alias:
                self.ref_to_id[ks] = vs

    def register_node(self, node: CanvasNode, *, ref: str | None = None) -> str:
        if node.id in self.id_to_alias:
            alias = self.id_to_alias[node.id]
        else:
            grp = is_group_node(node)
            width = 4
            alias = compute_node_alias(node.id, is_group=grp, width=width)
            while alias in self.alias_to_id and self.alias_to_id[alias] != node.id and width < 8:
                width += 1
                alias = compute_node_alias(node.id, is_group=grp, width=width)
            self.id_to_alias[node.id] = alias
            self.alias_to_id[alias] = node.id
        self._retired_alias_to_title.pop(alias, None)
        if node.id not in self.node_order:
            self.node_order.append(node.id)
        old_title = self.id_to_title.get(node.id)
        new_title = (
            node.title or ("新建组" if is_group_node(node) else node.node_type)
        ).strip()
        self.id_to_title[node.id] = new_title
        if old_title and old_title != new_title and old_title in self.title_to_ids:
            rem = [nid for nid in self.title_to_ids[old_title] if nid != node.id]
            if rem:
                self.title_to_ids[old_title] = rem
            else:
                self.title_to_ids.pop(old_title, None)
        if new_title:
            bucket = self.title_to_ids.setdefault(new_title, [])
            if node.id not in bucket:
                bucket.append(node.id)
        ts = _node_updated_ts(node)
        if ts > 0.0 or node.id not in self.id_to_updated_ts:
            self.id_to_updated_ts[node.id] = ts
        if ref and ref.strip():
            self.ref_to_id[ref.strip()] = node.id
        return alias

    def bind_ref(self, ref: str | None, node_id: str) -> None:
        if ref and ref.strip() and node_id:
            self.ref_to_id[ref.strip()] = node_id

    def unregister_node(self, node_id: str) -> None:
        """Remove a deleted or ungrouped node ID from all internal alias, title, ref, and preference maps."""
        nid = str(node_id or "").strip()
        if not nid:
            return
        old_alias = self.id_to_alias.get(nid)
        old_aliases = [k for k, v in self.alias_to_id.items() if v == nid]
        old_title_val = (self.id_to_title.get(nid) or "").strip()
        if old_title_val:
            if old_alias:
                self._retired_alias_to_title[old_alias] = old_title_val
            for al_k in old_aliases:
                self._retired_alias_to_title[al_k] = old_title_val
        self.id_to_alias.pop(nid, None)
        if old_alias and self.alias_to_id.get(old_alias) == nid:
            self.alias_to_id.pop(old_alias, None)
        for al_k in old_aliases:
            self.alias_to_id.pop(al_k, None)
        old_title = self.id_to_title.pop(nid, None)
        if old_title and old_title in self.title_to_ids:
            rem = [x for x in self.title_to_ids[old_title] if x != nid]
            if rem:
                self.title_to_ids[old_title] = rem
            else:
                self.title_to_ids.pop(old_title, None)
        for t_k in list(self.title_to_ids.keys()):
            if nid in self.title_to_ids[t_k]:
                rem = [x for x in self.title_to_ids[t_k] if x != nid]
                if rem:
                    self.title_to_ids[t_k] = rem
                else:
                    self.title_to_ids.pop(t_k, None)
        self.id_to_updated_ts.pop(nid, None)
        for r_k in [k for k, v in self.ref_to_id.items() if v == nid]:
            self.ref_to_id.pop(r_k, None)
        if nid in self.node_order:
            self.node_order = [x for x in self.node_order if x != nid]
        if nid in self.preferred_ids:
            self.preferred_ids = [x for x in self.preferred_ids if x != nid]

    def alias_of(self, node_id: str) -> str:
        return self.id_to_alias.get(node_id, node_id)

    def resolve(
        self,
        token: str | None,
        preferred_ids: Sequence[str] | None = None,
    ) -> str | None:
        if not token:
            return None
        raw_clean = token.strip()
        clean = (
            raw_clean.strip("[]「」【】\"'“”‘’")
            .lstrip("@")
            .strip("[]「」【】\"'“”‘’")
            .strip()
        )
        if not clean:
            return None
        for cand in (clean, raw_clean) if raw_clean != clean else (clean,):
            if cand in self.ref_to_id:
                return self.ref_to_id[cand]
            if cand in self.alias_to_id:
                return self.alias_to_id[cand]
            if cand in self.id_to_alias:
                return cand
        matches = [nid for nid, title in self.id_to_title.items() if title == clean]
        if not matches and raw_clean != clean:
            matches = [nid for nid, title in self.id_to_title.items() if title == raw_clean]
        if not matches:
            clean_low = clean.lower()
            matches = [
                nid for nid, title in self.id_to_title.items() if title.lower() == clean_low
            ]
        if not matches:
            norm_clean = normalize_title_match_key(clean)
            if norm_clean:
                matches = [
                    nid
                    for nid, title in self.id_to_title.items()
                    if normalize_title_match_key(title) == norm_clean
                ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            match_set = set(matches)
            eff_pref = [*(preferred_ids or ()), *self.preferred_ids]
            for pid in eff_pref:
                pid_s = str(pid or "").strip()
                if pid_s in match_set:
                    return pid_s
            order_idx = {nid: idx for idx, nid in enumerate(self.node_order)}
            return max(
                matches,
                key=lambda nid: (self.id_to_updated_ts.get(nid, 0.0), order_idx.get(nid, -1)),
            )
        return None


_RAW_ALIAS_RE = re.compile(r"(?<![A-Za-z0-9_/-])([ng][0-9][0-9a-z]{3,7})(?![A-Za-z0-9_])")
_RAW_NOD_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])((?:nod|edg)_[A-Za-z0-9_-]{4,64})(?![A-Za-z0-9_-])"
)
_BRACKETED_EDG_RE = re.compile(r"\[edg_[A-Za-z0-9_-]{4,64}\]")
_STL_ID_BODY_PAT = (
    r"(?:xxx|(?=[A-Za-z0-9_-]{4,56}(?![A-Za-z0-9_-]))[A-Za-z_-]{0,55}[0-9][A-Za-z0-9_-]{0,55})"
)
_PAREN_STL_ID_RE = re.compile(
    r"[ \t]*[（(](?:"
    rf"\s*(?:style_id\s*[:=]\s*)?`stl_{_STL_ID_BODY_PAT}(?!\.[A-Za-z0-9]{{2,5}}\b)`\s*"
    rf"|\s*(?:style_id\s*[:=]\s*)?stl_{_STL_ID_BODY_PAT}(?!\.[A-Za-z0-9]{{2,5}}\b)\s*"
    r")[）)]",
    re.IGNORECASE,
)
_STANDALONE_STL_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_/:.?&=-])(?:"
    rf"\[\s*stl_{_STL_ID_BODY_PAT}(?!\.[A-Za-z0-9]{{2,5}}\b)\s*\]"
    rf"|`stl_{_STL_ID_BODY_PAT}(?!\.[A-Za-z0-9]{{2,5}}\b)`"
    rf"|stl_{_STL_ID_BODY_PAT}(?!\.[A-Za-z0-9]{{2,5}}\b)(?![A-Za-z0-9_-])"
    r")",
    re.IGNORECASE,
)
_COMBINED_ENTITY_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])(?:"
    r"(?P<raw_id>(?:nod|edg)_[A-Za-z0-9_-]{4,64})(?![A-Za-z0-9_-])"
    r"|(?P<alias>[ng][0-9][0-9a-z]{3,7})(?![A-Za-z0-9_])"
    r")"
)
_BRACKETED_TITLE_RE = re.compile(r"\[([^\[\]\r\n]+)\](?!\(\s*(?:https?://|mailto:|/))")
_TITLE_DOT_RE = re.compile(r"[·•・‧∙]")
_TITLE_WS_RE = re.compile(r"\s+")
_TITLE_PUNCT_WS_RE = re.compile(r"\s*([()\[\]·:,])\s*")
_AT_TITLE_PUNCT_WS_RE = re.compile(r"\s*([·•・‧∙()（）【】\[\]:：,，])\s*")


def normalize_title_match_key(raw: str) -> str:
    """Normalize full-width/half-width brackets, middle dots & whitespace for resilient title matching."""
    s = (raw or "").strip()
    if not s:
        return ""
    s = (
        s.replace("（", "(")
        .replace("）", ")")
        .replace("【", "[")
        .replace("】", "]")
        .replace("：", ":")
        .replace("，", ",")
        .replace("\u3000", " ")
    )
    s = _TITLE_DOT_RE.sub("·", s)
    s = _TITLE_WS_RE.sub(" ", s)
    s = _TITLE_PUNCT_WS_RE.sub(r"\1", s)
    return s.strip().lower()


def _build_tolerant_at_title_pattern(titles: list[str]) -> re.Pattern[str] | None:
    """Build a regex matching `@<title>` allowing full/half-width brackets, dot/comma variants & spacing."""
    collapsed_titles = sorted(
        (
            collapsed
            for raw_title in titles
            if (collapsed := _AT_TITLE_PUNCT_WS_RE.sub(r"\1", (raw_title or "").strip()))
        ),
        key=lambda t: (-len(t), t),
    )
    parts: list[str] = []
    seen_parts: set[str] = set()
    for title in collapsed_titles:
        buf: list[str] = []
        i = 0
        n = len(title)
        while i < n:
            ch = title[i]
            lead_ws = r"[ \t]*" if i > 0 else ""
            trail_ws = r"[ \t]*" if i < n - 1 else ""
            if ch in ("(", "（"):
                buf.append(f"{lead_ws}[（(]{trail_ws}")
            elif ch in (")", "）"):
                buf.append(f"{lead_ws}[）)]{trail_ws}")
            elif ch in ("[", "【"):
                buf.append(f"{lead_ws}[【\\[]{trail_ws}")
            elif ch in ("]", "】"):
                buf.append(f"{lead_ws}[】\\]]{trail_ws}")
            elif ch in ("·", "•", "・", "‧", "∙"):
                buf.append(f"{lead_ws}[·•・‧∙]{trail_ws}")
            elif ch in (":", "："):
                buf.append(f"{lead_ws}[:：]{trail_ws}")
            elif ch in (",", "，"):
                buf.append(f"{lead_ws}[,，]{trail_ws}")
            elif ch.isspace():
                while i + 1 < n and title[i + 1].isspace():
                    i += 1
                buf.append(r"[ \t]+")
            else:
                buf.append(re.escape(ch))
            i += 1
        pat = "".join(buf)
        if pat and pat not in seen_parts:
            seen_parts.add(pat)
            parts.append(pat)
    if not parts:
        return None
    return re.compile(r"(?<![A-Za-z0-9._%+-])@(" + "|".join(parts) + r")", re.IGNORECASE)


def sanitize_reply_aliases_with_links(
    text: str, registry: AliasRegistry
) -> tuple[str, list[dict[str, Any]]]:
    """Sanitize internal aliases / raw IDs into `[Title]` and emit ordered 0-based `entity_links`."""
    if not text:
        return text, []

    src = _BRACKETED_EDG_RE.sub("", text)
    if "stl_" in src.lower():
        src = _PAREN_STL_ID_RE.sub("", src)
        src = _STANDALONE_STL_ID_RE.sub("该风格卡", src)
    out_parts: list[str] = []
    pass1_span_to_nid: dict[tuple[int, int], str] = {}
    cur_len = 0
    last_end = 0

    for match in _COMBINED_ENTITY_TOKEN_RE.finditer(src):
        s, e = match.start(), match.end()
        if s < last_end:
            continue
        raw_id = match.group("raw_id")
        alias_tok = match.group("alias")

        if raw_id is not None:
            if raw_id.startswith("edg_"):
                seg = src[last_end:s]
                out_parts.append(seg)
                cur_len += len(seg)
                last_end = e
                continue
            nid = raw_id
            title = registry.id_to_title.get(nid)
            if not title:
                wrap_s, wrap_e = s, e
                while (
                    wrap_s > last_end
                    and src[wrap_s - 1] == "["
                    and wrap_e < len(src)
                    and src[wrap_e] == "]"
                ):
                    wrap_s -= 1
                    wrap_e += 1
                seg = src[last_end:wrap_s]
                out_parts.append(seg)
                cur_len += len(seg)
                fallback_lbl = "该节点"
                out_parts.append(fallback_lbl)
                cur_len += len(fallback_lbl)
                last_end = wrap_e
                continue
        else:
            tok = alias_tok or ""
            nid = registry.alias_to_id.get(tok) or ""
            title = registry.id_to_title.get(nid) if nid else None
            if not nid or not title:
                retired_title = getattr(registry, "_retired_alias_to_title", {}).get(tok)
                if retired_title:
                    wrap_s, wrap_e = s, e
                    while (
                        wrap_s > last_end
                        and src[wrap_s - 1] == "["
                        and wrap_e < len(src)
                        and src[wrap_e] == "]"
                    ):
                        wrap_s -= 1
                        wrap_e += 1
                    if (
                        wrap_s > last_end
                        and src[wrap_s - 1] == "「"
                        and wrap_e < len(src)
                        and src[wrap_e] == "」"
                    ):
                        wrap_s -= 1
                        wrap_e += 1
                    seg = src[last_end:wrap_s]
                    out_parts.append(seg)
                    cur_len += len(seg)
                    emitted_retired = f"「{retired_title}」"
                    out_parts.append(emitted_retired)
                    cur_len += len(emitted_retired)
                    last_end = wrap_e
                    continue
                seg = src[last_end:e]
                out_parts.append(seg)
                cur_len += len(seg)
                last_end = e
                continue

        wrap_s, wrap_e = s, e
        matched_brackets = False
        while (
            wrap_s > last_end
            and src[wrap_s - 1] == "["
            and wrap_e < len(src)
            and src[wrap_e] == "]"
        ):
            wrap_s -= 1
            wrap_e += 1
            matched_brackets = True

        seg = src[last_end:wrap_s]
        out_parts.append(seg)
        cur_len += len(seg)
        if (
            not matched_brackets
            and wrap_s == 0
            and wrap_e < len(src)
            and src[wrap_e] == "]"
        ):
            # Streaming boundary case: prior chunk already flushed `[` and held back the alias/ID,
            # leaving `n1a2]` at index 0 of this chunk — emit `Title]` so stream stays `[Title]`.
            wrap_e += 1
            emitted = f"{title}]"
            out_parts.append(emitted)
            cur_len += len(emitted)
        else:
            if (
                not matched_brackets
                and wrap_s > last_end
                and src[wrap_s - 1] == "["
                and wrap_e == len(src)
            ):
                # Trailing `[n1a2` without closing `]` — absorb leading `[` to avoid `[[Title]`.
                out_parts[-1] = seg[:-1]
                cur_len -= 1
            bracketed_title = f"[{title}]"
            pass1_span_to_nid[(cur_len, cur_len + len(bracketed_title))] = nid
            out_parts.append(bracketed_title)
            cur_len += len(bracketed_title)
        last_end = wrap_e

    out_parts.append(src[last_end:])
    cleaned = "".join(out_parts)

    known_titles: dict[str, list[str]] = dict(registry.title_to_ids)
    for nid, t in registry.id_to_title.items():
        ts = (t or "").strip()
        if ts and ts not in known_titles:
            known_titles[ts] = [nid]

    if not known_titles:
        return cleaned, []

    norm_to_canonical: dict[str, str] = {}
    for kt in known_titles:
        nk = normalize_title_match_key(kt)
        if nk and nk not in norm_to_canonical:
            norm_to_canonical[nk] = kt

    sorted_known = sorted(known_titles.keys(), key=len, reverse=True)
    bracket_titles = [t for t in sorted_known if "[" in t or "]" in t]
    if bracket_titles:
        pill_re = re.compile(
            r"\[\s*("
            + "|".join(re.escape(t) for t in bracket_titles)
            + r"|[^\[\]\r\n]+)\s*\](?!\(\s*(?:https?://|mailto:|/))",
            re.IGNORECASE,
        )
    else:
        pill_re = _BRACKETED_TITLE_RE

    at_title_re = _build_tolerant_at_title_pattern(sorted_known) if "@" in cleaned else None

    def _resolve_canonical_title(raw_tok: str) -> str | None:
        s = (raw_tok or "").strip()
        if not s:
            return None
        if s in known_titles:
            return s
        stripped = s[1:].strip() if s.startswith("@") else s
        if stripped in known_titles:
            return stripped
        nk = normalize_title_match_key(stripped)
        if nk and nk in norm_to_canonical:
            return norm_to_canonical[nk]
        return None

    entity_links: list[dict[str, Any]] = []
    occ_by_title: dict[str, int] = {}
    at_matched_titles: list[tuple[str, str]] = []

    def _normalize_at_segment(seg: str) -> str:
        if not at_title_re or "@" not in seg:
            return seg

        def _repl_at(am: re.Match[str]) -> str:
            raw_at = am.group(1).strip()
            canon_at = _resolve_canonical_title(raw_at)
            if not canon_at:
                return am.group(0)
            nid_at = registry.resolve(canon_at) or (known_titles.get(canon_at) or [""])[0]
            if nid_at:
                at_matched_titles.append((canon_at, nid_at))
            return f"@{canon_at}"

        return at_title_re.sub(_repl_at, seg)

    norm_parts: list[str] = []
    scan_end = 0
    for m in pill_re.finditer(cleaned):
        raw_seg = cleaned[scan_end : m.start()]
        norm_parts.append(_normalize_at_segment(raw_seg))
        scan_end = m.end()

        span_key = (m.start(), m.end())
        raw_inner = m.group(1).strip()
        canon_title = _resolve_canonical_title(raw_inner)
        if not canon_title:
            norm_parts.append(m.group(0))
            continue

        nid = pass1_span_to_nid.get(span_key) or registry.resolve(canon_title) or ""
        if not nid:
            norm_parts.append(m.group(0))
            continue

        norm_parts.append(f"[{canon_title}]")
        occ_idx = occ_by_title.get(canon_title, 0)
        occ_by_title[canon_title] = occ_idx + 1
        entity_links.append({"title": canon_title, "node_id": nid, "occ": occ_idx})

    norm_parts.append(_normalize_at_segment(cleaned[scan_end:]))
    cleaned = "".join(norm_parts)

    # Emit fallback `entity_links` for `@title` mentions that had no bracketed `[title]` link
    seen_at_titles: set[str] = set()
    for canon_at, nid_at in at_matched_titles:
        if canon_at in occ_by_title or canon_at in seen_at_titles:
            continue
        seen_at_titles.add(canon_at)
        entity_links.append({"title": canon_at, "node_id": nid_at, "occ": 0})

    return cleaned, entity_links


def sanitize_reply_aliases(text: str, registry: AliasRegistry) -> str:
    """Ensure internal aliases (`n1a2`/`g3f1`) or raw `nod_...`/`edg_...` IDs never leak into user replies."""
    return sanitize_reply_aliases_with_links(text, registry)[0]
