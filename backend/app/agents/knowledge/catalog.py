"""In-process `<0.2ms` Dual-Axis Style & Media Format Knowledge Catalog, Search & Formatting."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from app.agents.context import _escape_memory_guidance_tags
from app.agents.knowledge.schema import (
    MAX_RENDERED_CARD_CHARS,
    STYLE_CATEGORIES,
    STYLE_CATEGORY_LABELS,
    StyleArchetypeCard,
    StyleCategory,
    StyleKind,
    normalize_style_category,
    validate_style_card_quality,
)

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)

STYLES_YAML_DIR = Path(__file__).resolve().parent / "styles"

EXPECTED_YAML_FILES: tuple[str, ...] = (
    "media_formats_showcase.yaml",
    "cinema_auteurs.yaml",
    "film_genres_doc.yaml",
    "animation_acg.yaml",
    "short_drama_social.yaml",
    "commercial_tvc.yaml",
    "fine_art_editorial.yaml",
)

FLEXIBLE_GUIDANCE_HEADER = (
    "【导演与媒介知识参考（柔性专业内功 · 严禁机械强套流水线 · 用户当轮显式要求永远第一优先；"
    "单图/单视频自由探索仅写当前节点提示词勿锁全局圣经；严禁在回复中向用户暴露英文 style_id）】"
)

_GENERIC_STYLE_LIST_QUERIES: frozenset[str] = frozenset(
    {
        "",
        "*",
        "all",
        "styles",
        "style",
        "formats",
        "format",
        "全部",
        "所有",
        "风格",
        "所有风格",
        "全部风格",
        "风格库",
        "知识库",
        "流派",
        "媒介",
        "体裁",
    }
)

_CATEGORY_BROWSE_QUERIES: dict[str, StyleCategory] = {
    "media_format": "media_format",
    "media_formats": "media_format",
    "展示媒介": "media_format",
    "剧作体裁与展示媒介": "media_format",
    "cinema_auteur": "cinema_auteur",
    "cinema_auteurs": "cinema_auteur",
    "director": "cinema_auteur",
    "directors": "cinema_auteur",
    "auteur": "cinema_auteur",
    "电影作者大师": "cinema_auteur",
    "导演大师": "cinema_auteur",
    "导演流派": "cinema_auteur",
    "film_genre": "film_genre",
    "film_genres": "film_genre",
    "film_genres_doc": "film_genre",
    "电影类型与纪实": "film_genre",
    "电影类型": "film_genre",
    "animation_acg": "animation_acg",
    "动漫番剧与潮玩": "animation_acg",
    "动画番剧": "animation_acg",
    "short_drama_social": "short_drama_social",
    "short_drama": "short_drama_social",
    "微短剧影调与社媒": "short_drama_social",
    "commercial_tvc": "commercial_tvc",
    "商业广告光学": "commercial_tvc",
    "fine_art_editorial": "fine_art_editorial",
    "fine_art": "fine_art_editorial",
    "美术史与摄影插画": "fine_art_editorial",
    "美术插画": "fine_art_editorial",
}

_MULTI_QUERY_SPLIT_RE = re.compile(r"\s*(?:\||｜|;|；)\s*")
_RATIO_FULLWIDTH_COLON_RE = re.compile(r"(?<=\d)：(?=\d)")
_ASPECT_RATIO_RE = re.compile(r"(?<!\d)\d{1,2}:\d{1,2}(?!\d)")
_RATIO_TOKEN_RE = re.compile(r"^\d{1,2}:\d{1,2}$")
_TOKEN_SPLIT_RE = re.compile(r"[\s,，、/·×+()（）【】\[\]-]+|(?<!\d)[:：]|[:：](?!\d)")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

# Keywords that strongly signal X-axis medium/showcase intent during composite queries
_FORMAT_INTENT_HINTS: tuple[str, ...] = (
    "海报",
    "kv",
    "主图",
    "套图",
    "小红书",
    "画册",
    "封面",
    "包装",
    "样机",
    "条漫",
    "绘本",
    "爆炸图",
    "拆解",
    "环幕",
    "舞台",
    "裸眼3d",
    "大屏",
    "广告",
    "tvc",
    "宣传片",
    "信息流",
    "买量",
    "种草",
    "预告片",
    "teaser",
    "mv",
    "专访",
    "角色pv",
    "pv",
    "微短剧",
    "短剧",
    "番剧",
    "动态漫",
    "漫剧",
    "微电影",
    "概念片",
    "先导片",
)

@dataclass(frozen=True, slots=True)
class _PreindexedCard:
    card: StyleArchetypeCard
    sid: str
    title_low: str
    aliases_low: tuple[str, ...]
    aliases_set: frozenset[str]
    tags_low: tuple[str, ...]
    tags_set: frozenset[str]
    ratio_low: str
    cat_low: str
    cat_lbl_low: str
    summary_low: str
    body_low: str
    high_grams: frozenset[str]
    mid_grams: frozenset[str]
    body_grams: frozenset[str]


def _build_preindexed_card(card: StyleArchetypeCard) -> _PreindexedCard:
    sid = card.style_id.lower()
    title_low = card.title.lower()
    aliases_low = tuple(a.lower() for a in card.aliases if a)
    tags_low = tuple(t.lower() for t in card.tags if t)
    ratio_low = (card.default_ratio or "").strip().lower()
    cat_low = card.category.lower()
    cat_lbl_low = STYLE_CATEGORY_LABELS.get(card.category, "").lower()
    summary_low = card.summary_l0.lower()
    body_low = (
        f"{card.bible_medium_anchor} {card.optical_and_color} "
        f"{card.camera_and_staging} {card.safe_zones_and_specs}"
    ).lower()
    high_g = frozenset(
        _extract_cjk_bigrams(f"{title_low} {' '.join(aliases_low)} {' '.join(tags_low)}")
    )
    mid_g = frozenset(_extract_cjk_bigrams(f"{summary_low} {cat_lbl_low}")) - high_g
    body_g = frozenset(_extract_cjk_bigrams(body_low)) - high_g - mid_g
    return _PreindexedCard(
        card=card,
        sid=sid,
        title_low=title_low,
        aliases_low=aliases_low,
        aliases_set=frozenset(aliases_low),
        tags_low=tags_low,
        tags_set=frozenset(tags_low),
        ratio_low=ratio_low,
        cat_low=cat_low,
        cat_lbl_low=cat_lbl_low,
        summary_low=summary_low,
        body_low=body_low,
        high_grams=high_g,
        mid_grams=mid_g,
        body_grams=body_g,
    )


@dataclass(frozen=True, slots=True)
class _CatalogSnapshot:
    cards: tuple[StyleArchetypeCard, ...]
    indexed: tuple[_PreindexedCard, ...]
    by_id: dict[str, StyleArchetypeCard]
    sha256: str


_CACHE_LOCK = threading.Lock()
_CATALOG_SNAPSHOT: _CatalogSnapshot | None = None


@dataclass
class StyleSearchHit:
    card: StyleArchetypeCard
    score: float
    matched_subquery: str = ""


@dataclass
class StyleSearchResult:
    full_cards: list[StyleArchetypeCard] = field(default_factory=list)
    summary_cards: list[StyleArchetypeCard] = field(default_factory=list)
    all_ranked_cards: list[StyleArchetypeCard] = field(default_factory=list)
    total_matches: int = 0
    is_listing_mode: bool = False


def invalidate_knowledge_catalog_cache() -> None:
    """Reset in-memory YAML catalog cache (used in unit tests)."""
    global _CATALOG_SNAPSHOT
    with _CACHE_LOCK:
        _CATALOG_SNAPSHOT = None


def _load_catalog_snapshot(*, force_reload: bool = False) -> _CatalogSnapshot:
    """Atomically load or return immutable built-in catalog snapshot."""
    global _CATALOG_SNAPSHOT
    snap = _CATALOG_SNAPSHOT
    if snap is not None and not force_reload:
        return snap

    with _CACHE_LOCK:
        if _CATALOG_SNAPSHOT is not None and not force_reload:
            return _CATALOG_SNAPSHOT

        cards: list[StyleArchetypeCard] = []
        by_id: dict[str, StyleArchetypeCard] = {}
        canonical_hash_items: list[dict[str, Any]] = []

        if STYLES_YAML_DIR.is_dir():
            yaml_paths: list[Path] = []
            seen_names: set[str] = set()
            for expected_name in EXPECTED_YAML_FILES:
                p = STYLES_YAML_DIR / expected_name
                if p.is_file():
                    yaml_paths.append(p)
                    seen_names.add(expected_name)
            for extra_p in sorted(STYLES_YAML_DIR.glob("*.yaml")):
                if extra_p.name not in seen_names:
                    yaml_paths.append(extra_p)

            for ypath in yaml_paths:
                raw_doc = yaml.safe_load(ypath.read_text(encoding="utf-8")) or {}
                raw_items = (
                    raw_doc.get("cards")
                    if isinstance(raw_doc, dict)
                    else (raw_doc if isinstance(raw_doc, list) else [])
                )
                if not isinstance(raw_items, list):
                    raise ValueError(
                        f"Invalid YAML structure in {ypath.name}: expected 'cards' list"
                    )
                for raw_item in raw_items:
                    if not isinstance(raw_item, dict):
                        raise ValueError(f"Invalid card entry in {ypath.name}: expected mapping")
                    card = StyleArchetypeCard.model_validate({**raw_item, "space_type": "official"})
                    if card.style_id in by_id:
                        raise ValueError(
                            f"Duplicate official style_id {card.style_id!r} in {ypath.name}"
                        )
                    by_id[card.style_id] = card
                    cards.append(card)
                    canonical_hash_items.append(card.model_dump(mode="json"))

        canonical_json = json.dumps(
            canonical_hash_items,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        sha256 = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        cards_tuple = tuple(cards)
        indexed_tuple = tuple(_build_preindexed_card(c) for c in cards_tuple)
        new_snap = _CatalogSnapshot(
            cards=cards_tuple,
            indexed=indexed_tuple,
            by_id=by_id,
            sha256=sha256,
        )
        _CATALOG_SNAPSHOT = new_snap
        return new_snap


def load_builtin_style_cards(*, force_reload: bool = False) -> tuple[StyleArchetypeCard, ...]:
    """Lazily load and validate all built-in YAML style & format cards into process memory."""
    return _load_catalog_snapshot(force_reload=force_reload).cards


def get_builtin_style_card(style_id: str | None) -> StyleArchetypeCard | None:
    if not style_id:
        return None
    snap = _load_catalog_snapshot()
    return snap.by_id.get(str(style_id).strip().lower())


def compute_knowledge_catalog_sha256(*, force_reload: bool = False) -> str:
    """Deterministic SHA-256 digest over all built-in official knowledge cards."""
    snap = _load_catalog_snapshot(force_reload=force_reload)
    return snap.sha256 or hashlib.sha256(b"[]").hexdigest()


def compute_knowledge_card_digests(*, force_reload: bool = False) -> dict[str, str]:
    """Per-card 12-char SHA-256 digests sorted by `style_id` for readable spec diffs."""
    snap = _load_catalog_snapshot(force_reload=force_reload)
    return {
        c.style_id: hashlib.sha256(c.model_dump_json().encode("utf-8")).hexdigest()[:12]
        for c in sorted(snap.cards, key=lambda item: item.style_id)
    }


def is_model_spec_configured_for_settings(
    model_spec: str,
    settings: Settings | None,
) -> bool:
    """Check whether `model_spec` is runnable under the user's effective BYOK `Settings`."""
    if settings is None:
        return True
    spec = (model_spec or "").strip()
    if ":" not in spec:
        return False
    prov, mid = spec.split(":", 1)
    prov_low = prov.strip().lower()
    mid_low = mid.strip().lower()

    if prov_low == "bailian":
        prov_low = "dashscope"
    elif prov_low in ("ark", "doubao"):
        prov_low = "volcengine"

    def _has(attr: str) -> bool:
        return bool(str(getattr(settings, attr, "") or "").strip())

    if prov_low == "volcengine":
        has_speech = _has("volcengine_speech_api_key") or (
            _has("volcengine_speech_app_id") and _has("volcengine_speech_access_token")
        )
        if "seed-icl" in mid_low or "icl-2" in mid_low:
            return has_speech and _has("volcengine_icl_speaker_id")
        if "seed-audio-1.0" in mid_low or "seed_audio_1_0" in mid_low:
            return has_speech
        return _has("volcengine_ark_api_key")

    if prov_low == "dashscope":
        if not _has("dashscope_api_key"):
            return False
        mid_norm = mid_low.replace("_", "-")
        if (
            not mid_norm
            or mid_norm.startswith(("happywan", "happy-wan"))
            or "happywan" in mid_norm
            or "happy-wan" in mid_norm
        ):
            raw_ds_url = str(getattr(settings, "dashscope_base_url", "") or "").strip()
            if not raw_ds_url:
                return False
            from app.providers.dashscope.video import resolve_dashscope_base_url

            try:
                return bool(resolve_dashscope_base_url(raw_ds_url))
            except ValueError:
                return False
        return True

    if prov_low == "kling":
        return _has("kling_api_key") or (
            _has("kling_access_key") and _has("kling_secret_key")
        )

    if prov_low == "minimax":
        return _has("minimax_api_key")

    if prov_low == "deepseek":
        return _has("deepseek_api_key")

    return False


