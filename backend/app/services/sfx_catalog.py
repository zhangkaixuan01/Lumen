"""Built-in SFX catalog (``app/assets/sfx/catalog.json``) — lookup, search & safe path resolution.

Audio files are generated offline & reproducibly by ``backend/scripts/generate_builtin_sfx.py``.
IDs are strict whitelisted tokens (``^[a-z0-9_]{2,48}$``); URIs use the ``sfx://<id>`` scheme.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from app.services.timeline_spec import SfxRefInfo

logger = logging.getLogger(__name__)

SFX_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "sfx"
SFX_CATALOG_PATH = SFX_ASSETS_DIR / "catalog.json"
SFX_URI_PREFIX = "sfx://"
SFX_ID_RE = re.compile(r"^[a-z0-9_]{2,48}$")
_FILENAME_RE = re.compile(r"^[a-z0-9_]{2,48}\.(mp3|m4a|wav|ogg)$")
SFX_CATEGORIES: tuple[str, ...] = ("transition", "impact", "riser", "ui", "accent", "ambience")
SFX_CATEGORY_LABELS: dict[str, str] = {
    "transition": "转场",
    "impact": "冲击",
    "riser": "拉升",
    "ui": "界面",
    "accent": "点缀",
    "ambience": "环境",
}
SFX_MEDIA_TYPES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}


@dataclass
class SfxEntry:
    sfx_id: str
    uri: str
    title: str
    category: str
    duration_sec: float
    tags: list[str] = field(default_factory=list)
    quality_tier: str = "synth_good"
    filename: str = ""
    license: str = "generated-internal"


_CACHE_LOCK = threading.Lock()
_CATALOG: list[SfxEntry] | None = None
_BY_ID: dict[str, SfxEntry] = {}


def _parse_entry(raw: Any) -> SfxEntry | None:
    if not isinstance(raw, dict):
        return None
    sid = str(raw.get("sfx_id") or "").strip()
    filename = str(raw.get("filename") or "").strip()
    if not SFX_ID_RE.match(sid) or not _FILENAME_RE.match(filename):
        return None
    try:
        dur = float(raw.get("duration_sec") or 0.0)
    except (TypeError, ValueError):
        return None
    if not (dur > 0 and dur < 3600):
        return None
    tags = [str(t) for t in (raw.get("tags") or []) if isinstance(t, (str, int, float))][:32]
    return SfxEntry(
        sfx_id=sid,
        uri=SFX_URI_PREFIX + sid,
        title=str(raw.get("title") or sid)[:60],
        category=str(raw.get("category") or "accent"),
        duration_sec=round(dur, 3),
        tags=tags,
        quality_tier=str(raw.get("quality_tier") or "synth_good"),
        filename=filename,
        license=str(raw.get("license") or "generated-internal"),
    )


def load_catalog() -> list[SfxEntry]:
    """Load (and cache) the built-in catalog. Invalid entries are skipped; missing file → []."""
    global _CATALOG, _BY_ID
    with _CACHE_LOCK:
        if _CATALOG is not None:
            return list(_CATALOG)
        entries: list[SfxEntry] = []
        try:
            data = json.loads(SFX_CATALOG_PATH.read_text(encoding="utf-8"))
            items = data.get("items") if isinstance(data, dict) else data
            seen: set[str] = set()
            for raw in items or []:
                entry = _parse_entry(raw)
                if entry is None or entry.sfx_id in seen:
                    continue
                seen.add(entry.sfx_id)
                entries.append(entry)
        except FileNotFoundError:
            logger.warning("sfx_catalog: catalog.json not found at %s", SFX_CATALOG_PATH)
        except Exception as exc:
            logger.warning("sfx_catalog: failed to load catalog: %s", exc)
        _CATALOG = entries
        _BY_ID = {e.sfx_id: e for e in entries}
        return list(entries)


def clear_catalog_cache() -> None:
    global _CATALOG, _BY_ID
    with _CACHE_LOCK:
        _CATALOG = None
        _BY_ID = {}


def normalize_sfx_id(uri_or_id: str | None) -> str | None:
    """``"sfx://whoosh_fast_01"`` / ``"whoosh_fast_01"`` → bare id, or None when not whitelisted."""
    if not isinstance(uri_or_id, str):
        return None
    raw = uri_or_id.strip()
    if raw.startswith(SFX_URI_PREFIX):
        raw = raw[len(SFX_URI_PREFIX) :]
    if not SFX_ID_RE.match(raw):
        return None
    return raw


def resolve_sfx(uri_or_id: str) -> SfxEntry | None:
    sid = normalize_sfx_id(uri_or_id)
    if sid is None:
        return None
    load_catalog()
    return _BY_ID.get(sid)


def resolve_sfx_path(uri_or_id: str) -> Path | None:
    """Absolute path of the entry's audio file, guaranteed to live inside the SFX assets dir."""
    entry = resolve_sfx(uri_or_id)
    if entry is None or not _FILENAME_RE.match(entry.filename):
        return None
    base = SFX_ASSETS_DIR.resolve()
    try:
        candidate = (base / entry.filename).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(base) or not candidate.is_file():
        return None
    return candidate


def sfx_media_type(path: Path) -> str:
    return SFX_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def search_sfx(query: str = "", category: str | None = None, limit: int = 20) -> list[SfxEntry]:
    """Keyword search over id/title/tags/category (Chinese & English); empty query lists all."""
    entries = load_catalog()
    cat = (category or "").strip().lower() or None
    if cat:
        entries = [e for e in entries if e.category == cat]
    limit = max(1, min(int(limit or 20), 100))
    q = (query or "").strip().lower()
    if not q:
        return entries[:limit]
    tokens = [t for t in re.split(r"[\s,，、/|]+", q) if t]
    if not tokens:
        return entries[:limit]
    scored: list[tuple[float, int, SfxEntry]] = []
    for idx, e in enumerate(entries):
        title = e.title.lower()
        tags = [t.lower() for t in e.tags]
        cat_label = SFX_CATEGORY_LABELS.get(e.category, "")
        score = 0.0
        for tok in tokens:
            s = 0.0
            if tok == e.sfx_id or tok == title:
                s = 10.0
            elif tok in tags:
                s = 6.0
            elif tok in title:
                s = 5.0
            elif any(tok in t for t in tags):
                s = 3.0
            elif tok in e.sfx_id:
                s = 2.5
            elif tok == e.category or tok in cat_label:
                s = 2.0
            elif len(tok) >= 2 and any(ch in title for ch in tok if not ch.isascii()):
                s = 0.5  # weak CJK character overlap
            score += s
        if score > 0:
            scored.append((score, idx, e))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [e for _s, _i, e in scored[:limit]]


def to_sfx_ref_info(entry: SfxEntry) -> SfxRefInfo:
    from app.services.timeline_spec import SfxRefInfo  # lazy: owned by timeline_spec (W1)

    return SfxRefInfo(sfx_id=entry.uri, title=entry.title, duration_sec=entry.duration_sec)


def sfx_entry_to_api_dict(entry: SfxEntry) -> dict[str, Any]:
    return {
        "sfx_id": entry.sfx_id,
        "uri": entry.uri,
        "title": entry.title,
        "category": entry.category,
        "duration_sec": entry.duration_sec,
        "tags": list(entry.tags),
        "quality_tier": entry.quality_tier,
        "audio_url": f"/api/v1/sfx/{entry.sfx_id}/audio",
    }
