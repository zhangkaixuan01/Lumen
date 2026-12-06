"""Stateless deterministic short aliases (`n0xxx` / `g0xxx`) and outgoing reply alias sanitizer."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from typing import Any

from app.models.canvas import CanvasNode

_BASE36_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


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
        self.ref_to_id: dict[str, str] = {}
        self.node_order: list[str] = []
        self.preferred_ids: list[str] = [str(x) for x in (preferred_ids or ()) if x]
        for nd in nodes:
            self.register_node(nd)
        if saved_refs:
            self.import_refs(saved_refs)

    def snapshot(self) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
        return (
            dict(self.id_to_alias),
            dict(self.alias_to_id),
            dict(self.id_to_title),
            dict(self.ref_to_id),
        )

    def restore(
        self, snap: tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]
    ) -> None:
        self.id_to_alias, self.alias_to_id, self.id_to_title, self.ref_to_id = (
            dict(snap[0]),
            dict(snap[1]),
            dict(snap[2]),
            dict(snap[3]),
        )
        self.node_order = list(self.id_to_title.keys())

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
        if node.id not in self.node_order:
            self.node_order.append(node.id)
        self.id_to_title[node.id] = (
            node.title or ("新建组" if is_group_node(node) else node.node_type)
        ).strip()
        if ref and ref.strip():
            self.ref_to_id[ref.strip()] = node.id
        return alias

    def bind_ref(self, ref: str | None, node_id: str) -> None:
        if ref and ref.strip() and node_id:
            self.ref_to_id[ref.strip()] = node_id

    def alias_of(self, node_id: str) -> str:
        return self.id_to_alias.get(node_id, node_id)

    def resolve(
        self,
        token: str | None,
        preferred_ids: Sequence[str] | None = None,
    ) -> str | None:
        if not token:
            return None
        clean = token.strip().lstrip("@").strip("[]")
        if not clean:
            return None
        if clean in self.ref_to_id:
            return self.ref_to_id[clean]
        if clean in self.alias_to_id:
            return self.alias_to_id[clean]
        if clean in self.id_to_alias:
            return clean
        matches = [nid for nid, title in self.id_to_title.items() if title == clean]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            match_set = set(matches)
            eff_pref = preferred_ids if preferred_ids is not None else self.preferred_ids
            for pid in eff_pref:
                pid_s = str(pid or "").strip()
                if pid_s in match_set:
                    return pid_s
            ordered_matches = [nid for nid in self.node_order if nid in match_set]
            return ordered_matches[-1] if ordered_matches else matches[-1]
        return None


_RAW_ALIAS_RE = re.compile(r"(?<![A-Za-z0-9_/-])([ng][0-9][0-9a-z]{3,7})(?![A-Za-z0-9_])")
_RAW_NOD_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])((?:nod|edg)_[A-Za-z0-9_-]{4,64})(?![A-Za-z0-9_-])"
)
_BRACKETED_EDG_RE = re.compile(r"\[edg_[A-Za-z0-9_-]{4,64}\]")
_COMBINED_ENTITY_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])(?:"
    r"(?P<raw_id>(?:nod|edg)_[A-Za-z0-9_-]{4,64})(?![A-Za-z0-9_-])"
    r"|(?P<alias>[ng][0-9][0-9a-z]{3,7})(?![A-Za-z0-9_])"
    r")"
)


def sanitize_reply_aliases_with_links(
    text: str, registry: AliasRegistry
) -> tuple[str, list[dict[str, Any]]]:
    """Sanitize internal aliases / raw IDs into `[Title]` and emit ordered `entity_links`."""
    if not text:
        return text, []

    src = _BRACKETED_EDG_RE.sub("", text)
    entity_links: list[dict[str, Any]] = []
    out_parts: list[str] = []
    last_end = 0

    for match in _COMBINED_ENTITY_TOKEN_RE.finditer(src):
        s, e = match.start(), match.end()
        if s < last_end:
            continue
        raw_id = match.group("raw_id")
        alias_tok = match.group("alias")

        if raw_id is not None:
            if raw_id.startswith("edg_"):
                out_parts.append(src[last_end:s])
                last_end = e
                continue
            nid = raw_id
            title = registry.id_to_title.get(nid)
            if not title:
                out_parts.append(src[last_end:s])
                last_end = e
                continue
        else:
            tok = alias_tok or ""
            nid = registry.alias_to_id.get(tok) or ""
            title = registry.id_to_title.get(nid) if nid else None
            if not nid or not title:
                out_parts.append(src[last_end:e])
                last_end = e
                continue

        wrap_s, wrap_e = s, e
        while (
            wrap_s > last_end
            and src[wrap_s - 1] == "["
            and wrap_e < len(src)
            and src[wrap_e] == "]"
        ):
            wrap_s -= 1
            wrap_e += 1

        out_parts.append(src[last_end:wrap_s])
        prefix_now = "".join(out_parts)
        bracketed_title = f"[{title}]"
        occ_idx = prefix_now.count(bracketed_title)
        entity_links.append({"title": title, "node_id": nid, "occ": occ_idx})
        out_parts.append(bracketed_title)
        last_end = wrap_e

    out_parts.append(src[last_end:])
    cleaned = "".join(out_parts)
    return cleaned, entity_links


def sanitize_reply_aliases(text: str, registry: AliasRegistry) -> str:
    """Ensure internal aliases (`n1a2`/`g3f1`) or raw `nod_...`/`edg_...` IDs never leak into user replies."""
    return sanitize_reply_aliases_with_links(text, registry)[0]