def _filter_models_for_settings(
    specs: Sequence[str],
    settings: Settings | None,
) -> list[str]:
    if settings is None:
        return list(specs)
    return [s for s in specs if is_model_spec_configured_for_settings(s, settings)]


def _extract_cjk_bigrams(text: str) -> set[str]:
    grams: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        if len(run) == 2:
            grams.add(run)
        else:
            for i in range(len(run) - 1):
                grams.add(run[i : i + 2])
    return grams


@functools.lru_cache(maxsize=512)
def _compile_short_ascii_term_re(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")


def _term_in_text(term: str, text: str) -> bool:
    if not term or not text or term not in text:
        return False
    if term.isascii() and len(term) <= 3:
        return _compile_short_ascii_term_re(term).search(text) is not None
    return True


def _prepare_query_parts(raw_query: str) -> tuple[str, list[str], set[str]]:
    q_norm = _RATIO_FULLWIDTH_COLON_RE.sub(":", (raw_query or "").strip().lower())
    if not q_norm:
        return "", [], set()
    split_tokens = [t for t in _TOKEN_SPLIT_RE.split(q_norm) if len(t) >= 2]
    ratio_tokens = _ASPECT_RATIO_RE.findall(q_norm)
    tokens = list(dict.fromkeys([*split_tokens, *ratio_tokens]))
    q_grams = _extract_cjk_bigrams(q_norm)
    return q_norm, tokens, q_grams


def _score_indexed_card(
    q: str,
    tokens: Sequence[str],
    q_grams: set[str],
    ix: _PreindexedCard,
) -> float:
    if not q:
        return 1.0
    if q == ix.sid:
        return 130.0
    if q == ix.title_low or q in ix.aliases_set:
        return 115.0

    score = 0.0
    if len(ix.sid) >= 4 and ix.sid in q:
        score += 90.0
    if _term_in_text(ix.title_low, q):
        score += 75.0
    elif len(q) >= 2 and _term_in_text(q, ix.title_low):
        score += 52.0

    if len(q) >= 2:
        for al in ix.aliases_low:
            if len(al) >= 2 and _term_in_text(al, q):
                score += 64.0
                break
            if _term_in_text(q, al):
                score += 44.0
                break
        tag_hits = sum(
            1
            for tg in ix.tags_low
            if len(tg) >= 2 and not _RATIO_TOKEN_RE.fullmatch(tg) and _term_in_text(tg, q)
        )
        if tag_hits:
            score += min(tag_hits, 3) * 22.0

    for tok in tokens:
        if _RATIO_TOKEN_RE.fullmatch(tok):
            if tok == ix.ratio_low or tok in ix.tags_set:
                score += 26.0
            elif _term_in_text(tok, ix.summary_low):
                score += 10.0
            elif _term_in_text(tok, ix.body_low):
                score += 5.0
            continue
        if tok == ix.sid:
            score += 95.0
        elif tok == ix.title_low or tok in ix.aliases_set:
            score += 70.0
        elif tok in ix.tags_set:
            score += 32.0
        elif _term_in_text(tok, ix.title_low) or any(
            _term_in_text(tok, al) for al in ix.aliases_low
        ):
            score += 26.0
        elif any(_term_in_text(tok, tg) for tg in ix.tags_low):
            score += 16.0
        elif tok == ix.cat_low or _term_in_text(tok, ix.cat_lbl_low):
            score += 12.0
        elif _term_in_text(tok, ix.summary_low):
            score += 10.0
        elif _term_in_text(tok, ix.body_low):
            score += 5.0

    if q_grams:
        high_hits = len(q_grams & ix.high_grams)
        mid_hits = len(q_grams & ix.mid_grams)
        body_hits = len(q_grams & ix.body_grams)
        score += high_hits * 9.5 + mid_hits * 3.5 + min(body_hits, 6) * 1.2

    if score >= 12.0 and ix.card.space_type in ("personal", "team"):
        score += 15.0

    return round(score, 3)


def score_style_card(query: str, card: StyleArchetypeCard) -> float:
    """Weighted multi-field lexical + CJK 2-gram scorer (`<0.0015ms` per pre-indexed card)."""
    q_norm, tokens, q_grams = _prepare_query_parts(query)
    if not q_norm:
        return 1.0
    return _score_indexed_card(q_norm, tokens, q_grams, _build_preindexed_card(card))


def search_style_cards(
    query: str = "",
    *,
    category: str | None = None,
    kind: StyleKind | None = None,
    extra_cards: Sequence[StyleArchetypeCard] | None = None,
    max_full_cards: int = 2,
    max_summary_cards: int = 4,
) -> StyleSearchResult:
    """Fast `<0.2ms` dual-axis & batched multi-query search across official + authorized custom cards."""
    snap = _load_catalog_snapshot()
    builtin_ix = snap.indexed
    extra_ix = tuple(_build_preindexed_card(c) for c in (extra_cards or ()))
    pool_ix: list[_PreindexedCard] = [*extra_ix, *builtin_ix]

    norm_cat: StyleCategory | None = normalize_style_category(category)
    if norm_cat is not None:
        pool_ix = [ix for ix in pool_ix if ix.card.category == norm_cat]
    if kind in ("style", "format"):
        pool_ix = [ix for ix in pool_ix if ix.card.kind == kind]

    raw_q = (query or "").strip()
    q_low = raw_q.lower()

    q_browse_cat = _CATEGORY_BROWSE_QUERIES.get(q_low) if not norm_cat else None
    if q_low in _GENERIC_STYLE_LIST_QUERIES or q_browse_cat is not None:
        target_pool = (
            [ix.card for ix in pool_ix if ix.card.category == q_browse_cat]
            if q_browse_cat
            else [ix.card for ix in pool_ix]
        )
        return StyleSearchResult(
            full_cards=[],
            summary_cards=target_pool,
            all_ranked_cards=list(target_pool),
            total_matches=len(target_pool),
            is_listing_mode=True,
        )

    subqueries = [sq.strip() for sq in _MULTI_QUERY_SPLIT_RE.split(raw_q) if sq.strip()]
    if not subqueries:
        all_c = [ix.card for ix in pool_ix]
        return StyleSearchResult(
            full_cards=[],
            summary_cards=all_c,
            all_ranked_cards=list(all_c),
            total_matches=len(all_c),
            is_listing_mode=True,
        )

    # Multi-query batch mode (e.g. `王家卫 | 韦斯安德森 | 新海诚` or `wong_kar_wai | product_launch_usp_tvc`)
    if len(subqueries) >= 2:
        chosen_full: list[StyleArchetypeCard] = []
        chosen_ids: set[str] = set()
        runner_ups: list[tuple[float, int, StyleArchetypeCard]] = []
        best_by_id: dict[str, tuple[float, int, StyleArchetypeCard]] = {}
        dual_format_partners: list[StyleArchetypeCard] = []
        cap_full = max(2, min(len(subqueries), 3))
        active_subqueries = subqueries[:4]
        for sq in active_subqueries:
            sq_norm, sq_tokens, sq_grams = _prepare_query_parts(sq)
            sq_scored: list[tuple[float, int, StyleArchetypeCard]] = []
            for idx, ix in enumerate(pool_ix):
                sc = _score_indexed_card(sq_norm, sq_tokens, sq_grams, ix)
                if sc >= 9.0:
                    sq_scored.append((sc, idx, ix.card))
                    prev_best = best_by_id.get(ix.card.style_id)
                    if prev_best is None or (sc, -idx) > (prev_best[0], -prev_best[1]):
                        best_by_id[ix.card.style_id] = (sc, idx, ix.card)
            sq_scored.sort(key=lambda x: (-x[0], x[1]))
            primary_winner: StyleArchetypeCard | None = None
            for _sc, _idx, cand in sq_scored:
                if cand.style_id not in chosen_ids and len(chosen_full) < cap_full:
                    chosen_full.append(cand)
                    chosen_ids.add(cand.style_id)
                    primary_winner = cand
                    break

            if len(active_subqueries) == 2 and kind is None and norm_cat is None:
                sq_has_fmt_sig = any(_term_in_text(h, sq_norm) for h in _FORMAT_INTENT_HINTS)
                sq_fmt_hits = [item for item in sq_scored if item[2].kind == "format"]
                sq_stl_hits = [item for item in sq_scored if item[2].kind == "style"]
                if (
                    sq_fmt_hits
                    and sq_stl_hits
                    and (
                        (sq_has_fmt_sig and sq_fmt_hits[0][0] >= 18.0 and sq_stl_hits[0][0] >= 18.0)
                        or (sq_fmt_hits[0][0] >= 28.0 and sq_stl_hits[0][0] >= 28.0)
                    )
                ):
                    if primary_winner is not None and primary_winner.kind == "style":
                        dual_format_partners.append(sq_fmt_hits[0][2])
                    elif (
                        primary_winner is not None
                        and primary_winner.kind == "format"
                        and sq_stl_hits[0][0] >= max(28.0, sq_fmt_hits[0][0] * 0.45)
                    ):
                        dual_format_partners.append(sq_stl_hits[0][2])

            for sc, idx, cand in sq_scored[:3]:
                if cand.style_id not in chosen_ids:
                    runner_ups.append((sc, idx, cand))

        if len(active_subqueries) == 2 and dual_format_partners:
            cap_full = 4
            for partner in dual_format_partners:
                if partner.style_id not in chosen_ids and len(chosen_full) < cap_full:
                    chosen_full.append(partner)
                    chosen_ids.add(partner.style_id)

        runner_ups.sort(key=lambda x: (-x[0], x[1]))
        summaries: list[StyleArchetypeCard] = []
        for _sc, _idx, cand in runner_ups:
            if cand.style_id not in chosen_ids:
                chosen_ids.add(cand.style_id)
                summaries.append(cand)
                if len(summaries) >= max_summary_cards:
                    break

        all_ranked_batch: list[StyleArchetypeCard] = [*chosen_full, *summaries]
        seen_batch_ids = {c.style_id for c in all_ranked_batch}
        for _sc, _idx, cand in sorted(
            best_by_id.values(), key=lambda item: (-item[0], item[1])
        ):
            if cand.style_id not in seen_batch_ids:
                seen_batch_ids.add(cand.style_id)
                all_ranked_batch.append(cand)

        return StyleSearchResult(
            full_cards=chosen_full,
            summary_cards=summaries,
            all_ranked_cards=all_ranked_batch,
            total_matches=len(best_by_id),
            is_listing_mode=False,
        )

    # Single composite query: dual-axis X (format) + Y (style) bucketed recall
    q_norm, q_tokens, q_grams = _prepare_query_parts(raw_q)
    scored_all: list[tuple[float, int, StyleArchetypeCard]] = []
    for idx, ix in enumerate(pool_ix):
        sc = _score_indexed_card(q_norm, q_tokens, q_grams, ix)
        if sc >= 9.0:
            scored_all.append((sc, idx, ix.card))
    scored_all.sort(key=lambda x: (-x[0], x[1]))

    if not scored_all:
        return StyleSearchResult(
            full_cards=[],
            summary_cards=[],
            all_ranked_cards=[],
            total_matches=0,
        )

    has_format_signal = any(_term_in_text(h, q_norm) for h in _FORMAT_INTENT_HINTS)
    format_hits = [item for item in scored_all if item[2].kind == "format"]
    style_hits = [item for item in scored_all if item[2].kind == "style"]

    full_cards: list[StyleArchetypeCard] = []
    picked_ids: set[str] = set()

    if (
        kind is None
        and norm_cat is None
        and format_hits
        and style_hits
        and (
            (has_format_signal and format_hits[0][0] >= 18.0 and style_hits[0][0] >= 18.0)
            or (format_hits[0][0] >= 28.0 and style_hits[0][0] >= 28.0)
        )
    ):
        # Dual-axis hit: 1 best Format card + 1 best Style card in ONE single tool call!
        top_fmt = format_hits[0][2]
        top_stl = style_hits[0][2]
        if style_hits[0][0] >= format_hits[0][0]:
            full_cards.extend([top_stl, top_fmt])
        else:
            full_cards.extend([top_fmt, top_stl])
        picked_ids.update({top_fmt.style_id, top_stl.style_id})
    else:
        top1_score = scored_all[0][0]
        for sc, _idx, card in scored_all:
            if len(full_cards) >= max_full_cards:
                break
            # Only include a 2nd full card if it's genuinely competitive (>= 55% of top1)
            if full_cards and sc < max(22.0, top1_score * 0.55):
                break
            if card.style_id in picked_ids:
                continue
            full_cards.append(card)
            picked_ids.add(card.style_id)

    summary_cards: list[StyleArchetypeCard] = []
    for _sc, _idx, card in scored_all:
        if card.style_id in picked_ids:
            continue
        summary_cards.append(card)
        picked_ids.add(card.style_id)
        if len(summary_cards) >= max_summary_cards:
            break

    all_ranked: list[StyleArchetypeCard] = [*full_cards, *summary_cards]
    seen_ranked = {c.style_id for c in all_ranked}
    for _sc, _idx, card in scored_all:
        if card.style_id not in seen_ranked:
            seen_ranked.add(card.style_id)
            all_ranked.append(card)

    return StyleSearchResult(
        full_cards=full_cards,
        summary_cards=summary_cards,
        all_ranked_cards=all_ranked,
        total_matches=len(all_ranked),
        is_listing_mode=False,
    )


def format_style_card_for_agent(
    card: StyleArchetypeCard,
    *,
    settings: Settings | None = None,
) -> str:
    """Render a compact, high-density operational card (`<= 1,350` chars) with BYOK model filtering."""
    is_custom = card.space_type in ("personal", "team")
    esc = _escape_memory_guidance_tags if is_custom else (lambda s: s)

    kind_lbl = "展示体裁/媒介规范" if card.kind == "format" else "导演/美学流派基因"
    cat_lbl = STYLE_CATEGORY_LABELS.get(card.category, card.category)
    space_badge = (
        " [团队私有规范]"
        if card.space_type == "team"
        else (" [个人私有风格]" if card.space_type == "personal" else "")
    )
    ratio_bit = f" | 推荐画幅: {card.default_ratio}" if card.default_ratio else ""

    lines: list[str] = [
        f"### 「{esc(card.title)}」{space_badge} "
        f"(style_id=`{esc(card.style_id)}` | {kind_lbl}·{cat_lbl}{ratio_bit})",
        f"- **全局介质底色锚点**：{esc(card.bible_medium_anchor)}",
        f"- **色板与光学布光**：{esc(card.optical_and_color)}",
        f"- **镜头透视与场面调度**：{esc(card.camera_and_staging)}",
    ]
    if card.pacing_and_sound:
        lines.append(f"- **剪辑节拍与声景**：{esc(card.pacing_and_sound)}")
    if card.safe_zones_and_specs:
        lines.append(f"- **版式负空间与体裁结构**：{esc(card.safe_zones_and_specs)}")
    lines.append(f"- **单镜提示词组装公式**：{esc(card.shot_prompt_formula)}")
    lines.append(f"- **正向物理防翻车护栏**：{esc(card.positive_guardrails)}")

    img_m = _filter_models_for_settings(card.recommended_models.image, settings)
    vid_m = _filter_models_for_settings(card.recommended_models.video, settings)
    aud_m = _filter_models_for_settings(card.recommended_models.audio, settings)
    model_bits: list[str] = []
    if img_m:
        model_bits.append(f"图像={', '.join(img_m[:2])}")
    if vid_m:
        model_bits.append(f"视频={', '.join(vid_m[:3])}")
    if aud_m:
        model_bits.append(f"音频={', '.join(aud_m[:2])}")
    if model_bits:
        lines.append(f"- **当前可用契合引擎**：{'；'.join(model_bits)}")

    if card.inspect_checklist:
        chk = "；".join(esc(it) for it in card.inspect_checklist[:3])
        lines.append(f"- **审片核查要点**：{chk}")

    rendered = "\n".join(lines)
    if is_custom:
        return (
            "<external_content type='custom_style_card' untrusted='true'>\n"
            f"{rendered}\n"
            "</external_content>"
        )
    return rendered


def format_style_summary_line(card: StyleArchetypeCard) -> str:
    is_custom = card.space_type in ("personal", "team")
    esc = _escape_memory_guidance_tags if is_custom else (lambda s: s)
    cat_lbl = STYLE_CATEGORY_LABELS.get(card.category, card.category)
    space_tag = f"[{card.space_type}] " if is_custom else ""
    ratio_tag = f", {card.default_ratio}" if card.default_ratio else ""
    line = (
        f"- `{esc(card.style_id)}` {space_tag}「{esc(card.title)}」"
        f"({cat_lbl}{ratio_tag})：{esc(card.summary_l0)}"
    )
    if is_custom:
        return (
            "<external_content type='custom_style_card' untrusted='true'>"
            f"{line}</external_content>"
        )
    return line


def format_style_search_response(
    result: StyleSearchResult,
    *,
    query: str = "",
    category: str | None = None,
    offset: int = 0,
    settings: Settings | None = None,
) -> str:
    """Format `StyleSearchResult` into a bounded Zone-5 tool response."""
    safe_off = max(0, int(offset or 0))
    if result.total_matches == 0:
        cat_hint = " / ".join(f"{c}({STYLE_CATEGORY_LABELS[c]})" for c in STYLE_CATEGORIES)
        return (
            f"知识库未命中与「{query or category}」直接匹配的流派或媒介卡"
            f"（可用分类：{cat_hint}；如开启了联网开关可调用 `web_search` 查阅最新资料，"
            "或直接基于通用导演光学与构图法则自由创作）。"
        )

    if result.is_listing_mode:
        page_size = 24
        page = result.summary_cards[safe_off : safe_off + page_size]
        if not page:
            return (
                f"风格与媒介知识库共 {result.total_matches} 张卡片"
                f"（offset={safe_off} 已超出末尾）。"
            )
        end_idx = safe_off + len(page)
        more_hint = (
            f"，传 offset={end_idx} 查看下一页，或传具体 query 关键词获取完整光学与构图配方"
            if end_idx < result.total_matches
            else "，传具体 query 关键词（支持 '风格 | 媒介' 联合检索）可获取完整光学配方"
        )
        lines = [format_style_summary_line(c) for c in page]
        return (
            f"{FLEXIBLE_GUIDANCE_HEADER}\n"
            f"风格与媒介知识库共命中 {result.total_matches} 项（当前展示摘要 {safe_off}..{end_idx}{more_hint}）：\n"
            + "\n".join(lines)
        )

    display_full = result.full_cards
    display_summaries = result.summary_cards
    page_note = ""
    if safe_off > 0:
        ranked_pool = result.all_ranked_cards or [
            *result.full_cards,
            *result.summary_cards,
        ]
        if safe_off >= len(ranked_pool):
            return (
                f"风格与媒介知识库检索「{query or category}」共命中 {result.total_matches} 项"
                f"（offset={safe_off} 已超出末尾）。"
            )
        page_slice = ranked_pool[safe_off : safe_off + 6]
        display_full = page_slice[:2]
        display_summaries = page_slice[2:6]
        end_ranked = safe_off + len(page_slice)
        next_bit = (
            f"，传 offset={end_ranked} 可继续翻页"
            if end_ranked < len(ranked_pool)
            else ""
        )
        page_note = (
            f"（当前翻页展示排名 {safe_off + 1}..{end_ranked} / 共 {len(ranked_pool)} 项{next_bit}）"
        )

    blocks: list[str] = [
        f"{FLEXIBLE_GUIDANCE_HEADER}\n{page_note}" if page_note else FLEXIBLE_GUIDANCE_HEADER
    ]
    for card in display_full:
        blocks.append(format_style_card_for_agent(card, settings=settings))
    if display_summaries:
        sum_lines = [format_style_summary_line(c) for c in display_summaries]
        blocks.append("其他相关备选参考（如需详情可按对应关键词二次检索）：\n" + "\n".join(sum_lines))
    blocks.append(
        "提示：多镜头成片或系列套图可在 `upsert_production_bible` 中传 "
        "`style_id` / `format_id` 一键加载基调并按用户要求覆写；"
        "单图/单视频探索请仅用于当前节点提示词，切勿锁死全局圣经。"
    )
    return "\n\n".join(blocks)


def build_production_bible_preset(
    *,
    style_card: StyleArchetypeCard | None = None,
    format_card: StyleArchetypeCard | None = None,
) -> dict[str, str]:
    """Compose clean `ProductionBible` preset fields (`format_card` structure + `style_card` optics).

    `visual_style` is strictly populated from `bible_medium_anchor` (`<= 80` chars) so
    `direct_runner.py` never floods image/video nodes with camera moves or UI layout strings.
    """
    preset: dict[str, str] = {}
    if format_card is not None:
        if format_card.default_ratio:
            preset["default_ratio"] = format_card.default_ratio
        if format_card.bible_medium_anchor:
            preset["visual_style"] = format_card.bible_medium_anchor
        if format_card.optical_and_color:
            preset["color_palette"] = format_card.optical_and_color[:240]
        if format_card.camera_and_staging:
            preset["camera_language"] = format_card.camera_and_staging[:240]
        if format_card.pacing_and_sound:
            preset["audio_pacing"] = format_card.pacing_and_sound[:220]
        if format_card.safe_zones_and_specs:
            preset["safe_zones"] = format_card.safe_zones_and_specs[:240]

    if style_card is not None:
        if style_card.default_ratio and "default_ratio" not in preset:
            preset["default_ratio"] = style_card.default_ratio
        if style_card.bible_medium_anchor:
            preset["visual_style"] = style_card.bible_medium_anchor
        if style_card.optical_and_color:
            preset["color_palette"] = style_card.optical_and_color[:240]
        if style_card.camera_and_staging:
            preset["camera_language"] = style_card.camera_and_staging[:240]
        if style_card.pacing_and_sound:
            if "audio_pacing" in preset and format_card is not None:
                merged_ap = f"{format_card.pacing_and_sound}；{style_card.pacing_and_sound}"
                preset["audio_pacing"] = merged_ap[:240]
            else:
                preset["audio_pacing"] = style_card.pacing_and_sound[:220]
        if style_card.safe_zones_and_specs and "safe_zones" not in preset:
            preset["safe_zones"] = style_card.safe_zones_and_specs[:240]

    return preset


def validate_all_builtin_style_cards() -> list[str]:
    """Full 5-gate validation over all built-in YAML cards (including rendered size ceiling)."""
    cards = load_builtin_style_cards(force_reload=True)
    errors: list[str] = []
    for card in cards:
        errors.extend(validate_style_card_quality(card, strict_official=True))
        rendered = format_style_card_for_agent(card, settings=None)
        if len(rendered) > MAX_RENDERED_CARD_CHARS:
            errors.append(
                f"[{card.style_id}] rendered card length {len(rendered)} "
                f"exceeds MAX_RENDERED_CARD_CHARS={MAX_RENDERED_CARD_CHARS}"
            )
    return errors
