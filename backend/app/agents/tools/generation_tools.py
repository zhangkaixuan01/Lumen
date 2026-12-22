"""Asynchronous multimodal generation dispatch, suspend/await, and cancellation tools."""

from __future__ import annotations

import asyncio
import base64
import copy
import difflib
import io
import re
from typing import Any

from PIL import Image, ImageChops, ImageDraw
from pydantic_ai import RunContext, ToolReturn
from sqlalchemy import select, update
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node, sanitize_reply_aliases
from app.agents.canvas_ops import (
    MODALITY_BADGES,
    _as_str_list,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.character_cards import (
    classify_image_studio_char_card_policy,
    match_character_cards_in_prompt,
    merge_character_cards,
)
from app.agents.deps import AgentDeps, normalize_generation_mode
from app.agents.ops.changeset import new_changeset_entry_id
from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.serializers import (
    _NEGATED_SPOKEN_DIALOGUE_RE,
    _PURE_MUSIC_SFX_NODE_KEYWORDS,
    _QUOTED_DIALOGUE_RE,
    _SPOKEN_DIALOGUE_CUES,
    _coerce_param_bool,
    _is_derived_provenance_edge,
    _node_snapshot,
    _safe_float,
    _safe_int,
    clamp_video_params_for_model,
    enforce_economy_tier_model_guard,
    format_node_model_label,
    is_voice_clone_audio_model,
    normalize_edge_slot,
    normalize_node_model_spec,
    resolve_audio_smart_default_with_cards,
    resolve_seed_audio_1_5_task,
    resolve_smart_default_node_model,
    sync_video_mode_params,
    vcl_row_matches_target_audio_model,
)
from app.agents.ops.spatial import _infer_ratio_bucket
from app.agents.perception import load_node_media, perceive_media_nodes_for_agent
from app.agents.prompt import MAX_NODE_AUTO_RETRIES
from app.agents.tools.common import (
    _check_loop_breaker,
    _drain_steers_suffix,
    _emit_cost,
    _has_dag_cycle,
    _safe_publish,
    check_mid_turn_probe_write_block,
    emit_step,
    reset_loop_breaker,
)
from app.core.events import CanvasEvent
from app.core.pricing import estimate_generation_cost_cny
from app.core.redis import (
    get_arq_pool,
    is_nodes_locked_batch,
    set_task_cancelled,
)
from app.core.redis import (
    is_node_locked as _default_is_node_locked,
)
from app.core.user_credentials import assert_registry_can_generate
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.task import TaskItem
from app.models.voice_clone import UserVoiceClone
from app.orchestration.approvals import (
    HIGH_COST_APPROVAL_THRESHOLD_CNY,
    requires_high_cost_approval,
)
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.storage.base import cleanup_orphan_storage_keys

MAX_GENERATE_BATCH_ITEMS = 24
MAX_NODE_AESTHETIC_REROLLS = 2
MAX_TURN_AUDIO_VOICE_DISPATCHES = 2


def _has_kling_creds_in_settings(m_settings: Any) -> bool:
    return bool(
        getattr(m_settings, "kling_api_key", None)
        or (
            getattr(m_settings, "kling_access_key", None)
            and getattr(m_settings, "kling_secret_key", None)
        )
    )


def _modality_lacks_any_provider_key(modality: str, m_settings: Any) -> bool:
    """True only when ZERO configured providers exist for ANY model of `modality`."""
    mod = (modality or "").strip().lower()
    has_ark = bool(getattr(m_settings, "volcengine_ark_api_key", None))
    has_dashscope_key = bool(getattr(m_settings, "dashscope_api_key", None))
    has_minimax = bool(getattr(m_settings, "minimax_api_key", None))
    has_kling = _has_kling_creds_in_settings(m_settings)
    has_speech = bool(
        getattr(m_settings, "volcengine_speech_api_key", None)
        or (
            getattr(m_settings, "volcengine_speech_app_id", None)
            and getattr(m_settings, "volcengine_speech_access_token", None)
        )
    )
    has_deepseek = bool(getattr(m_settings, "deepseek_api_key", None))
    if mod == "image":
        return not (has_ark or has_dashscope_key)
    if mod == "video":
        return not (has_ark or has_dashscope_key or has_minimax or has_kling)
    if mod == "audio":
        return not (has_ark or has_speech or has_dashscope_key or has_minimax or has_deepseek)
    if mod == "text":
        return not (has_ark or has_deepseek or has_dashscope_key or has_minimax)
    return False


def _has_any_media_provider_key(m_settings: Any) -> bool:
    """True when at least one multimodal media provider credential is configured."""
    return bool(
        getattr(m_settings, "volcengine_ark_api_key", None)
        or getattr(m_settings, "dashscope_api_key", None)
        or getattr(m_settings, "minimax_api_key", None)
        or _has_kling_creds_in_settings(m_settings)
        or getattr(m_settings, "volcengine_speech_api_key", None)
        or (
            getattr(m_settings, "volcengine_speech_app_id", None)
            and getattr(m_settings, "volcengine_speech_access_token", None)
        )
    )

_MASK_RATIO_DIMS: dict[str, tuple[int, int]] = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "4:3": (1024, 768),
    "3:4": (768, 1024),
    "3:2": (1152, 768),
    "2:3": (768, 1152),
    "4:5": (896, 1120),
    "21:9": (1344, 576),
    "1:1": (1024, 1024),
}


def _is_wan22_s2v_spec(raw_model: Any) -> bool:
    low = str(raw_model or "").strip().lower().replace("_", "-")
    return "wan2.2-s2v" in low or "wan-2.2-s2v" in low or low in ("s2v", "dashscope:s2v")


def _is_minimax_music_spec(raw_model: Any) -> bool:
    low = str(raw_model or "").strip().lower().replace("_", "-")
    return "music-3.0" in low or "music-3-0" in low or low.startswith("minimax:music-")


def _compute_effective_prompt_for_node(
    raw_it: dict[str, Any],
    nd_it: CanvasNode,
    *,
    eff_model: str | None = None,
    eff_params: dict[str, Any] | None = None,
) -> str:
    cfg_it = dict(nd_it.config or {})
    raw_prompt = str(raw_it.get("prompt") or "").strip()
    existing_prompt = str(cfg_it.get("prompt") or "").strip()
    merged_p = eff_params if isinstance(eff_params, dict) else dict(cfg_it.get("params") or {})
    cand_m = eff_model or cfg_it.get("model")
    if nd_it.node_type == "video" and _is_wan22_s2v_spec(cand_m):
        # Wan 2.2 S2V is purely portrait + audio driven; allow empty prompt (never stuff node title!)
        return raw_prompt or existing_prompt
    audio_task_1_5 = (
        resolve_seed_audio_1_5_task(cand_m, merged_p)
        if nd_it.node_type == "audio"
        else None
    )
    if audio_task_1_5 == "dubbing":
        return ""
    if not raw_prompt:
        if audio_task_1_5 == "separate":
            return existing_prompt
        if (
            nd_it.node_type == "audio"
            and _is_minimax_music_spec(cand_m)
            and (
                bool(str(merged_p.get("lyrics") or "").strip())
                or _coerce_param_bool(merged_p.get("is_instrumental"))
            )
        ):
            return existing_prompt
        return existing_prompt or str(nd_it.title or "").strip()
    if (
        existing_prompt
        and len(existing_prompt) > len(raw_prompt)
        and raw_prompt.endswith(("...", "…"))
        and existing_prompt.replace("\n", " ").startswith(raw_prompt.rstrip(".…").strip())
    ):
        return existing_prompt
    return raw_prompt


def _fuzzy_missing_target_hint(deps: AgentDeps, token: str) -> str:
    """Return top-3 fuzzy `[alias]「title」` candidates for an unresolved target token."""
    tok_low = (token or "").strip().lower()
    scored: list[tuple[float, str, str]] = []
    for nid, alias in deps.aliases.id_to_alias.items():
        if alias.startswith("g"):
            continue
        title = str(deps.aliases.id_to_title.get(nid) or "").strip()
        t_low = title.lower()
        a_low = alias.lower()
        score = max(
            difflib.SequenceMatcher(None, tok_low, t_low).ratio() if (tok_low and t_low) else 0.0,
            difflib.SequenceMatcher(None, tok_low, a_low).ratio() if tok_low else 0.0,
        )
        if tok_low and t_low and (tok_low in t_low or t_low in tok_low):
            score += 0.35
        scored.append((score, alias, title))
    if not scored:
        return ""
    scored.sort(key=lambda x: (-x[0], x[1]))
    top = [f"[{al}]「{ti}」" if ti else f"[{al}]" for _, al, ti in scored[:3]]
    return f"（相近候选：{'、'.join(top)}）"


async def _load_effective_character_cards(deps: AgentDeps) -> list[dict[str, Any]]:
    fallback_cards = [
        dict(c) for c in list(getattr(deps, "character_cards", None) or []) if isinstance(c, dict)
    ]
    if deps.db is None or not deps.canvas_id:
        return fallback_cards
    cvs = await deps.db.scalar(
        select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
    )
    if cvs is None:
        return fallback_cards
    canvas_cards = list((cvs.settings or {}).get("character_cards") or [])
    folder_cards: list[dict[str, Any]] = []
    if cvs.folder_id:
        fld = await deps.db.scalar(
            select(CanvasFolder)
            .where(CanvasFolder.id == cvs.folder_id)
            .execution_options(populate_existing=True)
        )
        if fld is not None:
            folder_cards = list((fld.settings or {}).get("character_cards") or [])
    fresh_cards = merge_character_cards(folder_cards, canvas_cards, include_scope=True)
    if (
        not fresh_cards
        and fallback_cards
        and "character_cards" not in (cvs.settings or {})
        and not folder_cards
    ):
        return fallback_cards
    deps.character_cards = fresh_cards
    return fresh_cards


def _term_in_prompt_safe(term_low: str, text_low: str) -> bool:
    """Match a card name or alias in `text_low` with ASCII word-boundary protection."""
    if not term_low or not text_low:
        return False
    if len(term_low) < 2 and term_low.isascii():
        return False
    need_left = bool(re.match(r"[0-9a-z_]", term_low[0]))
    need_right = bool(re.match(r"[0-9a-z_]", term_low[-1]))
    if not need_left and not need_right:
        return term_low in text_low
    pat = (
        (r"(?<![0-9a-z_])" if need_left else "")
        + re.escape(term_low)
        + (r"(?![0-9a-z_])" if need_right else "")
    )
    return bool(re.search(pat, text_low))


def _resolve_item_character_ids(
    *,
    raw_item: dict[str, Any],
    nd: CanvasNode,
    prompt_val: str,
    params_val: dict[str, Any],
    explicit_cids: list[str],
    cards: list[dict[str, Any]],
    batch_len: int,
    persisted_cids: list[str] | None = None,
) -> list[str]:
    """Isolate character injection per-shot in multi-shot batches and on BGM/SFX audio nodes."""
    cards_by_id: dict[str, dict[str, Any]] = {
        str(c.get("id") or "").strip(): c
        for c in cards
        if isinstance(c, dict) and str(c.get("id") or "").strip()
    }
    cards_by_name_low: dict[str, str] = {}
    for c in cards:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip()
        cname_low = str(c.get("name") or "").strip().lstrip("@").strip().lower()
        if cid and cname_low and cname_low not in cards_by_name_low:
            cards_by_name_low[cname_low] = cid

    alias_owners: dict[str, set[str]] = {}
    for c in cards:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip()
        if not cid:
            continue
        raw_aliases = c.get("aliases")
        if isinstance(raw_aliases, (list, tuple)):
            for ra in raw_aliases:
                al_low = re.sub(r"\s+", " ", str(ra or "").strip()).lstrip("@").strip().lower()
                if not al_low or al_low in cards_by_name_low:
                    continue
                alias_owners.setdefault(al_low, set()).add(cid)
    for al_low, owner_cids in alias_owners.items():
        if len(owner_cids) == 1:
            cards_by_name_low[al_low] = next(iter(owner_cids))

    def _normalize_item_cid(tok: str) -> str:
        clean = re.sub(r"\s+", " ", tok.strip()).lstrip("@").strip()
        if clean in cards_by_id:
            return clean
        return cards_by_name_low.get(clean.lower(), clean)

    norm_explicit_cids: list[str] = list(
        dict.fromkeys(_normalize_item_cid(cid) for cid in explicit_cids if str(cid or "").strip())
    )
    aud_purpose = str(params_val.get("purpose") or "").strip().lower()
    is_bgm_or_sfx = nd.node_type == "audio" and aud_purpose in ("music", "sfx")
    if nd.node_type == "image":
        _item_skip_cc, _item_req_at_cc = classify_image_studio_char_card_policy(
            prompt_val, params_val
        )
    else:
        _item_skip_cc, _item_req_at_cc = False, False
    if _item_skip_cc:
        return []

    explicit_item_tokens = _as_str_list(raw_item.get("character_ids"))
    raw_item_cid_tokens = explicit_item_tokens + (
        [] if _item_req_at_cc else _as_str_list(params_val.get("character_ids"))
    )
    raw_item_cids = [
        _normalize_item_cid(tok) for tok in raw_item_cid_tokens if tok.strip()
    ]
    if not raw_item_cid_tokens and persisted_cids and not is_bgm_or_sfx and not _item_req_at_cc:
        has_override_prompt = bool(str(raw_item.get("prompt") or "").strip())
        override_matched = (
            match_character_cards_in_prompt(prompt_val, cards, explicit_ids=[])
            if has_override_prompt
            else []
        )
        if has_override_prompt and override_matched:
            raw_item_cids = [
                str(c.get("id") or "").strip()
                for c in override_matched
                if isinstance(c, dict) and str(c.get("id") or "").strip()
            ]
        else:
            raw_item_cids = [
                _normalize_item_cid(tok) for tok in persisted_cids if str(tok or "").strip()
            ]
    elif not raw_item_cid_tokens and _item_req_at_cc:
        at_matched = match_character_cards_in_prompt(
            prompt_val, cards, explicit_ids=None, require_at_prefix=True
        )
        raw_item_cids = [
            str(c.get("id") or "").strip()
            for c in at_matched
            if isinstance(c, dict) and str(c.get("id") or "").strip()
        ]
    item_explicit: list[str] = list(dict.fromkeys(c for c in raw_item_cids if c))

    if _item_req_at_cc:
        return item_explicit
    if batch_len == 1 and not is_bgm_or_sfx:
        return list(dict.fromkeys([*item_explicit, *norm_explicit_cids]))

    selected: list[str] = list(item_explicit)
    if not norm_explicit_cids:
        return selected

    prompt_low = (prompt_val or "").lower()
    matched_in_prompt = {
        str(c.get("id") or "").strip()
        for c in match_character_cards_in_prompt(prompt_val, cards, explicit_ids=[])
        if isinstance(c, dict) and str(c.get("id") or "").strip()
    }
    for cid in norm_explicit_cids:
        if cid in selected:
            continue
        if cid in matched_in_prompt:
            selected.append(cid)
            continue
        card = cards_by_id.get(cid)
        if card is not None:
            cname = str(card.get("name") or "").strip().lstrip("@").strip().lower()
            card_terms: list[str] = [cname] if cname else []
            raw_aliases = card.get("aliases")
            if isinstance(raw_aliases, (list, tuple)):
                for ra in raw_aliases:
                    al_low = (
                        re.sub(r"\s+", " ", str(ra or "").strip()).lstrip("@").strip().lower()
                    )
                    if al_low and al_low not in card_terms:
                        card_terms.append(al_low)
            if any(_term_in_prompt_safe(term, prompt_low) for term in card_terms):
                selected.append(cid)
    return selected


def _extract_point_999_from_annotation(ann: dict[str, Any]) -> tuple[int, int] | None:
    pnorm = ann.get("point_norm")
    if not isinstance(pnorm, dict):
        return None
    has_pct = "x_pct" in pnorm or "y_pct" in pnorm
    has_xy = "x" in pnorm or "y" in pnorm
    if not (has_pct or has_xy):
        return None
    unit_low = str(pnorm.get("unit") or "").strip().lower()
    is_pct_mode = has_pct or unit_low in ("pct", "percent", "%")
    if is_pct_mode:
        raw_x = _safe_float(pnorm.get("x_pct", pnorm.get("x", 0.0)), 0.0)
        raw_y = _safe_float(pnorm.get("y_pct", pnorm.get("y", 0.0)), 0.0)
        return (
            min(999, max(0, round((raw_x / 100.0) * 1000.0))),
            min(999, max(0, round((raw_y / 100.0) * 1000.0))),
        )
    raw_x = _safe_float(pnorm.get("x", 0.0), 0.0)
    raw_y = _safe_float(pnorm.get("y", 0.0), 0.0)
    scale = 1000.0 if (0.0 <= raw_x <= 1.0 and 0.0 <= raw_y <= 1.0) else 10.0
    return (
        min(999, max(0, round(raw_x * scale))),
        min(999, max(0, round(raw_y * scale))),
    )


def _compute_bbox_pct_from_annotation(ann: dict[str, Any]) -> dict[str, int] | None:
    raw_bbox = ann.get("mask_bbox_pct")
    if isinstance(raw_bbox, dict) and ("x0" in raw_bbox or "x1" in raw_bbox):
        x0 = max(0, min(100, round(_safe_float(raw_bbox.get("x0"), 0.0))))
        y0 = max(0, min(100, round(_safe_float(raw_bbox.get("y0"), 0.0))))
        x1 = max(x0, min(100, round(_safe_float(raw_bbox.get("x1"), 100.0))))
        y1 = max(y0, min(100, round(_safe_float(raw_bbox.get("y1"), 100.0))))
        return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
    reg = ann.get("region_norm") or ann.get("bbox_norm") or ann.get("rect_norm")
    if isinstance(reg, dict):
        rx = _safe_float(reg.get("x"), 0.0)
        ry = _safe_float(reg.get("y"), 0.0)
        rw = _safe_float(reg.get("w"), 0.0)
        rh = _safe_float(reg.get("h"), 0.0)
        x0 = max(0, min(100, round(rx * 100.0)))
        y0 = max(0, min(100, round(ry * 100.0)))
        x1 = max(x0, min(100, round((rx + rw) * 100.0)))
        y1 = max(y0, min(100, round((ry + rh) * 100.0)))
        return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
    return None


def _decode_mask_to_l_sync(mask_bytes: bytes) -> Image.Image | None:
    try:
        with Image.open(io.BytesIO(mask_bytes)) as im:
            if im.mode == "RGBA":
                _, _, _, a_ch = im.split()
                return ImageChops.multiply(im.convert("L"), a_ch)
            return im.convert("L").copy()
    except Exception:
        return None


def _union_masks_to_png_sync(
    mask_bytes_list: list[bytes],
    extra_bboxes: list[dict[str, int]],
    ratio: str | None = None,
) -> bytes | None:
    acc: Image.Image | None = None
    for mb in mask_bytes_list:
        m_l = _decode_mask_to_l_sync(mb)
        if m_l is None:
            continue
        if acc is None:
            acc = m_l
        else:
            if m_l.size != acc.size:
                m_l = m_l.resize(acc.size, Image.Resampling.BILINEAR)
            acc = ImageChops.lighter(acc, m_l)
    if extra_bboxes:
        clean_ratio = str(ratio or "").strip().replace("：", ":")
        default_dims = _MASK_RATIO_DIMS.get(clean_ratio, (1024, 1024))
        mw, mh = acc.size if acc is not None else default_dims
        rect_mask = Image.new("L", (mw, mh), 0)
        draw = ImageDraw.Draw(rect_mask)
        for bb in extra_bboxes:
            px0 = max(0, min(mw - 1, round(mw * (bb["x0"] / 100.0))))
            py0 = max(0, min(mh - 1, round(mh * (bb["y0"] / 100.0))))
            px1 = max(px0 + 1, min(mw, round(mw * (bb["x1"] / 100.0))))
            py1 = max(py0 + 1, min(mh, round(mh * (bb["y1"] / 100.0))))
            draw.rectangle([px0, py0, px1 - 1, py1 - 1], fill=255)
        acc = rect_mask if acc is None else ImageChops.lighter(acc, rect_mask)
    if acc is None:
        return None
    buf = io.BytesIO()
    acc.save(buf, format="PNG")
    return buf.getvalue()


async def _load_mask_bytes(
    mask_url: str,
    *,
    nd: CanvasNode,
    deps: AgentDeps,
) -> bytes | None:
    s = (mask_url or "").strip()
    if not s:
        return None
    if s.startswith("data:"):
        _, _, b64_payload = s.partition(",")
        if not b64_payload:
            return None
        try:
            return base64.b64decode(b64_payload)
        except Exception:
            return None
    try:
        media = await load_node_media(
            nd,
            deps.storage,
            target_url=s,
            db=deps.db,
            requester_user_id=deps.requester_user_id,
        )
        if media and media.data:
            return media.data
    except Exception:
        return None
    return None


async def _maybe_inherit_spatial_annotation_mask(
    *,
    nd: CanvasNode,
    raw_item: dict[str, Any],
    merged_params: dict[str, Any],
    deps: AgentDeps,
    upstream_by_target: dict[str, set[str]],
    pending_cfg_mask_url: str | None = None,
    pending_cfg_mask_bbox: dict[str, Any] | None = None,
    pending_cfg_ephemeral: dict[str, Any] | None = None,
    uploaded_keys_out: list[str] | None = None,
) -> dict[str, Any] | None:
    """Collect & union Circle-to-Agent or pending erase masks into an ephemeral payload
    (NEVER polluting `nd.config.params`)."""
    raw_p = raw_item.get("params") if isinstance(raw_item.get("params"), dict) else {}
    explicit_mask_u = str(raw_p.get("mask_url") or "").strip()
    explicit_bbox = raw_p.get("mask_bbox_pct") if isinstance(raw_p.get("mask_bbox_pct"), dict) else None
    # Strip any legacy/transient `mask_url` & `mask_bbox_pct` from `merged_params` so `nd.config.params` stays clean!
    merged_params.pop("mask_url", None)
    merged_params.pop("mask_bbox_pct", None)

    if nd.node_type != "image":
        return None

    cfg_ep = dict(pending_cfg_ephemeral) if isinstance(pending_cfg_ephemeral, dict) else {}
    eff_mask_u = (
        explicit_mask_u
        or str(pending_cfg_mask_url or "").strip()
        or str(cfg_ep.get("mask_url") or "").strip()
    )
    eff_bbox = (
        explicit_bbox
        if explicit_bbox is not None
        else (
            dict(pending_cfg_mask_bbox)
            if isinstance(pending_cfg_mask_bbox, dict)
            else (
                dict(cfg_ep["mask_bbox_pct"])
                if isinstance(cfg_ep.get("mask_bbox_pct"), dict)
                else None
            )
        )
    )
    point_tags: list[str] = []
    if isinstance(cfg_ep.get("point_tags"), list):
        for raw_pt in cfg_ep["point_tags"]:
            tag_s = str(raw_pt or "").strip()
            if tag_s and tag_s not in point_tags:
                point_tags.append(tag_s)

    pref_ids = deps.selected_node_ids or None
    candidate_ids: set[str] = {nd.id, *upstream_by_target.get(nd.id, set())}
    nd_cfg = dict(nd.config or {})
    for clone_key in ("cloned_from_node_id", "source_node_id"):
        raw_clone_id = str(nd_cfg.get(clone_key) or "").strip()
        if raw_clone_id:
            resolved_clone = deps.aliases.resolve(raw_clone_id, preferred_ids=pref_ids) or raw_clone_id
            candidate_ids.add(resolved_clone)
            candidate_ids.update(upstream_by_target.get(resolved_clone, set()))
    for dep_tok in _as_str_list(raw_item.get("depends_on")):
        dep_nid = deps.aliases.resolve(dep_tok, preferred_ids=pref_ids)
        if dep_nid:
            candidate_ids.add(dep_nid)

    matched_anns: list[dict[str, Any]] = []
    matched_point_anns: list[dict[str, Any]] = []
    matched_source_nids: list[str] = []
    for ann in (deps.spatial_annotations or ()):
        if not isinstance(ann, dict):
            continue
        has_region = (
            isinstance(ann.get("region_norm"), dict)
            or isinstance(ann.get("bbox_norm"), dict)
            or isinstance(ann.get("rect_norm"), dict)
            or bool(str(ann.get("mask_url") or "").strip())
            or isinstance(ann.get("mask_bbox_pct"), dict)
        )
        has_point = (
            str(ann.get("kind") or "").strip().lower() == "point"
            and isinstance(ann.get("point_norm"), dict)
        )
        if not has_region and not has_point:
            continue
        ann_targets: set[str] = set()
        for single_key in ("target_node_id", "node_id"):
            raw_tid = str(ann.get(single_key) or "").strip()
            if raw_tid:
                ann_targets.add(deps.aliases.resolve(raw_tid, preferred_ids=pref_ids) or raw_tid)
        for multi_tid in list(ann.get("target_node_ids") or []):
            s_tid = str(multi_tid or "").strip()
            if s_tid:
                ann_targets.add(deps.aliases.resolve(s_tid, preferred_ids=pref_ids) or s_tid)
        hit_ids = ann_targets & candidate_ids
        if not hit_ids:
            continue
        if has_region:
            matched_anns.append(ann)
        if has_point:
            matched_point_anns.append(ann)
        for hid in hit_ids:
            if hid not in matched_source_nids:
                matched_source_nids.append(hid)

    for pann in matched_point_anns:
        pt999 = _extract_point_999_from_annotation(pann)
        if pt999 is not None:
            tag = f"<point>{pt999[0]} {pt999[1]}</point>"
            if tag not in point_tags:
                point_tags.append(tag)

    if eff_mask_u or eff_bbox is not None:
        ep_explicit: dict[str, Any] = {}
        if eff_mask_u:
            ep_explicit["mask_url"] = eff_mask_u
        if eff_bbox is not None:
            ep_explicit["mask_bbox_pct"] = eff_bbox
        if point_tags:
            ep_explicit["point_tags"] = point_tags
        src_img_u = str(cfg_ep.get("source_image_url") or (nd.output or {}).get("url") or "").strip()
        if src_img_u:
            ep_explicit["source_image_url"] = src_img_u
        return ep_explicit

    if not matched_anns and not point_tags:
        return None

    bboxes: list[dict[str, int]] = []
    mask_urls: list[str] = []
    unmasked_bboxes: list[dict[str, int]] = []
    for ann in matched_anns:
        bb = _compute_bbox_pct_from_annotation(ann)
        if bb is not None:
            bboxes.append(bb)
        mu = str(ann.get("mask_url") or "").strip()
        if mu:
            if mu not in mask_urls:
                mask_urls.append(mu)
        elif bb is not None:
            unmasked_bboxes.append(bb)

    union_bbox: dict[str, int] | None = None
    if bboxes:
        union_bbox = {
            "x0": min(b["x0"] for b in bboxes),
            "y0": min(b["y0"] for b in bboxes),
            "x1": max(b["x1"] for b in bboxes),
            "y1": max(b["y1"] for b in bboxes),
        }

    source_image_url = str(cfg_ep.get("source_image_url") or (nd.output or {}).get("url") or "").strip()
    source_ratio_hint = str(
        merged_params.get("ratio")
        or merged_params.get("aspect_ratio")
        or (nd.output or {}).get("ratio")
        or ""
    ).strip()
    if not source_ratio_hint:
        nd_ow = float((nd.output or {}).get("width") or 0.0)
        nd_oh = float((nd.output or {}).get("height") or 0.0)
        if nd_ow > 0 and nd_oh > 0:
            source_ratio_hint = _infer_ratio_bucket(nd_ow, nd_oh)
    if not source_image_url or not source_ratio_hint:
        for cand_nid in matched_source_nids:
            if cand_nid == nd.id:
                continue
            src_nd = await deps.db.get(CanvasNode, cand_nid)
            if (
                src_nd is not None
                and src_nd.canvas_id == deps.canvas_id
                and src_nd.node_type == "image"
            ):
                s_out = dict(src_nd.output or {})
                if not source_image_url and s_out.get("url"):
                    source_image_url = str(s_out["url"]).strip()
                if not source_ratio_hint:
                    s_params = dict((src_nd.config or {}).get("params") or {})
                    source_ratio_hint = str(
                        s_out.get("ratio")
                        or s_params.get("ratio")
                        or s_params.get("aspect_ratio")
                        or ""
                    ).strip()
                    if not source_ratio_hint:
                        s_ow = float(s_out.get("width") or 0.0)
                        s_oh = float(s_out.get("height") or 0.0)
                        if s_ow > 0 and s_oh > 0:
                            source_ratio_hint = _infer_ratio_bucket(s_ow, s_oh)
                if source_image_url and source_ratio_hint:
                    break

    final_mask_url: str | None = None
    if len(mask_urls) == 1 and not unmasked_bboxes:
        final_mask_url = mask_urls[0]
    elif len(mask_urls) >= 2 or (mask_urls and unmasked_bboxes) or len(unmasked_bboxes) >= 2:
        loaded_masks: list[bytes] = []
        for mu in mask_urls:
            mb = await _load_mask_bytes(mu, nd=nd, deps=deps)
            if mb:
                loaded_masks.append(mb)
        if (
            len(loaded_masks) >= 2
            or (loaded_masks and unmasked_bboxes)
            or (not mask_urls and len(unmasked_bboxes) >= 2)
        ):
            unioned_png = await asyncio.to_thread(
                _union_masks_to_png_sync, loaded_masks, unmasked_bboxes, source_ratio_hint or None
            )
            if unioned_png:
                try:
                    key = deps.storage.build_object_key(
                        category=f"canvas/{deps.canvas_id}/masks",
                        filename=f"union_mask_{nd.id}.png",
                        content_type="image/png",
                    )
                    stored_m = await deps.storage.put_bytes(
                        unioned_png, object_key=key, content_type="image/png"
                    )
                    final_mask_url = stored_m.public_url
                    if uploaded_keys_out is not None and stored_m.object_key:
                        uploaded_keys_out.append(stored_m.object_key)
                except Exception:
                    final_mask_url = (
                        "data:image/png;base64,"
                        + base64.b64encode(unioned_png).decode("ascii")
                    )
        if not final_mask_url and mask_urls:
            final_mask_url = mask_urls[-1]

    ephemeral: dict[str, Any] = {}
    if final_mask_url:
        ephemeral["mask_url"] = final_mask_url
    if union_bbox is not None:
        ephemeral["mask_bbox_pct"] = union_bbox
    if point_tags:
        ephemeral["point_tags"] = point_tags
    if source_image_url and (final_mask_url or union_bbox is not None or point_tags):
        ephemeral["source_image_url"] = source_image_url
    return ephemeral or None


def _build_sanitized_approval_plan_note(
    deps: AgentDeps,
    raw_plan_note: str | None,
    created_tasks: list[TaskItem],
) -> str:
    """Sanitize optional `plan_note` (stripping internal aliases/IDs) or synthesize a crisp 1-line summary."""
    raw_s = re.sub(r"\s+", " ", str(raw_plan_note or "").strip())
    if raw_s:
        cleaned = sanitize_reply_aliases(raw_s, deps.aliases)
        cleaned = re.sub(
            r"`?(?<![A-Za-z0-9_/-])(?:(?:nod|edg|tsk|chr|run|thd|msg|cfm)_[A-Za-z0-9_-]{4,64}|[ng][0-9][0-9a-z]{2,7})(?![A-Za-z0-9_-])`?",
            "",
            cleaned,
        )
        cleaned = re.sub(
            r"`?(?<![A-Za-z0-9_])(?:canvas_ops|ui_action|ask_specs|compare_candidates|present_deliverables|suggest_replies|generate|cancel_generations|await_generations|inspect|mcp_call|load_skill|search_workspace|save_memory)(?![A-Za-z0-9_])`?",
            "",
            cleaned,
        )
        cleaned = re.sub(r"\(\s*\)|（\s*）|\[\s*\]|【\s*】", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" ，,；;：:、")
        if cleaned:
            return cleaned[:180]

    target_nids = {t.target_node_id for t in created_tasks if t.target_node_id}
    prep_titles: list[str] = []
    char_names: list[str] = []
    edge_cnt = 0
    for cs in list(deps.changeset or []):
        kind = str(cs.get("kind") or "")
        if kind == "create_edge":
            edge_cnt += 1
        elif kind == "upsert_character_card":
            cn = str(cs.get("name") or "").strip().lstrip("@").strip()
            if cn and cn not in char_names:
                char_names.append(cn)
        elif kind in ("create_node", "update_node"):
            nid = str(cs.get("node_id") or "")
            ti = str(cs.get("title") or "").strip()
            if nid and nid not in target_nids and ti and ti not in prep_titles:
                prep_titles.append(ti)

    bits: list[str] = []
    if char_names:
        bits.append("角色卡 " + "、".join(f"@{c}" for c in char_names[:2]))
    if prep_titles:
        bits.append("、".join(f"「{t}」" for t in prep_titles[:2]))
    if edge_cnt > 0:
        bits.append(f"{edge_cnt} 条参考/上下游连线")
    task_titles = [str(t.title or "").strip() for t in created_tasks if str(t.title or "").strip()]
    preview_targets = "、".join(f"「{t}」" for t in task_titles[:3])
    if len(task_titles) > 3:
        preview_targets += f" 等 {len(task_titles)} 项"
    if bits:
        return f"已备好{'与'.join(bits)}，待确认生成 {preview_targets or f'{len(created_tasks)} 项素材'}。"
    if preview_targets:
        return f"已填好 {preview_targets} 的提示词与参数，确认后开始生成。"
    return ""


async def generate(
    ctx: RunContext[AgentDeps],
    items: list[dict[str, Any]],
    plan_note: str | None = None,
) -> str:
    """异步派发多模态模型生成（图像/修图、视频、音频/配音，或指定外部文本模型）。
        每项格式：{target: 别名或ref, prompt?: 提示词(节点已填提示词且直接执行时可省略 prompt/model/params \
原样沿用节点配置), model?: 标准模型ID, params?: {...}, depends_on?: [前置目标别名或ref]}；
        可选 `plan_note`：一句话简明中文方案说明（生成前确认模式下直接展示给用户说明已备好的脚本/参考线与待出素材，\
勿含内部别名或工具名）。
        标准 model 可选（省略 model 时按用户档位与创作阶段自动分层：\
批量分镜/试动态选 Flash 省钱，角色卡/多参精修选旗舰）：\
image 用 `volcengine:doubao-seedream-5-5-261028`(旗舰 4K/透明底/99层拆解/角色卡) | \
`volcengine:doubao-seedream-5-0-pro`(上限2K/fast优化) | `volcengine:doubao-seedream-5-0-flash`(上限2K/批量草稿快出)；\
video 用 `volcengine:doubao-seedance-2-5-260628`(旗舰全能 4~30s/-1、30图/10视/10音、\
4K/draft_task_id/web_search/output_format) | \
`volcengine:doubao-seedance-2-5-flash`(极速 4~30s/-1、10图/5视/5音、仅480p/720p) | \
`volcengine:doubao-seedance-2-0`(全模态 4~15s/-1、9图/3视/3音) | \
`dashscope:happywan`(百炼 2~45s 长视频) | \
`dashscope:happywan-prime`(百炼优速)；audio 用 \
`dashscope:cosyvoice-v3-flash`(百炼高保真声音复刻首选，仅需百炼 Key，连 1 段纯音频 reference，prompt 仅填纯朗读台词) | \
`dashscope:cosyvoice-v3-plus`(百炼复刻细腻版) | \
`dashscope:qwen3-tts-vc-realtime-2026-01-15`(百炼 Qwen3-TTS 复刻) | \
`volcengine:seed-icl-2.0`(火山 ICL 2.0 复刻，需 S_ 槽位) | \
`volcengine:doubao-seed-audio-1-5-261128`(Seed Audio 1.5 6min/纯配乐与音效/多人对话/分轨/翻配，走方舟 Key) | \
`volcengine:seed-audio-1.0`(2min 经典配乐/音效/配音，走豆包语音 Key)。
        - 手动模式（manual）：只写入提示词与参数，不执行生成；
        - 生成前确认模式（smart，默认）：每次付费媒体生成都会先挂起等待用户审批，\
用户可在审批卡中自由勾选全部、部分或单个节点，或修改模型与提示词后再确认，也可跳过生成仅保留工作流；
        - 自动模式（auto）：校验密钥与预算后立即异步执行。
        """
    import app.agents.canvas_agent as _ca

    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    # Yield one tick so any parallel `canvas_ops` in the same model turn registers first!
    await asyncio.sleep(0)
    if deps.canvas_ops_in_flight > 0:
        await deps.canvas_ops_idle_event.wait()
    async with deps.op_lock:
        probe_block = check_mid_turn_probe_write_block(deps)
        if probe_block:
            return probe_block
        if tc_id and tc_id in deps.executed_tool_calls:
            return f"TOOL_ALREADY_EXECUTED: {deps.executed_tool_calls[tc_id]}（幂等重放，请勿重复调用）"
        if getattr(deps, "pending_spec_confirmation", False):
            return "已向用户发出创作规格确认卡（ask_specs），请先结束本回合等待用户确认规格后再启动生成。"
        breaker = _check_loop_breaker(deps, "generate", items)
        if breaker:
            return breaker

        db = deps.db
        resolved_items: list[tuple[dict[str, Any], CanvasNode]] = []
        seen_target_ids: set[str] = set()
        errors: list[str] = []
        pending_reroll_increments: dict[str, int] = {}

        all_input_items = list(items or [])
        overflow_items = all_input_items[MAX_GENERATE_BATCH_ITEMS:]
        overflow_notice = ""
        if overflow_items:
            total_in = len(all_input_items)
            ovf_preview = "、".join(
                f"#{idx}({str(it.get('target') or '?').strip()})"
                if isinstance(it, dict)
                else f"#{idx}"
                for idx, it in enumerate(overflow_items[:12], start=MAX_GENERATE_BATCH_ITEMS + 1)
            )
            if len(overflow_items) > 12:
                ovf_preview += f" 等共 {len(overflow_items)} 项"
            overflow_notice = (
                f"\n⚠️ 超出单批生成上限（{MAX_GENERATE_BATCH_ITEMS}项）："
                f"第 {MAX_GENERATE_BATCH_ITEMS + 1}~{total_in} 项（{ovf_preview}）尚未派发，"
                "请在本批后继续调用 generate 补齐。"
            )

        pref_ids = deps.selected_node_ids or None
        batch_raw_items = [
            raw for raw in all_input_items[:MAX_GENERATE_BATCH_ITEMS] if isinstance(raw, dict)
        ]
        item_resolved_nids: list[tuple[dict[str, Any], str, str | None]] = []
        unique_target_nids: list[str] = []
        seen_uq_nids: set[str] = set()
        for raw in batch_raw_items:
            tok = str(raw.get("target") or "").strip()
            nid = deps.aliases.resolve(tok, preferred_ids=pref_ids)
            item_resolved_nids.append((raw, tok, nid))
            if nid and nid not in seen_uq_nids:
                seen_uq_nids.add(nid)
                unique_target_nids.append(nid)

        nodes_by_id: dict[str, CanvasNode] = {}
        if unique_target_nids:
            fetched_targets = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(
                            CanvasNode.canvas_id == deps.canvas_id,
                            CanvasNode.id.in_(unique_target_nids),
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            nodes_by_id = {n.id: n for n in fetched_targets}

        lock_cand_ids = [
            nid
            for nid in unique_target_nids
            if nid in nodes_by_id
            and not is_group_node(nodes_by_id[nid])
            and nodes_by_id[nid].status not in ("generating", "queued")
        ]
        locked_node_ids: set[str] = set()
        if lock_cand_ids:
            if getattr(_ca, "is_node_locked", None) is _default_is_node_locked:
                locked_node_ids = await is_nodes_locked_batch(lock_cand_ids)
            else:
                for l_nid in lock_cand_ids:
                    if await _ca.is_node_locked(l_nid):
                        locked_node_ids.add(l_nid)

        for raw, tok, nid in item_resolved_nids:
            nd = nodes_by_id.get(nid) if nid else None
            if nd is None or is_group_node(nd):
                hint_str = _fuzzy_missing_target_hint(deps, tok)
                errors.append(f"目标 {tok} 不存在{hint_str}")
                continue
            if nd.id in seen_target_ids:
                errors.append(f"节点「{nd.title}」在同一批次中重复指定，已去重跳过")
                continue
            if dict(nd.config or {}).get("locked"):
                errors.append(
                    f"节点「{nd.title}」已锁定，不可生成"
                    "（Agent 无权解锁，严禁提议帮用户解锁；请建议新建派生节点或请用户自行在节点菜单解锁）"
                )
                continue
            if nd.id in deps.active_node_ids:
                errors.append(f"节点「{nd.title}」正由用户编辑中，暂不可生成")
                continue
            if nd.status in ("generating", "queued") or nd.id in locked_node_ids:
                errors.append(f"节点「{nd.title}」已在生成队列中")
                continue
            if deps.node_retry_counts.get(nd.id, 0) >= MAX_NODE_AUTO_RETRIES:
                errors.append(
                    f"节点「{nd.title}」在本轮已失败 {MAX_NODE_AUTO_RETRIES} 次，"
                    "达到单节点自动重试上限，禁止重复重试"
                )
                continue
            nd_out = dict(nd.output or {})
            has_done_output = bool(
                nd.status == "done"
                and (nd_out.get("url") or str(nd_out.get("text") or "").strip())
            )
            next_reroll: int | None = None
            if has_done_output:
                next_reroll = deps.node_aesthetic_reroll_counts.get(nd.id, 0) + 1
                if next_reroll > MAX_NODE_AESTHETIC_REROLLS:
                    errors.append(
                        f"节点「{nd.title}」已达单轮自发审美重抽上限（{MAX_NODE_AESTHETIC_REROLLS}次），"
                        "禁止继续自动重跑；请调用 ui_action(kind='compare_candidates') "
                        "展示现有版本供用户比稿或先向用户请示"
                    )
                    continue
            if raw.get("model") is not None and str(raw.get("model")).strip() != "":
                norm_req_m, req_m_err = normalize_node_model_spec(nd.node_type, raw.get("model"))
                if req_m_err is not None:
                    errors.append(f"节点「{nd.title}」{req_m_err}")
                    continue
                raw = {**raw, "model": norm_req_m}
            if next_reroll is not None:
                pending_reroll_increments[nd.id] = next_reroll
            seen_target_ids.add(nd.id)
            resolved_items.append((raw, nd))

        if not resolved_items:
            return "无法派发生成：" + "；".join(errors or ["参数列表为空"]) + overflow_notice

        upstream_by_target: dict[str, set[str]] = {}
        edge_slots_by_target: dict[str, list[tuple[str, str]]] = {}
        cvs_edges_all = list(
            (
                await db.scalars(
                    select(CanvasEdge).where(CanvasEdge.canvas_id == deps.canvas_id)
                )
            ).all()
        )
        for ce in cvs_edges_all:
            if _is_derived_provenance_edge(ce):
                continue
            upstream_by_target.setdefault(ce.target_node_id, set()).add(ce.source_node_id)
            ce_meta = ce.edge_meta if isinstance(getattr(ce, "edge_meta", None), dict) else {}
            ce_slot = str(ce_meta.get("slot") or "").strip().lower()
            edge_slots_by_target.setdefault(ce.target_node_id, []).append((ce.source_node_id, ce_slot))

        all_upstream_ids = {
            src_id
            for _, nd in resolved_items
            for src_id in upstream_by_target.get(nd.id, set())
        }
        for raw, _ in resolved_items:
            for dep_tok in _as_str_list(raw.get("depends_on")):
                dep_nid_u = deps.aliases.resolve(dep_tok, preferred_ids=pref_ids)
                if dep_nid_u:
                    all_upstream_ids.add(dep_nid_u)
        upstream_node_types: dict[str, str] = {}
        upstream_nodes_by_id: dict[str, CanvasNode] = dict(nodes_by_id)
        if all_upstream_ids:
            up_rows = list(
                (
                    await db.scalars(
                        select(CanvasNode).where(
                            CanvasNode.canvas_id == deps.canvas_id,
                            CanvasNode.id.in_(list(all_upstream_ids)),
                        )
                    )
                ).all()
            )
            for ur in up_rows:
                upstream_node_types[ur.id] = ur.node_type
                upstream_nodes_by_id[ur.id] = ur

        batch_mod_counts: dict[str, int] = {}
        for _, nd in resolved_items:
            batch_mod_counts[nd.node_type] = batch_mod_counts.get(nd.node_type, 0) + 1
        batch_has_video = batch_mod_counts.get("video", 0) > 0

        explicit_cids = [
            str(cid).strip()
            for cid in list(getattr(deps, "explicit_character_ids", None) or [])
            if str(cid or "").strip()
        ]
        eff_char_cards = (
            await _load_effective_character_cards(deps)
            if (
                not getattr(deps, "character_cards", None)
                or explicit_cids
                or any(
                    "@" in str(raw.get("prompt") or "")
                    or "@" in str((nd_chk.config or {}).get("prompt") or "")
                    or raw.get("character_ids")
                    or (isinstance(raw.get("params"), dict) and raw["params"].get("character_ids"))
                    or (
                        isinstance((nd_chk.config or {}).get("params"), dict)
                        and ((nd_chk.config or {})["params"]).get("character_ids")
                    )
                    or (
                        isinstance((nd_chk.config or {}).get("params"), dict)
                        and ((nd_chk.config or {})["params"]).get("_explicit_character_ids")
                    )
                    for raw, nd_chk in resolved_items
                )
            )
            else list(getattr(deps, "character_cards", None) or [])
        )

        def _compute_effective_prompt(
            raw_it: dict[str, Any],
            nd_it: CanvasNode,
            *,
            eff_model: str | None = None,
            eff_params: dict[str, Any] | None = None,
        ) -> str:
            return _compute_effective_prompt_for_node(
                raw_it, nd_it, eff_model=eff_model, eff_params=eff_params
            )

        def _resolve_item_effective_model(
            raw_it: dict[str, Any],
            nd_it: CanvasNode,
            merged_p_it: dict[str, Any],
            ep_mask_it: dict[str, Any] | None,
            *,
            item_has_explicit_chars: bool,
            explicit_char_ids: list[str] | None = None,
            remaining_budget_cny: float | None = None,
        ) -> tuple[str | None, bool]:
            """Return `(canonical_model_spec, is_auto_routed)`."""
            cfg_it = dict(nd_it.config or {})
            eff_user_txt = deps.latest_user_text or deps.goal
            eff_tier = getattr(deps, "media_tier", "auto")

            ref_img_cnt = 0
            frame_img_cnt = 0
            has_lf_edge_it = False
            ref_vid_cnt = 0
            ref_aud_cnt = 0
            has_mm_vid_ref = False
            connected_sources = upstream_by_target.get(nd_it.id, set())
            for src_eid, raw_sl in edge_slots_by_target.get(nd_it.id, []):
                norm_sl, _ = normalize_edge_slot(raw_sl)
                if norm_sl in ("first_frame", "last_frame"):
                    if upstream_node_types.get(src_eid) == "image":
                        frame_img_cnt += 1
                    if norm_sl == "last_frame":
                        has_lf_edge_it = True
                    continue
                if norm_sl in ("audio_drive", "video_ref") or raw_sl in (
                    "audio_drive",
                    "ref_audio",
                    "video_ref",
                    "ref_video",
                ):
                    has_mm_vid_ref = True
                stype = upstream_node_types.get(src_eid)
                if stype == "image":
                    ref_img_cnt += 1
                elif stype == "video":
                    ref_vid_cnt += 1
                elif stype == "audio":
                    ref_aud_cnt += 1

            extra_dep_sources: set[str] = set()
            for d_tok in _as_str_list(raw_it.get("depends_on")):
                d_nid = deps.aliases.resolve(d_tok, preferred_ids=pref_ids)
                if d_nid and d_nid not in connected_sources and d_nid not in extra_dep_sources:
                    extra_dep_sources.add(d_nid)
                    stype = upstream_node_types.get(d_nid)
                    if stype == "image":
                        ref_img_cnt += 1
                    elif stype == "video":
                        ref_vid_cnt += 1
                    elif stype == "audio":
                        ref_aud_cnt += 1

            if nd_it.node_type in ("video", "audio") and (
                ref_vid_cnt > 0 or (nd_it.node_type == "video" and ref_aud_cnt > 0)
            ):
                has_mm_vid_ref = True

            eff_prompt = str(raw_it.get("prompt") or cfg_it.get("prompt") or "")
            matched_char_ref_cnt = 0
            if nd_it.node_type == "image" and eff_char_cards:
                eff_char_prompt = _compute_effective_prompt(
                    raw_it, nd_it, eff_params=merged_p_it
                )
                _cnt_skip_cc, _cnt_req_at_cc = classify_image_studio_char_card_policy(
                    eff_char_prompt, merged_p_it
                )
                matched_ccs_m = (
                    []
                    if _cnt_skip_cc
                    else match_character_cards_in_prompt(
                        eff_char_prompt,
                        eff_char_cards,
                        explicit_ids=None if _cnt_req_at_cc else (explicit_char_ids or None),
                        order_by_appearance=True,
                        require_at_prefix=_cnt_req_at_cc,
                    )
                )
                seen_cc_urls: set[str] = set()
                seen_cc_sids: set[str] = set()
                for cc_m in matched_ccs_m:
                    if not isinstance(cc_m, dict):
                        continue
                    new_u = {
                        str(u).strip()
                        for u in list(cc_m.get("reference_image_urls") or [])
                        if str(u or "").strip()
                    } - seen_cc_urls
                    new_s = {
                        str(s).strip()
                        for s in list(cc_m.get("source_node_ids") or [])
                        if str(s or "").strip() and str(s).strip() != nd_it.id
                    } - seen_cc_sids
                    seen_cc_urls.update(new_u)
                    seen_cc_sids.update(new_s)
                    matched_char_ref_cnt += max(len(new_u), len(new_s))
            eff_ref_img_cnt = max(ref_img_cnt, matched_char_ref_cnt)

            locked_models_map = getattr(deps, "approval_user_locked_models", None) or {}
            if nd_it.id in locked_models_map and str(locked_models_map[nd_it.id] or "").strip():
                norm_usr_lock, _ = normalize_node_model_spec(
                    nd_it.node_type, locked_models_map[nd_it.id]
                )
                return norm_usr_lock or str(locked_models_map[nd_it.id]).strip(), False

            has_ff_p_it = bool(
                str(merged_p_it.get("first_frame_url") or merged_p_it.get("first_frame") or "").strip()
            )
            has_lf_p_it = bool(
                has_lf_edge_it
                or str(merged_p_it.get("last_frame_url") or merged_p_it.get("last_frame") or "").strip()
            )
            eff_guard_img_cnt = (
                max(
                    eff_ref_img_cnt + frame_img_cnt,
                    (1 if has_ff_p_it else 0) + (1 if has_lf_p_it else 0),
                )
                if nd_it.node_type == "video"
                else eff_ref_img_cnt
            )
            guard_p_it = (
                {**merged_p_it, "last_frame_url": "__connected_last_frame__"}
                if (
                    nd_it.node_type == "video"
                    and has_lf_edge_it
                    and not merged_p_it.get("last_frame_url")
                )
                else merged_p_it
            )
            has_img_refs_it = bool(
                eff_guard_img_cnt > 0
                or has_ff_p_it
                or has_lf_p_it
                or (
                    isinstance(merged_p_it.get("reference_images"), list)
                    and len(merged_p_it["reference_images"]) > 0
                )
            )

            if raw_it.get("model"):
                norm_exp, _ = normalize_node_model_spec(nd_it.node_type, raw_it.get("model"))
                cand_exp = norm_exp or str(raw_it["model"]).strip()
                guarded_m, was_downshifted = enforce_economy_tier_model_guard(
                    nd_it.node_type,
                    cand_exp,
                    media_tier=eff_tier,
                    user_text=eff_user_txt,
                    params=guard_p_it,
                    prompt=eff_prompt,
                    ref_image_count=eff_guard_img_cnt,
                    ref_video_count=ref_vid_cnt,
                    ref_audio_count=ref_aud_cnt,
                    has_image_refs=has_img_refs_it,
                )
                return guarded_m, was_downshifted
            existing_cfg_m = cfg_it.get("model")
            if existing_cfg_m and cfg_it.get("model_source") != "auto":
                norm_locked, _ = normalize_node_model_spec(nd_it.node_type, existing_cfg_m)
                cand_locked = norm_locked or str(existing_cfg_m).strip()
                guarded_locked, was_downshifted = enforce_economy_tier_model_guard(
                    nd_it.node_type,
                    cand_locked,
                    media_tier=eff_tier,
                    user_text=eff_user_txt,
                    params=guard_p_it,
                    prompt=eff_prompt,
                    ref_image_count=eff_guard_img_cnt,
                    ref_video_count=ref_vid_cnt,
                    ref_audio_count=ref_aud_cnt,
                    has_image_refs=has_img_refs_it,
                )
                return guarded_locked, was_downshifted
            if nd_it.node_type not in ("image", "video", "audio", "text"):
                norm_other, _ = normalize_node_model_spec(nd_it.node_type, existing_cfg_m)
                return norm_other, False

            nd_out_it = dict(nd_it.output or {})
            is_refining = bool(
                nd_it.status == "done" and (nd_out_it.get("url") or nd_out_it.get("versions"))
            )
            m_settings = getattr(getattr(deps, "models", None), "settings", None)
            has_dashscope_cfg = (
                bool(m_settings.dashscope_api_key and m_settings.dashscope_base_url)
                if m_settings is not None
                else None
            )
            has_dashscope_audio_cfg = (
                bool(m_settings.dashscope_api_key) if m_settings is not None else None
            )
            has_dashscope_key_cfg = bool(m_settings and m_settings.dashscope_api_key)
            has_minimax_cfg = bool(m_settings and getattr(m_settings, "minimax_api_key", None))
            has_kling_cfg = bool(m_settings and _has_kling_creds_in_settings(m_settings))
            has_deepseek_cfg = (
                bool(m_settings.deepseek_api_key) if m_settings is not None else None
            )
            has_ark_cfg = (
                bool(m_settings.volcengine_ark_api_key) if m_settings is not None else None
            )
            has_speech_cfg = (
                bool(
                    m_settings.volcengine_speech_api_key
                    or (
                        m_settings.volcengine_speech_app_id
                        and m_settings.volcengine_speech_access_token
                    )
                )
                if m_settings is not None
                else None
            )
            has_volc_icl_cfg = (
                bool(has_speech_cfg and getattr(m_settings, "volcengine_icl_speaker_id", None))
                if m_settings is not None
                else None
            )
            if nd_it.node_type == "audio":
                eff_aud_prompt_for_route = _compute_effective_prompt(
                    raw_it, nd_it, eff_params=merged_p_it
                )
                chosen_m = resolve_audio_smart_default_with_cards(
                    media_tier=eff_tier,
                    user_text=eff_user_txt,
                    title=nd_it.title or "",
                    prompt=eff_aud_prompt_for_route,
                    params=merged_p_it,
                    batch_modality_count=batch_mod_counts.get(nd_it.node_type, 1),
                    batch_has_video=batch_has_video,
                    has_inpaint_mask=bool(ep_mask_it),
                    upstream_image_ref_count=eff_ref_img_cnt,
                    upstream_video_ref_count=ref_vid_cnt,
                    upstream_audio_ref_count=ref_aud_cnt,
                    has_multimodal_video_ref=has_mm_vid_ref,
                    has_explicit_characters=bool(item_has_explicit_chars),
                    is_refining_existing_output=is_refining,
                    remaining_budget_cny=remaining_budget_cny,
                    dashscope_enabled=has_dashscope_cfg,
                    dashscope_audio_enabled=has_dashscope_audio_cfg,
                    dashscope_key_enabled=has_dashscope_key_cfg,
                    ark_enabled=has_ark_cfg,
                    speech_enabled=has_speech_cfg,
                    volcengine_icl_enabled=has_volc_icl_cfg,
                    minimax_enabled=has_minimax_cfg,
                    kling_enabled=has_kling_cfg,
                    deepseek_enabled=has_deepseek_cfg,
                    character_cards=eff_char_cards,
                    explicit_character_ids=explicit_char_ids,
                )
            else:
                eff_route_img_cnt = (
                    max(eff_ref_img_cnt, frame_img_cnt)
                    if nd_it.node_type == "video"
                    else eff_ref_img_cnt
                )
                route_p_it = (
                    {**merged_p_it, "last_frame_url": "__connected_last_frame__"}
                    if (
                        nd_it.node_type == "video"
                        and has_lf_edge_it
                        and not merged_p_it.get("last_frame_url")
                    )
                    else merged_p_it
                )
                chosen_m = resolve_smart_default_node_model(
                    nd_it.node_type,
                    media_tier=eff_tier,
                    user_text=eff_user_txt,
                    title=nd_it.title or "",
                    prompt=eff_prompt,
                    params=route_p_it,
                    batch_modality_count=batch_mod_counts.get(nd_it.node_type, 1),
                    batch_has_video=batch_has_video,
                    has_inpaint_mask=bool(ep_mask_it),
                    upstream_image_ref_count=eff_route_img_cnt,
                    upstream_video_ref_count=ref_vid_cnt,
                    upstream_audio_ref_count=ref_aud_cnt,
                    has_multimodal_video_ref=has_mm_vid_ref,
                    has_explicit_characters=bool(
                        item_has_explicit_chars or matched_char_ref_cnt > 0
                    ),
                    is_refining_existing_output=is_refining,
                    remaining_budget_cny=remaining_budget_cny,
                    dashscope_enabled=has_dashscope_cfg,
                    dashscope_audio_enabled=has_dashscope_audio_cfg,
                    dashscope_key_enabled=has_dashscope_key_cfg,
                    ark_enabled=has_ark_cfg,
                    speech_enabled=has_speech_cfg,
                    volcengine_icl_enabled=has_volc_icl_cfg,
                    minimax_enabled=has_minimax_cfg,
                    kling_enabled=has_kling_cfg,
                    deepseek_enabled=has_deepseek_cfg,
                )
            return chosen_m, True

        eff_gen_mode = normalize_generation_mode(getattr(deps, "generation_mode", "smart"))
        if eff_gen_mode == "manual":
            updated_nodes: list[CanvasNode] = []
            manual_changesets: list[dict[str, Any]] = []
            manual_mask_keys: list[str] = []
            try:
                for raw, nd in resolved_items:
                    before_snap = _node_snapshot(nd)
                    cfg = dict(nd.config or {})
                    clean_cfg_p = dict(cfg.get("params") or {})
                    pending_cfg_mask_url_m = (
                        str(clean_cfg_p.pop("mask_url", None) or "").strip() or None
                    )
                    raw_cfg_bbox_m = clean_cfg_p.pop("mask_bbox_pct", None)
                    pending_cfg_mask_bbox_m = (
                        dict(raw_cfg_bbox_m) if isinstance(raw_cfg_bbox_m, dict) else None
                    )
                    raw_cfg_ep_m = clean_cfg_p.pop("_ephemeral_inpaint", None)
                    pending_cfg_ep_m = (
                        dict(raw_cfg_ep_m) if isinstance(raw_cfg_ep_m, dict) else None
                    )
                    persisted_cfg_cids_m = _as_str_list(
                        clean_cfg_p.pop("_explicit_character_ids", None)
                    )
                    clean_cfg_p.pop("draft_task_id", None)
                    raw_p_manual = raw.get("params")
                    merged_manual_p = {
                        **clean_cfg_p,
                        **(dict(raw_p_manual) if isinstance(raw_p_manual, dict) else {}),
                    }
                    if nd.node_type == "video" and isinstance(raw_p_manual, dict):
                        sync_video_mode_params(merged_manual_p, raw_p_manual)
                    ep_manual = await _maybe_inherit_spatial_annotation_mask(
                        nd=nd,
                        raw_item=raw,
                        merged_params=merged_manual_p,
                        deps=deps,
                        upstream_by_target=upstream_by_target,
                        pending_cfg_mask_url=pending_cfg_mask_url_m,
                        pending_cfg_mask_bbox=pending_cfg_mask_bbox_m,
                        pending_cfg_ephemeral=pending_cfg_ep_m,
                        uploaded_keys_out=manual_mask_keys,
                    )
                    if nd.node_type == "audio":
                        pre_manual_prompt = _compute_effective_prompt(
                            raw, nd, eff_params=merged_manual_p
                        )
                        item_manual_cids = _resolve_item_character_ids(
                            raw_item=raw,
                            nd=nd,
                            prompt_val=pre_manual_prompt,
                            params_val=merged_manual_p,
                            explicit_cids=explicit_cids,
                            cards=eff_char_cards,
                            batch_len=len(resolved_items),
                            persisted_cids=persisted_cfg_cids_m,
                        )
                        manual_m, manual_is_auto = _resolve_item_effective_model(
                            raw,
                            nd,
                            merged_manual_p,
                            ep_manual,
                            item_has_explicit_chars=bool(item_manual_cids),
                            explicit_char_ids=item_manual_cids,
                            remaining_budget_cny=deps.cost.remaining_cny,
                        )
                        if nd.node_type == "video" and manual_m:
                            clamp_video_params_for_model(manual_m, merged_manual_p)
                        eff_manual_prompt = _compute_effective_prompt(
                            raw, nd, eff_model=manual_m, eff_params=merged_manual_p
                        )
                    else:
                        eff_manual_prompt = _compute_effective_prompt(
                            raw, nd, eff_params=merged_manual_p
                        )
                        item_manual_cids = _resolve_item_character_ids(
                            raw_item=raw,
                            nd=nd,
                            prompt_val=eff_manual_prompt,
                            params_val=merged_manual_p,
                            explicit_cids=explicit_cids,
                            cards=eff_char_cards,
                            batch_len=len(resolved_items),
                            persisted_cids=persisted_cfg_cids_m,
                        )
                        manual_m, manual_is_auto = _resolve_item_effective_model(
                            raw,
                            nd,
                            merged_manual_p,
                            ep_manual,
                            item_has_explicit_chars=bool(item_manual_cids),
                            explicit_char_ids=item_manual_cids,
                            remaining_budget_cny=deps.cost.remaining_cny,
                        )
                        if nd.node_type == "video" and manual_m:
                            clamp_video_params_for_model(manual_m, merged_manual_p)
                        eff_manual_prompt = _compute_effective_prompt(
                            raw, nd, eff_model=manual_m, eff_params=merged_manual_p
                        )
                    manual_audio_task = (
                        resolve_seed_audio_1_5_task(manual_m, merged_manual_p)
                        if nd.node_type == "audio"
                        else None
                    )
                    if manual_audio_task == "dubbing":
                        cfg["prompt"] = ""
                    elif raw.get("prompt"):
                        cfg["prompt"] = eff_manual_prompt
                    if manual_m:
                        cfg["model"] = manual_m
                        if nd.id in (getattr(deps, "approval_user_locked_models", None) or {}):
                            cfg["model_source"] = "user"
                        elif manual_is_auto:
                            cfg["model_source"] = "auto"
                        elif bool(str(raw.get("model") or "").strip()):
                            cfg["model_source"] = "agent"
                    if ep_manual:
                        merged_manual_p["_ephemeral_inpaint"] = ep_manual
                    if item_manual_cids:
                        merged_manual_p["_explicit_character_ids"] = list(item_manual_cids)
                    cfg["params"] = merged_manual_p
                    nd.config = cfg
                    nd.status = _reset_cancelled_node_status(nd)
                    nd.execution_mode = "manual"
                    flag_modified(nd, "config")
                    updated_nodes.append(nd)
                    manual_changesets.append(
                        {
                            "entry_id": new_changeset_entry_id(),
                            "kind": "update_node",
                            "node_id": nd.id,
                            "title": nd.title,
                            "before": before_snap,
                            **({"tool_call_id": tc_id} if tc_id else {}),
                        }
                    )
                await db.commit()
            except BaseException as exc:
                async def _cleanup_manual_fail() -> None:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    await cleanup_orphan_storage_keys(deps.storage, manual_mask_keys)

                try:
                    await asyncio.shield(asyncio.wait_for(_cleanup_manual_fail(), timeout=5.0))
                except BaseException:
                    pass
                if isinstance(exc, Exception):
                    return f"手动模式写入提示词与参数异常已回滚：{exc}"
                raise
            for mc in manual_changesets:
                mc_nd = next((u for u in updated_nodes if u.id == mc["node_id"]), None)
                if mc_nd is not None:
                    mc["after_updated_at"] = mc_nd.updated_at.isoformat() if mc_nd.updated_at else ""
                    mc["after_version"] = int(mc_nd.version or 1)
            deps.changeset.extend(manual_changesets)
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={
                        "actor": "agent",
                        "run_id": deps.run_id,
                        "nodes": [serialize_node_for_sse(n) for n in updated_nodes],
                        "edges": [],
                    },
                ),
            )
            await emit_step(
                deps,
                tool="generate",
                summary=f"手动模式：已为 {len(updated_nodes)} 个节点写好提示词",
                node_ids=[n.id for n in updated_nodes],
                tool_call_id=tc_id,
            )
            manual_out = (
                f"当前为「手动」模式：已为 {len(updated_nodes)} 个节点写入提示词与参数，"
                "请提示用户点击节点上的「生成」按钮开始。"
                + overflow_notice
            )
            if tc_id:
                deps.executed_tool_calls[tc_id] = manual_out
            if deps.run_id:
                from app.orchestration.lease import _coerce_lease_epoch, _persist_run_state

                await _persist_run_state(
                    deps.run_id, deps, lease_epoch=_coerce_lease_epoch(deps)
                )
            return manual_out

        # Pre-validate depends_on targets & merge node params BEFORE estimating cost!
        existing_active_by_node: dict[str, str] = {}
        completed_nodes_in_run: set[str] = set()
        prior_task_ids = list(
            dict.fromkeys(
                [
                    *list(deps.active_generation_task_ids or []),
                    *list(deps.waiting_approval_task_ids or []),
                ]
            )
        )
        if prior_task_ids:
            act_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(TaskItem.id.in_(prior_task_ids))
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            for ar in act_rows:
                if ar.target_node_id:
                    if ar.status in ("pending", "ready", "running"):
                        existing_active_by_node[ar.target_node_id] = ar.id
                    elif ar.status == "completed":
                        completed_nodes_in_run.add(ar.target_node_id)

        batch_node_ids = {nd.id for _, nd in resolved_items}
        for raw, nd in resolved_items:
            for dep_tok in _as_str_list(raw.get("depends_on")):
                dep_nid = deps.aliases.resolve(dep_tok, preferred_ids=pref_ids)
                if not dep_nid:
                    return (
                        f"无法派发生成：节点「{nd.title}」的 depends_on 引用 `{dep_tok}` "
                        "无法解析，请检查别名或 ref。"
                    )
                if (
                    dep_nid not in batch_node_ids
                    and dep_nid not in existing_active_by_node
                    and dep_nid not in completed_nodes_in_run
                ):
                    dep_nd = upstream_nodes_by_id.get(dep_nid) or await db.get(CanvasNode, dep_nid)
                    if dep_nd is None or dep_nd.status != "done":
                        return (
                            f"无法派发生成：节点「{nd.title}」依赖的前置节点 `{dep_tok}` "
                            "尚未生成且不在本批任务中。"
                        )

        batch_est = 0.0
        batch_has_unpriced = False
        inherited_mask_keys: list[str] = []
        per_item_mask_keys: list[list[str]] = []
        per_item_est: list[float] = []
        merged_params_list: list[dict[str, Any]] = []
        ephemeral_inpaint_list: list[dict[str, Any] | None] = []
        resolved_models_list: list[tuple[str | None, bool]] = []
        item_prompts_list: list[str] = []
        item_cids_list: list[list[str]] = []
        try:
            for raw, nd in resolved_items:
                cfg = dict(nd.config or {})
                clean_cfg_p = dict(cfg.get("params") or {})
                pending_cfg_mask_url = str(clean_cfg_p.pop("mask_url", None) or "").strip() or None
                raw_cfg_bbox = clean_cfg_p.pop("mask_bbox_pct", None)
                pending_cfg_mask_bbox = dict(raw_cfg_bbox) if isinstance(raw_cfg_bbox, dict) else None
                raw_cfg_ep = clean_cfg_p.pop("_ephemeral_inpaint", None)
                pending_cfg_ep = dict(raw_cfg_ep) if isinstance(raw_cfg_ep, dict) else None
                persisted_cfg_cids = _as_str_list(
                    clean_cfg_p.pop("_explicit_character_ids", None)
                )
                clean_cfg_p.pop("draft_task_id", None)
                raw_p = raw.get("params")
                merged_p = {
                    **clean_cfg_p,
                    **(dict(raw_p) if isinstance(raw_p, dict) else {}),
                }
                if nd.node_type == "video" and isinstance(raw_p, dict):
                    sync_video_mode_params(merged_p, raw_p)
                item_mask_keys: list[str] = []
                ep_inpaint = await _maybe_inherit_spatial_annotation_mask(
                    nd=nd,
                    raw_item=raw,
                    merged_params=merged_p,
                    deps=deps,
                    upstream_by_target=upstream_by_target,
                    pending_cfg_mask_url=pending_cfg_mask_url,
                    pending_cfg_mask_bbox=pending_cfg_mask_bbox,
                    pending_cfg_ephemeral=pending_cfg_ep,
                    uploaded_keys_out=item_mask_keys,
                )
                if item_mask_keys:
                    inherited_mask_keys.extend(item_mask_keys)
                per_item_mask_keys.append(item_mask_keys)
                rem_bgt = (
                    max(0.0, deps.cost.remaining_cny - batch_est)
                    if deps.cost.remaining_cny is not None
                    else None
                )
                if nd.node_type == "audio":
                    pre_prompt_i = _compute_effective_prompt(raw, nd, eff_params=merged_p)
                    item_cids_i = _resolve_item_character_ids(
                        raw_item=raw,
                        nd=nd,
                        prompt_val=pre_prompt_i,
                        params_val=merged_p,
                        explicit_cids=explicit_cids,
                        cards=eff_char_cards,
                        batch_len=len(resolved_items),
                        persisted_cids=persisted_cfg_cids,
                    )
                    model_cand, model_is_auto = _resolve_item_effective_model(
                        raw,
                        nd,
                        merged_p,
                        ep_inpaint,
                        item_has_explicit_chars=bool(item_cids_i),
                        explicit_char_ids=item_cids_i,
                        remaining_budget_cny=rem_bgt,
                    )
                    if nd.node_type == "video" and model_cand:
                        clamp_video_params_for_model(model_cand, merged_p)
                    prompt_val_i = _compute_effective_prompt(
                        raw, nd, eff_model=model_cand, eff_params=merged_p
                    )
                else:
                    prompt_val_i = _compute_effective_prompt(raw, nd, eff_params=merged_p)
                    item_cids_i = _resolve_item_character_ids(
                        raw_item=raw,
                        nd=nd,
                        prompt_val=prompt_val_i,
                        params_val=merged_p,
                        explicit_cids=explicit_cids,
                        cards=eff_char_cards,
                        batch_len=len(resolved_items),
                        persisted_cids=persisted_cfg_cids,
                    )
                    model_cand, model_is_auto = _resolve_item_effective_model(
                        raw,
                        nd,
                        merged_p,
                        ep_inpaint,
                        item_has_explicit_chars=bool(item_cids_i),
                        explicit_char_ids=item_cids_i,
                        remaining_budget_cny=rem_bgt,
                    )
                    if nd.node_type == "video" and model_cand:
                        clamp_video_params_for_model(model_cand, merged_p)
                    prompt_val_i = _compute_effective_prompt(
                        raw, nd, eff_model=model_cand, eff_params=merged_p
                    )
                item_prompts_list.append(prompt_val_i)
                item_cids_list.append(item_cids_i)
                merged_params_list.append(merged_p)
                ephemeral_inpaint_list.append(ep_inpaint)
                resolved_models_list.append((model_cand, model_is_auto))
                pricing_p_i = (
                    {**merged_p, "prompt": prompt_val_i}
                    if nd.node_type == "audio"
                    else merged_p
                )
                est, unpriced = estimate_generation_cost_cny(nd.node_type, model_cand, pricing_p_i)
                if unpriced:
                    batch_has_unpriced = True
                per_item_est.append(est)
                batch_est += est

            non_voice_tokens = (
                "separate",
                "split",
                "stem",
                "stems",
                "dubbing",
                "dub",
                "translate_dub",
                "music",
                "sfx",
                "bgm",
                "sound_effect",
            )
            voice_audio_task_indices: list[int] = []
            for it_idx, ((_raw_v, nd_v), (m_v, _), p_v) in enumerate(
                zip(resolved_items, resolved_models_list, merged_params_list, strict=False)
            ):
                if nd_v.node_type != "audio":
                    continue
                t15_v = resolve_seed_audio_1_5_task(m_v, p_v)
                raw_task_v = str(p_v.get("audio_task_type") or "").strip().lower()
                raw_purp_v = str(p_v.get("purpose") or "").strip().lower()
                if (
                    t15_v not in ("separate", "dubbing")
                    and raw_task_v not in non_voice_tokens
                    and raw_purp_v not in non_voice_tokens
                ):
                    voice_audio_task_indices.append(it_idx)
            is_single_audio_voice_dispatch = len(voice_audio_task_indices) == 1
            counted_voice_item_idx = (
                voice_audio_task_indices[0] if is_single_audio_voice_dispatch else -1
            )

            if (
                is_single_audio_voice_dispatch
                and int(getattr(deps, "turn_audio_voice_dispatches", 0) or 0)
                >= MAX_TURN_AUDIO_VOICE_DISPATCHES
            ):
                if inherited_mask_keys:
                    await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                return (
                    "已触发单轮人声配音重抽止损上限（同一轮对话最多连续派发 2 次配音生成）："
                    "请立即停止改模型或新建节点反复重抽，直接向用户汇报当前已生成的音频版本"
                    "（或用零成本 audio_clip 裁剪/保调变速提供候选）交由用户试听拍板。"
                )

            # Fail-closed: under default `smart` ("confirm before generate") — or any
            # non-`auto` mode, OR when any single task exceeds `HIGH_COST_APPROVAL_THRESHOLD_CNY`
            # (`> ¥10`) — EVERY paid generation batch pauses in `waiting_approval`.
            high_cost_indices = {
                idx_e
                for idx_e, est_v in enumerate(per_item_est)
                if requires_high_cost_approval(est_v)
            }
            has_high_cost_guard = bool(high_cost_indices)
            needs_approval = (eff_gen_mode != "auto") or has_high_cost_guard

            async def _abort_missing_keys(missing_msgs: list[str]) -> str:
                await emit_step(
                    deps,
                    tool="generate",
                    summary="缺少对应模态 API Key，已保留节点与提示词",
                    node_ids=[nd.id for _, nd in resolved_items],
                    status="error",
                    tool_call_id=tc_id,
                )
                if not any(a.get("action") == "open_settings" for a in deps.client_actions):
                    deps.client_actions.append(
                        {
                            "action": "open_settings",
                            "node_ids": [],
                            "label": "去个人设置配置 API Key",
                        }
                    )
                    await _safe_publish(
                        deps.canvas_id,
                        CanvasEvent(
                            type="agent.client_action",
                            canvas_id=deps.canvas_id,
                            run_id=deps.run_id or None,
                            thread_id=deps.thread_id,
                            data={
                                "run_id": deps.run_id,
                                "action": "open_settings",
                                "label": "去个人设置配置 API Key",
                            },
                        ),
                    )
                await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                return (
                    "无法派发生成（缺少密钥）："
                    + "；".join(missing_msgs)
                    + "。画布节点与提示词均已保留，请提示用户前往个人设置配置对应 Key 后点击节点生成。"
                )

            # Video preflight guard (`[P1-6]`):
            # Kling 3.0 (non-Omni) & Kling 4.5 Preview forbid sending `last_frame` without `first_frame`.
            for (
                (_raw_vid_it, nd_vid_it),
                (eff_m_vid, _),
                p_vid_it,
                prm_vid_it,
                cids_vid_it,
            ) in zip(
                resolved_items,
                resolved_models_list,
                merged_params_list,
                item_prompts_list,
                item_cids_list,
                strict=False,
            ):
                if nd_vid_it.node_type != "video":
                    continue
                norm_vid_m, _ = normalize_node_model_spec("video", eff_m_vid)
                eff_vid_norm = (norm_vid_m or str(eff_m_vid or "")).strip().lower()
                if eff_vid_norm not in ("kling:kling-v3", "kling:kling-4.5-preview"):
                    continue
                has_lf_edge_v = False
                has_ff_edge_v = False
                has_other_img_edge_v = False
                lf_tokens_v: set[str] = set()
                for src_eid_v, raw_sl_v in edge_slots_by_target.get(nd_vid_it.id, []):
                    norm_sl_v, _ = normalize_edge_slot(raw_sl_v)
                    stype_v = upstream_node_types.get(src_eid_v)
                    if norm_sl_v == "last_frame" and stype_v in ("image", "video"):
                        has_lf_edge_v = True
                        lf_tokens_v.update({src_eid_v, f"node://{src_eid_v}"})
                        sn_lf = upstream_nodes_by_id.get(src_eid_v)
                        if sn_lf is not None:
                            s_out_lf = dict(sn_lf.output or {})
                            for u_k_lf in ("url", "last_frame_url"):
                                u_s_lf = str(s_out_lf.get(u_k_lf) or "").strip()
                                if u_s_lf:
                                    lf_tokens_v.add(u_s_lf)
                            if (sn_lf.title or "").strip():
                                lf_tokens_v.add((sn_lf.title or "").strip())
                    elif norm_sl_v == "first_frame" and stype_v in ("image", "video"):
                        has_ff_edge_v = True
                    elif stype_v == "image":
                        has_other_img_edge_v = True
                raw_vmode_v = str(
                    p_vid_it.get("omni_reference_task_type")
                    or p_vid_it.get("video_mode")
                    or ""
                ).strip().lower()
                raw_lf_param_v = (
                    str(p_vid_it.get("last_frame_url") or p_vid_it.get("last_frame") or "").strip()
                    if raw_vmode_v not in ("edit", "extend")
                    else ""
                )
                if raw_lf_param_v:
                    lf_tokens_v.add(raw_lf_param_v)
                if not (has_lf_edge_v or raw_lf_param_v):
                    continue
                raw_ff_param_v = (
                    str(
                        p_vid_it.get("first_frame_url") or p_vid_it.get("first_frame") or ""
                    ).strip()
                    if raw_vmode_v not in ("edit", "extend")
                    else ""
                )
                valid_ff_param_v = bool(
                    raw_ff_param_v
                    and not raw_ff_param_v.lower().startswith(("asset://", "asset-"))
                    and raw_ff_param_v not in lf_tokens_v
                )
                has_ref_img_param_v = any(
                    tok_r not in lf_tokens_v
                    and not tok_r.lower().startswith(("asset://", "asset-"))
                    for tok_r in _as_str_list(p_vid_it.get("reference_images"))
                )
                has_ff_v = bool(
                    has_ff_edge_v
                    or has_other_img_edge_v
                    or valid_ff_param_v
                    or has_ref_img_param_v
                )
                if not has_ff_v and eff_char_cards:
                    matched_vid_ccs = match_character_cards_in_prompt(
                        prm_vid_it or "",
                        eff_char_cards,
                        explicit_ids=cids_vid_it or None,
                    )
                    for m_vcc in matched_vid_ccs:
                        if not isinstance(m_vcc, dict):
                            continue
                        if any(
                            str(u or "").strip()
                            and not str(u).strip().lower().startswith(("asset://", "asset-"))
                            and str(u).strip() not in lf_tokens_v
                            for u in list(m_vcc.get("reference_image_urls") or [])
                        ) or any(
                            str(sid or "").strip()
                            and str(sid).strip() != nd_vid_it.id
                            and str(sid).strip() not in lf_tokens_v
                            for sid in list(m_vcc.get("source_node_ids") or [])
                        ):
                            has_ff_v = True
                            break
                if not has_ff_v:
                    await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                    return (
                        f"无法派发生成：节点「{nd_vid_it.title}」选用的可灵模型 `{eff_m_vid}` "
                        "在使用尾帧（last_frame）时必须同时绑定首帧画面（first_frame）。"
                        "请先用 canvas_ops 补充首帧连线（slot='first_frame'），"
                        "或将该尾帧连线改连至首帧槽位后再生成。"
                    )

            # Audio preflight guards (`[P1-7]`):
            # 1) Never dispatch pure BGM/SFX prompts to spoken-only TTS engines (or Seed Audio 1.0
            #    falling back to `deepseek-tts` without Volcengine Speech credentials).
            # 2) Never dispatch 0-ref voice-clone models (`cosyvoice-*` / `qwen3-tts-vc-*` /
            #    `seed-icl-2.0`) without upstream reference audio or an enrolled clone/speaker ID.
            m_settings_aud = getattr(getattr(deps, "models", None), "settings", None)
            has_ark_aud = bool(m_settings_aud and getattr(m_settings_aud, "volcengine_ark_api_key", None))
            has_speech_aud = bool(
                m_settings_aud
                and (
                    getattr(m_settings_aud, "volcengine_speech_api_key", None)
                    or (
                        getattr(m_settings_aud, "volcengine_speech_app_id", None)
                        and getattr(m_settings_aud, "volcengine_speech_access_token", None)
                    )
                )
            )
            has_mm_aud = bool(m_settings_aud and getattr(m_settings_aud, "minimax_api_key", None))
            has_ds_aud = bool(m_settings_aud and getattr(m_settings_aud, "dashscope_api_key", None))
            has_deepseek_aud = bool(m_settings_aud and getattr(m_settings_aud, "deepseek_api_key", None))
            vcl_rows_by_id: dict[str, UserVoiceClone | None] = {}
            if deps.requester_user_id and any(
                nd_a.node_type == "audio" and is_voice_clone_audio_model(str(m_a or ""))
                for (_, nd_a), (m_a, _) in zip(resolved_items, resolved_models_list, strict=False)
            ):
                candidate_vcl_ids: set[str] = set()
                for (_, nd_a), (m_a, _), p_a in zip(
                    resolved_items, resolved_models_list, merged_params_list, strict=False
                ):
                    if nd_a.node_type != "audio" or not is_voice_clone_audio_model(str(m_a or "")):
                        continue
                    for k_vcl in ("voice_clone_id", "voice_id", "speaker_id"):
                        tok_v = str(p_a.get(k_vcl) or "").strip()
                        if tok_v.lower().startswith("vcl_"):
                            candidate_vcl_ids.add(tok_v)
                for cc_v in eff_char_cards or []:
                    if not isinstance(cc_v, dict):
                        continue
                    for k_cc_v in ("voice_clone_id", "voice_id"):
                        tok_cc_v = str(cc_v.get(k_cc_v) or "").strip()
                        if tok_cc_v.lower().startswith("vcl_"):
                            candidate_vcl_ids.add(tok_cc_v)
                if candidate_vcl_ids:
                    vcl_rows_fetched = (
                        await db.scalars(
                            select(UserVoiceClone).where(
                                UserVoiceClone.id.in_(list(candidate_vcl_ids)),
                                UserVoiceClone.user_id == deps.requester_user_id,
                                UserVoiceClone.status == "ready",
                            )
                        )
                    ).all()
                    for v_row in vcl_rows_fetched:
                        vcl_rows_by_id[v_row.id] = v_row
                    for miss_id in candidate_vcl_ids:
                        vcl_rows_by_id.setdefault(miss_id, None)

            async def _check_vcl_token_compatible(
                vcl_tok: str, *, target_model_spec: str
            ) -> bool:
                clean_vcl_t = (vcl_tok or "").strip()
                if not clean_vcl_t or not clean_vcl_t.lower().startswith("vcl_"):
                    return False
                if not deps.requester_user_id:
                    return True
                if clean_vcl_t not in vcl_rows_by_id:
                    vcl_rows_by_id[clean_vcl_t] = await db.scalar(
                        select(UserVoiceClone).where(
                            UserVoiceClone.id == clean_vcl_t,
                            UserVoiceClone.user_id == deps.requester_user_id,
                            UserVoiceClone.status == "ready",
                        )
                    )
                return vcl_row_matches_target_audio_model(
                    vcl_rows_by_id[clean_vcl_t],
                    target_model_spec,
                )

            for (
                (raw_aud_it, nd_aud_it),
                (eff_m_aud, _),
                p_aud_it,
                prm_aud_it,
                cids_aud_it,
            ) in zip(
                resolved_items,
                resolved_models_list,
                merged_params_list,
                item_prompts_list,
                item_cids_list,
                strict=False,
            ):
                if nd_aud_it.node_type != "audio":
                    continue
                eff_m_aud_s = str(eff_m_aud or "").strip()
                eff_m_aud_low = eff_m_aud_s.lower().replace("_", "-")
                aud_lbl = format_node_model_label(eff_m_aud_s) or eff_m_aud_s

                up_aud_srcs: set[str] = {
                    src_eid
                    for src_eid, _ in edge_slots_by_target.get(nd_aud_it.id, [])
                    if upstream_node_types.get(src_eid) == "audio"
                }
                for d_tok_a in _as_str_list(raw_aud_it.get("depends_on")):
                    d_nid_a = deps.aliases.resolve(d_tok_a, preferred_ids=pref_ids)
                    if d_nid_a and upstream_node_types.get(d_nid_a) == "audio":
                        up_aud_srcs.add(d_nid_a)
                param_aud_refs = list(
                    dict.fromkeys(
                        [
                            *_as_str_list(p_aud_it.get("reference_audios")),
                            *_as_str_list(p_aud_it.get("reference_audio_url")),
                            *_as_str_list(p_aud_it.get("reference_audio_urls")),
                            *_as_str_list(p_aud_it.get("voice_reference_audio_url")),
                        ]
                    )
                )
                eff_up_aud_cnt = max(len(up_aud_srcs), len(param_aud_refs))

                raw_purp_a = str(p_aud_it.get("purpose") or "").strip().lower()
                raw_task_a = str(p_aud_it.get("audio_task_type") or "").strip().lower()
                purp_eff_a = raw_task_a or raw_purp_a
                is_explicit_bgm_sfx = raw_purp_a in (
                    "bgm",
                    "music",
                    "sfx",
                    "sound_effect",
                ) or raw_task_a in ("bgm", "music", "sfx", "sound_effect")
                node_tp_a = f"{nd_aud_it.title or ''} {prm_aud_it or ''}".strip().lower()
                node_tp_clean_a = _NEGATED_SPOKEN_DIALOGUE_RE.sub("", node_tp_a)
                has_quoted_a = bool(_QUOTED_DIALOGUE_RE.search(prm_aud_it or ""))
                raw_vcl_a = str(p_aud_it.get("voice_clone_id") or "").strip()
                raw_spk_a = str(p_aud_it.get("speaker_id") or "").strip()
                raw_vid_a = str(p_aud_it.get("voice_id") or "").strip()
                has_voice_bind_a = bool(
                    eff_up_aud_cnt > 0
                    or raw_vcl_a
                    or raw_spk_a
                    or (raw_vid_a and raw_vid_a.lower() != "auto")
                )
                is_inferred_bgm_sfx = (
                    purp_eff_a in ("", "generate")
                    and not has_voice_bind_a
                    and not has_quoted_a
                    and bool(node_tp_a)
                    and any(k in node_tp_a for k in _PURE_MUSIC_SFX_NODE_KEYWORDS)
                    and not any(k in node_tp_clean_a for k in _SPOKEN_DIALOGUE_CUES)
                )
                is_pure_bgm_or_sfx_a = is_explicit_bgm_sfx or is_inferred_bgm_sfx

                if is_pure_bgm_or_sfx_a and not (
                    raw_purp_a == "music" and has_quoted_a and not is_inferred_bgm_sfx
                    and not (
                        eff_m_aud_low == "deepseek:deepseek-tts"
                        or eff_m_aud_low.startswith("minimax:speech-")
                        or is_voice_clone_audio_model(eff_m_aud_s)
                    )
                ):
                    is_sfx_only_a = (
                        raw_purp_a in ("sfx", "sound_effect")
                        or raw_task_a in ("sfx", "sound_effect")
                        or (
                            not is_explicit_bgm_sfx
                            and any(
                                k in node_tp_a
                                for k in (
                                    "音效",
                                    "纯音效",
                                    "环境音效",
                                    "环境音",
                                    "拟音",
                                    "雨声",
                                    "sound effect",
                                    "sfx",
                                )
                            )
                            and not any(
                                k in node_tp_a
                                for k in (
                                    "音乐",
                                    "配乐",
                                    "伴奏",
                                    "钢琴",
                                    "bgm",
                                    "music",
                                    "soundtrack",
                                    "歌曲",
                                )
                            )
                        )
                    )
                    is_spoken_only_m = (
                        eff_m_aud_low == "deepseek:deepseek-tts"
                        or eff_m_aud_low.startswith("minimax:speech-")
                        or is_voice_clone_audio_model(eff_m_aud_s)
                    )
                    is_seed10_tts_fallback = (
                        not deps.allow_sandbox
                        and m_settings_aud is not None
                        and eff_m_aud_low == "volcengine:seed-audio-1.0"
                        and not has_speech_aud
                    )
                    is_seed15_missing_ark = (
                        not deps.allow_sandbox
                        and m_settings_aud is not None
                        and "seed-audio-1-5" in eff_m_aud_low
                        and not has_ark_aud
                    )
                    if is_spoken_only_m or is_seed10_tts_fallback or is_seed15_missing_ark:
                        has_any_bgm_sfx_engine = (
                            True
                            if (deps.allow_sandbox or m_settings_aud is None)
                            else bool(
                                has_ark_aud
                                or has_speech_aud
                                or (has_mm_aud and not is_sfx_only_a)
                            )
                        )
                        if not has_any_bgm_sfx_engine:
                            if is_sfx_only_a:
                                return await _abort_missing_keys(
                                    [
                                        f"节点「{nd_aud_it.title}」为纯音效（SFX）任务，"
                                        "当前已配置的人声配音引擎无法生成拟音/环境音效"
                                        "（严禁降级至 DeepSeek TTS / MiniMax Speech 把音效描述当台词朗读），"
                                        "请在「个人设置 → 模型服务配置」中配置火山方舟 API Key（Seed Audio 1.5）"
                                        "或豆包语音 Key（Seed Audio 1.0），"
                                        "或改用剪辑台内置免付费音效库（search_workspace(scope='sfx')）"
                                    ]
                                )
                            return await _abort_missing_keys(
                                [
                                    f"节点「{nd_aud_it.title}」为纯配乐/背景音乐（BGM）任务，当前未配置支持音乐生成的模型密钥"
                                    "（严禁降级至 DeepSeek TTS 等纯人声引擎把配乐提示词当台词朗读），"
                                    "请在「个人设置 → 模型服务配置」中配置火山方舟 API Key（Seed Audio 1.5）、"
                                    "豆包语音 Key（Seed Audio 1.0）或海螺 MiniMax API Key（Music 3.0）"
                                ]
                            )
                        avail_music_models: list[str] = []
                        if deps.allow_sandbox or m_settings_aud is None or has_ark_aud:
                            avail_music_models.append("volcengine:doubao-seed-audio-1-5-261128")
                        if deps.allow_sandbox or m_settings_aud is None or has_speech_aud:
                            avail_music_models.append("volcengine:seed-audio-1.0")
                        if not is_sfx_only_a and (
                            deps.allow_sandbox or m_settings_aud is None or has_mm_aud
                        ):
                            avail_music_models.append("minimax:music-3.0")
                        await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                        return (
                            f"无法派发生成：节点「{nd_aud_it.title}」为纯配乐/音效任务，"
                            f"不能使用仅支持人声朗读的模型 `{eff_m_aud_s}`（{aud_lbl}，会把音乐/音效描述当台词念出）。"
                            f"请改用支持配乐/音效的已配置模型：{' / '.join(avail_music_models)}。"
                        )

                if is_voice_clone_audio_model(eff_m_aud_s):
                    is_volc_icl_m = eff_m_aud_low.startswith("volcengine:") or "icl" in eff_m_aud_low
                    has_default_icl_slot = bool(
                        is_volc_icl_m
                        and has_speech_aud
                        and str(getattr(m_settings_aud, "volcengine_icl_speaker_id", "") or "")
                        .strip()
                        .startswith("S_")
                    )
                    if is_volc_icl_m:
                        has_param_clone_id = bool(
                            has_default_icl_slot
                            or any(
                                tok.startswith("S_")
                                for tok in (raw_spk_a, raw_vid_a, raw_vcl_a)
                                if tok
                            )
                        )
                        if not has_param_clone_id:
                            for tok_p in (raw_vcl_a, raw_vid_a, raw_spk_a):
                                if tok_p and tok_p.lower().startswith("vcl_"):
                                    if await _check_vcl_token_compatible(
                                        tok_p, target_model_spec=eff_m_aud_s
                                    ):
                                        has_param_clone_id = True
                                        break
                    else:
                        is_qwen_aud_m = "qwen" in eff_m_aud_low
                        allowed_ds_vc_prefixes: tuple[str, ...] = (
                            ("qwen-tts-vc-", "qwen3-tts-vc-")
                            if is_qwen_aud_m
                            else ("cosyvoice-",)
                        )
                        forbidden_ds_sub_prefix = (
                            ""
                            if is_qwen_aud_m
                            else (
                                "cosyvoice-v3-flash-"
                                if "plus" in eff_m_aud_low
                                else "cosyvoice-v3-plus-"
                            )
                        )
                        has_param_clone_id = any(
                            tok.lower().startswith(allowed_ds_vc_prefixes)
                            and (
                                not forbidden_ds_sub_prefix
                                or not tok.lower().startswith(forbidden_ds_sub_prefix)
                            )
                            for tok in (raw_vcl_a, raw_vid_a, raw_spk_a)
                            if tok
                        )
                        if not has_param_clone_id:
                            for tok_p in (raw_vcl_a, raw_vid_a, raw_spk_a):
                                if tok_p and tok_p.lower().startswith("vcl_"):
                                    if await _check_vcl_token_compatible(
                                        tok_p, target_model_spec=eff_m_aud_s
                                    ):
                                        has_param_clone_id = True
                                        break
                    has_card_clone_bind = False
                    if eff_up_aud_cnt == 0 and not has_param_clone_id and eff_char_cards:
                        matched_vc_cards = match_character_cards_in_prompt(
                            prm_aud_it or "",
                            eff_char_cards,
                            explicit_ids=cids_aud_it or None,
                        )
                        for m_cc in matched_vc_cards:
                            if not isinstance(m_cc, dict):
                                continue
                            cc_vref = str(m_cc.get("voice_reference_audio_url") or "").strip()
                            cc_vcl = str(m_cc.get("voice_clone_id") or "").strip()
                            cc_vid = str(m_cc.get("voice_id") or "").strip()
                            if cc_vref:
                                has_card_clone_bind = True
                                break
                            if is_volc_icl_m:
                                if cc_vid.startswith("S_") or cc_vcl.startswith("S_"):
                                    has_card_clone_bind = True
                                    break
                                if (
                                    cc_vcl.lower().startswith("vcl_")
                                    and await _check_vcl_token_compatible(
                                        cc_vcl, target_model_spec=eff_m_aud_s
                                    )
                                ) or (
                                    cc_vid.lower().startswith("vcl_")
                                    and await _check_vcl_token_compatible(
                                        cc_vid, target_model_spec=eff_m_aud_s
                                    )
                                ):
                                    has_card_clone_bind = True
                                    break
                            else:
                                is_qwen_aud_cc = "qwen" in eff_m_aud_low
                                allowed_cc_prefixes: tuple[str, ...] = (
                                    ("qwen-tts-vc-", "qwen3-tts-vc-")
                                    if is_qwen_aud_cc
                                    else ("cosyvoice-",)
                                )
                                forbidden_cc_sub_prefix = (
                                    ""
                                    if is_qwen_aud_cc
                                    else (
                                        "cosyvoice-v3-flash-"
                                        if "plus" in eff_m_aud_low
                                        else "cosyvoice-v3-plus-"
                                    )
                                )
                                if any(
                                    tok.lower().startswith(allowed_cc_prefixes)
                                    and (
                                        not forbidden_cc_sub_prefix
                                        or not tok.lower().startswith(forbidden_cc_sub_prefix)
                                    )
                                    for tok in (cc_vcl, cc_vid)
                                    if tok
                                ):
                                    has_card_clone_bind = True
                                    break
                                if (
                                    cc_vcl.lower().startswith("vcl_")
                                    and await _check_vcl_token_compatible(
                                        cc_vcl, target_model_spec=eff_m_aud_s
                                    )
                                ) or (
                                    cc_vid.lower().startswith("vcl_")
                                    and await _check_vcl_token_compatible(
                                        cc_vid, target_model_spec=eff_m_aud_s
                                    )
                                ):
                                    has_card_clone_bind = True
                                    break

                    if eff_up_aud_cnt == 0 and not has_param_clone_id and not has_card_clone_bind:
                        if not deps.allow_sandbox and m_settings_aud is not None:
                            if is_volc_icl_m and not has_speech_aud:
                                return await _abort_missing_keys(
                                    [
                                        f"节点「{nd_aud_it.title}」选用火山 ICL 2.0 声音复刻，"
                                        "但尚未配置豆包语音 Key 与 S_ 复刻音色槽位，且未连接参考人声音频"
                                    ]
                                )
                            if not is_volc_icl_m and not has_ds_aud:
                                return await _abort_missing_keys(
                                    [
                                        f"节点「{nd_aud_it.title}」选用阿里云百炼 {aud_lbl} 声音复刻，"
                                        "但尚未配置百炼 API Key，且未连接参考人声音频"
                                    ]
                                )
                            if not (has_ark_aud or has_speech_aud or has_mm_aud or has_deepseek_aud):
                                return await _abort_missing_keys(
                                    [
                                        f"节点「{nd_aud_it.title}」选用的 {aud_lbl} 为声音复刻专用引擎，"
                                        "必须连接 1 段 3~20 秒清晰人声参考音频（或绑定 voice_clone_id）；"
                                        "无参考音频的零样本直接配音请在「个人设置 → 模型服务配置」中补充"
                                        "火山方舟、豆包语音、海螺 MiniMax 或 DeepSeek API Key，"
                                        "或先上传参考人声节点并连线（slot='reference'）后再执行声音复刻"
                                    ]
                                )
                        zero_ref_tts_opts: list[str] = []
                        if deps.allow_sandbox or m_settings_aud is None or has_mm_aud:
                            zero_ref_tts_opts.append("minimax:speech-2.8-hd")
                        if deps.allow_sandbox or m_settings_aud is None or has_ark_aud:
                            zero_ref_tts_opts.append("volcengine:doubao-seed-audio-1-5-261128")
                        if deps.allow_sandbox or m_settings_aud is None or has_speech_aud:
                            zero_ref_tts_opts.append("volcengine:seed-audio-1.0")
                        if deps.allow_sandbox or m_settings_aud is None or has_deepseek_aud:
                            zero_ref_tts_opts.append("deepseek:deepseek-tts")
                        tts_hint = (
                            f"改用已配置的零样本配音模型（{' / '.join(zero_ref_tts_opts)}），或"
                            if zero_ref_tts_opts
                            else ""
                        )
                        await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                        return (
                            f"无法派发生成：节点「{nd_aud_it.title}」选用的声音复刻模型 `{eff_m_aud_s}`（{aud_lbl}）"
                            "未接入任何上游参考人声音频，也未绑定已注册的复刻音色 ID（voice_clone_id / speaker_id）。"
                            f"请{tts_hint}先用 canvas_ops 连接 1 段 3~20 秒清晰人声"
                            "参考音频（slot='reference'）后再生成。"
                        )

            # In `smart` confirm mode, only fast-fail when EVERY item in the batch lacks
            # ANY configured provider key for its modality (so e.g. a DashScope-only user
            # on a video node still gets the approval card to switch to HappyWan).
            if needs_approval and not deps.allow_sandbox:
                m_settings_check = getattr(getattr(deps, "models", None), "settings", None)
                if (
                    m_settings_check is not None
                    and resolved_items
                    and all(
                        _modality_lacks_any_provider_key(nd.node_type, m_settings_check)
                        for _, nd in resolved_items
                    )
                ):
                    smart_missing_msgs: list[str] = []
                    for (_, nd), (eff_m, _) in zip(
                        resolved_items, resolved_models_list, strict=False
                    ):
                        try:
                            assert_registry_can_generate(
                                deps.models,
                                modality=nd.node_type,
                                requires_agent=False,
                                model_spec=eff_m,
                            )
                        except RuntimeError as exc:
                            if str(exc) not in smart_missing_msgs:
                                smart_missing_msgs.append(str(exc))
                    if not smart_missing_msgs:
                        smart_missing_msgs.append(
                            "未配置对应模态的模型服务 API Key，请先在「个人设置 → 模型服务配置」中配置你自己的 Key"
                        )
                    return await _abort_missing_keys(smart_missing_msgs)
                if (
                    m_settings_check is not None
                    and resolved_items
                    and _has_any_media_provider_key(m_settings_check)
                ):
                    explicit_missing_msgs: list[str] = []
                    for (raw_chk, nd), (eff_m, model_is_auto) in zip(
                        resolved_items, resolved_models_list, strict=False
                    ):
                        is_agent_explicit_model = nd.id not in (
                            getattr(deps, "approval_user_locked_models", None) or {}
                        ) and (
                            bool(str(raw_chk.get("model") or "").strip())
                            or (
                                (nd.config or {}).get("model_source") == "agent"
                                and not model_is_auto
                            )
                        )
                        if not is_agent_explicit_model:
                            continue
                        try:
                            assert_registry_can_generate(
                                deps.models,
                                modality=nd.node_type,
                                requires_agent=False,
                                model_spec=eff_m,
                            )
                        except RuntimeError as exc:
                            if str(exc) not in explicit_missing_msgs:
                                explicit_missing_msgs.append(str(exc))
                    if explicit_missing_msgs:
                        return await _abort_missing_keys(explicit_missing_msgs)

            # Only enforce full-batch upfront credential & budget rejection
            # when NOT parking in selective `waiting_approval`
            if not needs_approval:
                if not deps.allow_sandbox:
                    missing_msgs: list[str] = []
                    for (_, nd), (eff_m, _) in zip(
                        resolved_items, resolved_models_list, strict=False
                    ):
                        try:
                            assert_registry_can_generate(
                                deps.models,
                                modality=nd.node_type,
                                requires_agent=False,
                                model_spec=eff_m,
                            )
                        except RuntimeError as exc:
                            if str(exc) not in missing_msgs:
                                missing_msgs.append(str(exc))
                    if missing_msgs:
                        return await _abort_missing_keys(missing_msgs)

                if not deps.cost.can_spend(batch_est):
                    await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                    rem = deps.cost.remaining_cny or 0.0
                    return (
                        f"预算不足，已拒绝派发本批生成（本批预估约 ¥{batch_est:.2f}，当前剩余预算约 ¥{rem:.2f}，"
                        f"单次上限 ¥{deps.cost.budget_cny:.2f}）。请告知用户可调高预算上限或缩减生成数量。"
                    )
        except BaseException:
            async def _cleanup_pre_gen_fail() -> None:
                try:
                    await db.rollback()
                except Exception:
                    pass
                await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)

            try:
                await asyncio.shield(asyncio.wait_for(_cleanup_pre_gen_fail(), timeout=5.0))
            except BaseException:
                pass
            raise

        node_to_task: dict[str, TaskItem] = {}
        created_tasks: list[TaskItem] = []
        updated_nodes_sse: list[CanvasNode] = []
        auto_created_edges: list[CanvasEdge] = []
        new_gen_changesets: list[dict[str, Any]] = []

        try:
            existing_edges_all = [e for e in cvs_edges_all if not _is_derived_provenance_edge(e)]
            all_raw_edge_pairs: set[tuple[str, str]] = {
                (e.source_node_id, e.target_node_id) for e in cvs_edges_all
            }
            edge_pairs: set[tuple[str, str]] = {
                (e.source_node_id, e.target_node_id) for e in existing_edges_all
            }

            task_changeset_by_id: dict[str, dict[str, Any]] = {}
            for item_idx, (
                (_raw, nd),
                est,
                params_val,
                ep_inpaint,
                (model_val, model_is_auto),
                prompt_val,
                item_cids,
            ) in enumerate(
                zip(
                    resolved_items,
                    per_item_est,
                    merged_params_list,
                    ephemeral_inpaint_list,
                    resolved_models_list,
                    item_prompts_list,
                    item_cids_list,
                    strict=False,
                )
            ):
                before_cfg_snap = copy.deepcopy(dict(nd.config or {}))
                before_vers_len = len(list((nd.output or {}).get("versions") or []))
                before_err_snap = (nd.output or {}).get("error")
                before_summary_snap = str(nd.summary or "")
                has_vers = bool(
                    (nd.output or {}).get("versions")
                    or (nd.output or {}).get("url")
                    or str((nd.output or {}).get("text") or "").strip()
                )
                orig_nd_status = str(nd.status or "").strip().lower()
                before_status_snap = (
                    orig_nd_status
                    if orig_nd_status in ("idle", "done", "failed")
                    else ("done" if has_vers else "idle")
                )
                cfg = dict(nd.config or {})
                cfg["prompt"] = prompt_val
                persisted_p = {k: v for k, v in params_val.items() if k != "draft_task_id"}
                if item_cids:
                    persisted_p["_explicit_character_ids"] = list(item_cids)
                cfg["params"] = persisted_p
                if model_val:
                    cfg["model"] = model_val
                    if nd.id in (getattr(deps, "approval_user_locked_models", None) or {}):
                        cfg["model_source"] = "user"
                    elif model_is_auto:
                        cfg["model_source"] = "auto"
                    elif bool(str(_raw.get("model") or "").strip()):
                        cfg["model_source"] = "agent"
                badge = MODALITY_BADGES.get(nd.node_type, MODALITY_BADGES["image"])
                cfg.setdefault("agent_name", badge["name"])
                cfg.setdefault("agent_color", badge["color"])
                cfg.setdefault("agent_role", badge["role_label"])
                nd.config = cfg
                nd.status = "needs_review" if needs_approval else "queued"
                nd.execution_mode = "agent"
                flag_modified(nd, "config")
                updated_nodes_sse.append(nd)

                task_payload: dict[str, Any] = {
                    "agent_name": badge["name"],
                    "agent_color": badge["color"],
                    "agent_role": badge["role_label"],
                    "modality": nd.node_type,
                    "model_spec": model_val,
                    "params": params_val,
                    "estimated_cny": est,
                    "requester_user_id": deps.requester_user_id,
                    "allow_sandbox": deps.allow_sandbox,
                    "awaiting_approval": needs_approval,
                    "counted_unapproved": False,
                    "created_edge_ids": [],
                }
                if nd.id in pending_reroll_increments:
                    task_payload["is_aesthetic_reroll"] = True
                if item_idx in high_cost_indices:
                    task_payload["high_cost_guard"] = True
                if item_idx == counted_voice_item_idx:
                    task_payload["counted_turn_audio_voice_dispatch"] = True
                if ep_inpaint:
                    task_payload["ephemeral_inpaint"] = ep_inpaint
                if item_cids:
                    task_payload["character_ids"] = list(item_cids)
                task = TaskItem(
                    id=generate_id("tsk"),
                    run_id=deps.run_id,
                    canvas_id=deps.canvas_id,
                    target_node_id=nd.id,
                    title=nd.title or nd.node_type,
                    instruction=prompt_val,
                    assigned_agent=f"{nd.node_type}_agent",
                    depends_on=[],
                    status="pending",
                    progress=0,
                    result_payload=task_payload,
                )
                db.add(task)
                node_to_task[nd.id] = task
                created_tasks.append(task)
                gen_cs_entry: dict[str, Any] = {
                    "entry_id": new_changeset_entry_id(),
                    "kind": "generate",
                    "task_id": task.id,
                    "node_id": nd.id,
                    "title": nd.title,
                    "before_version": _safe_int(nd.version, 0) if has_vers else 0,
                    "before_status": before_status_snap,
                    "before_error": before_err_snap,
                    "before_summary": before_summary_snap,
                    "before_config": before_cfg_snap,
                    "before_versions_len": before_vers_len,
                    "created_edge_ids": [],
                    **({"tool_call_id": tc_id} if tc_id else {}),
                }
                new_gen_changesets.append(gen_cs_entry)
                task_changeset_by_id[task.id] = gen_cs_entry

            canvas_nodes_for_val: list[CanvasNode] | None = None
            for (
                (raw, nd),
                task,
                params_val,
                ep_inpaint,
                prompt_val,
                item_cids,
            ) in zip(
                resolved_items,
                created_tasks,
                merged_params_list,
                ephemeral_inpaint_list,
                item_prompts_list,
                item_cids_list,
                strict=False,
            ):
                dep_ids: list[str] = []
                # 1) Explicit `depends_on` -> optionally auto-connect safe visual `CanvasEdge`
                nd_vmode = str(params_val.get("video_mode") or "").strip().lower()
                nd_has_frame_edges = any(
                    sl in ("first_frame", "last_frame")
                    for _, sl in edge_slots_by_target.get(nd.id, [])
                )
                nd_has_frame_params = bool(
                    str(params_val.get("first_frame_url") or "").strip()
                    or str(params_val.get("last_frame_url") or "").strip()
                )
                for dep_tok in _as_str_list(raw.get("depends_on")):
                    dep_nid = deps.aliases.resolve(dep_tok, preferred_ids=pref_ids)
                    if not dep_nid:
                        continue
                    if dep_nid == nd.id:
                        await db.rollback()
                        await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                        return f"无法派发生成：节点「{nd.title}」禁止依赖自身。"
                    if dep_nid in node_to_task:
                        dep_ids.append(node_to_task[dep_nid].id)
                    elif dep_nid in existing_active_by_node:
                        dep_ids.append(existing_active_by_node[dep_nid])
                    if (dep_nid, nd.id) not in edge_pairs and (
                        dep_nid,
                        nd.id,
                    ) not in all_raw_edge_pairs:
                        dep_node_obj = upstream_nodes_by_id.get(dep_nid) or await db.get(
                            CanvasNode, dep_nid
                        )
                        if (
                            dep_node_obj is not None
                            and dep_node_obj.canvas_id == deps.canvas_id
                            and not is_group_node(dep_node_obj)
                        ):
                            # Guard: Do NOT inject an unslotted `image -> video` edge when the video
                            # node uses `first_last` or already has keyframe slots (would hijack `last_frame`!).
                            skip_auto_edge = False
                            resolved_auto_slot: str | None = None
                            if dep_node_obj.node_type == "image" and nd.node_type == "video":
                                if nd_vmode == "first_last" or nd_has_frame_edges or nd_has_frame_params:
                                    skip_auto_edge = True
                            if not skip_auto_edge:
                                if canvas_nodes_for_val is None:
                                    canvas_nodes_for_val = list(
                                        (
                                            await db.scalars(
                                                select(CanvasNode).where(
                                                    CanvasNode.canvas_id == deps.canvas_id
                                                )
                                            )
                                        ).all()
                                    )
                                val_auto = validate_agent_connection(
                                    source=dep_node_obj,
                                    target=nd,
                                    all_nodes=canvas_nodes_for_val,
                                    all_edges=existing_edges_all,
                                )
                                if (
                                    not val_auto.ok
                                    or val_auto.upgrade_target_model
                                    or val_auto.replace_edge_ids
                                    or val_auto.target_params_patch
                                ):
                                    skip_auto_edge = True
                                else:
                                    resolved_auto_slot = val_auto.resolved_slot

                            if not skip_auto_edge:
                                auto_edge_meta: dict[str, Any] = {"auto_dependency": True}
                                if resolved_auto_slot:
                                    auto_edge_meta["slot"] = resolved_auto_slot
                                auto_ed = CanvasEdge(
                                    id=generate_id("edg"),
                                    canvas_id=deps.canvas_id,
                                    source_node_id=dep_nid,
                                    target_node_id=nd.id,
                                    edge_meta=auto_edge_meta,
                                )
                                db.add(auto_ed)
                                edge_pairs.add((dep_nid, nd.id))
                                all_raw_edge_pairs.add((dep_nid, nd.id))
                                existing_edges_all.append(auto_ed)
                                auto_created_edges.append(auto_ed)
                                t_pl = dict(task.result_payload or {})
                                t_eids = list(t_pl.get("created_edge_ids") or [])
                                t_eids.append(auto_ed.id)
                                t_pl["created_edge_ids"] = t_eids
                                task.result_payload = t_pl
                                flag_modified(task, "result_payload")
                                task_changeset_by_id[task.id]["created_edge_ids"].append(auto_ed.id)
                                new_gen_changesets.append(
                                    {
                                        "entry_id": new_changeset_entry_id(),
                                        "kind": "create_edge",
                                        "edge_id": auto_ed.id,
                                        "task_id": task.id,
                                        **({"tool_call_id": tc_id} if tc_id else {}),
                                    }
                                )

                # 1b) Character-card live canvas anchor -> auto-connect visible `reference` edge
                # so the user always sees explicit WYSIWYG reference lines on the canvas, while
                # recording in `created_edge_ids` + `create_edge` changeset for atomic rollback.
                is_self_inpaint = ep_inpaint is not None and bool((nd.output or {}).get("url"))
                _edge_skip_cc, _edge_req_at_cc = (
                    classify_image_studio_char_card_policy(prompt_val, params_val, ep_inpaint)
                    if nd.node_type == "image"
                    else (False, False)
                )
                if (
                    nd.node_type == "image"
                    and eff_char_cards
                    and not _edge_skip_cc
                    and not is_self_inpaint
                ):
                    matched_char_cards = match_character_cards_in_prompt(
                        prompt_val,
                        eff_char_cards,
                        explicit_ids=None if _edge_req_at_cc else (item_cids or None),
                        order_by_appearance=True,
                        require_at_prefix=_edge_req_at_cc,
                    )
                    if matched_char_cards:
                        if canvas_nodes_for_val is None:
                            canvas_nodes_for_val = list(
                                (
                                    await db.scalars(
                                        select(CanvasNode).where(
                                            CanvasNode.canvas_id == deps.canvas_id
                                        )
                                    )
                                ).all()
                            )
                        by_canvas_nid = {cn.id: cn for cn in canvas_nodes_for_val}
                        cand_char_src_nodes: list[CanvasNode] = []
                        seen_char_src_ids: set[str] = set()
                        covered_char_urls: set[str] = set()
                        for cc in matched_char_cards:
                            if not isinstance(cc, dict):
                                continue
                            cc_all_canvas_nodes: list[CanvasNode] = []
                            cc_seen_ids: set[str] = set()
                            for raw_sid in list(cc.get("source_node_ids") or []):
                                sid_s = str(raw_sid or "").strip()
                                src_cn = by_canvas_nid.get(sid_s) if sid_s else None
                                if (
                                    src_cn is not None
                                    and not is_group_node(src_cn)
                                    and src_cn.node_type == "image"
                                    and src_cn.id != nd.id
                                    and src_cn.id not in cc_seen_ids
                                ):
                                    cc_seen_ids.add(src_cn.id)
                                    cc_all_canvas_nodes.append(src_cn)
                            for raw_ru in list(cc.get("reference_image_urls") or []):
                                ru_s = str(raw_ru or "").strip()
                                if not ru_s:
                                    continue
                                for cn in canvas_nodes_for_val:
                                    if (
                                        not is_group_node(cn)
                                        and cn.node_type == "image"
                                        and cn.id != nd.id
                                        and cn.id not in cc_seen_ids
                                        and str((cn.output or {}).get("url") or "").strip()
                                        == ru_s
                                    ):
                                        cc_seen_ids.add(cn.id)
                                        cc_all_canvas_nodes.append(cn)
                            if not cc_all_canvas_nodes:
                                continue
                            cc_all_nids = {c.id for c in cc_all_canvas_nodes}
                            if any(
                                e_ex.target_node_id == nd.id
                                and e_ex.source_node_id in cc_all_nids
                                for e_ex in existing_edges_all
                            ):
                                continue
                            for src_cn in cc_all_canvas_nodes:
                                u_s = str((src_cn.output or {}).get("url") or "").strip()
                                if (
                                    src_cn.status != "done"
                                    or not u_s
                                    or src_cn.id in node_to_task
                                    or src_cn.id in existing_active_by_node
                                    or src_cn.id in seen_char_src_ids
                                    or u_s in covered_char_urls
                                ):
                                    continue
                                seen_char_src_ids.add(src_cn.id)
                                covered_char_urls.add(u_s)
                                cand_char_src_nodes.append(src_cn)
                        for src_cn in cand_char_src_nodes:
                            if (src_cn.id, nd.id) in edge_pairs or (
                                src_cn.id,
                                nd.id,
                            ) in all_raw_edge_pairs:
                                continue
                            val_char = validate_agent_connection(
                                source=src_cn,
                                target=nd,
                                all_nodes=canvas_nodes_for_val,
                                all_edges=existing_edges_all,
                                requested_slot="reference",
                            )
                            if (
                                not val_char.ok
                                or val_char.upgrade_target_model
                                or val_char.replace_edge_ids
                                or val_char.target_params_patch
                            ):
                                continue
                            char_ed = CanvasEdge(
                                id=generate_id("edg"),
                                canvas_id=deps.canvas_id,
                                source_node_id=src_cn.id,
                                target_node_id=nd.id,
                                edge_meta={
                                    "auto_dependency": True,
                                    "slot": val_char.resolved_slot or "reference",
                                },
                            )
                            db.add(char_ed)
                            edge_pairs.add((src_cn.id, nd.id))
                            all_raw_edge_pairs.add((src_cn.id, nd.id))
                            existing_edges_all.append(char_ed)
                            auto_created_edges.append(char_ed)
                            t_pl_c = dict(task.result_payload or {})
                            t_eids_c = list(t_pl_c.get("created_edge_ids") or [])
                            t_eids_c.append(char_ed.id)
                            t_pl_c["created_edge_ids"] = t_eids_c
                            task.result_payload = t_pl_c
                            flag_modified(task, "result_payload")
                            task_changeset_by_id[task.id]["created_edge_ids"].append(char_ed.id)
                            new_gen_changesets.append(
                                {
                                    "entry_id": new_changeset_entry_id(),
                                    "kind": "create_edge",
                                    "edge_id": char_ed.id,
                                    "task_id": task.id,
                                    **({"tool_call_id": tc_id} if tc_id else {}),
                                }
                            )

                # 2) Implicit `CanvasEdge` -> auto-populate `depends_on`!
                for src_nid, tgt_nid in list(edge_pairs):
                    if tgt_nid != nd.id or src_nid == nd.id:
                        continue
                    if src_nid in node_to_task:
                        cand_tid = node_to_task[src_nid].id
                        if cand_tid not in dep_ids:
                            dep_ids.append(cand_tid)
                    elif src_nid in existing_active_by_node:
                        cand_tid = existing_active_by_node[src_nid]
                        if cand_tid not in dep_ids:
                            dep_ids.append(cand_tid)

                if dep_ids:
                    task.depends_on = list(dict.fromkeys(dep_ids))
                    flag_modified(task, "depends_on")

            if _has_dag_cycle(created_tasks):
                await db.rollback()
                await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
                return "无法派发生成：检测到 depends_on 循环依赖，请调整节点间的先后依赖关系。"

            # Re-check cross-batch dependencies right before commit!
            if existing_active_by_node:
                fresh_act = list(
                    (
                        await db.scalars(
                            select(TaskItem)
                            .where(TaskItem.id.in_(list(existing_active_by_node.values())))
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                done_act_ids = {fa.id for fa in fresh_act if fa.status == "completed"}
                if done_act_ids:
                    for task in created_tasks:
                        if task.depends_on:
                            task.depends_on = [d for d in task.depends_on if d not in done_act_ids]
                            flag_modified(task, "depends_on")

            root_tasks = [t for t in created_tasks if not t.depends_on]
            if not needs_approval:
                for rt in root_tasks:
                    rt.status = "ready"

            await db.commit()
        except asyncio.CancelledError:
            async def _cleanup_gen_cancel() -> None:
                try:
                    await db.rollback()
                except Exception:
                    pass
                await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)

            try:
                await asyncio.shield(asyncio.wait_for(_cleanup_gen_cancel(), timeout=5.0))
            except BaseException:
                pass
            raise
        except Exception as exc:
            await db.rollback()
            await cleanup_orphan_storage_keys(deps.storage, inherited_mask_keys)
            return f"派发生成任务异常已回滚：{exc}"

        prev_has_unpriced = bool(deps.cost.has_unpriced)
        prev_reroll_counts = dict(deps.node_aesthetic_reroll_counts)
        prev_turn_voice_dispatches = int(getattr(deps, "turn_audio_voice_dispatches", 0) or 0)
        prev_changeset_len = len(deps.changeset)
        est_by_task_id = {
            t.id: est for t, est in zip(created_tasks, per_item_est, strict=False)
        }
        mask_keys_by_task_id = {
            t.id: mkeys for t, mkeys in zip(created_tasks, per_item_mask_keys, strict=False)
        }

        if batch_has_unpriced:
            deps.cost.has_unpriced = True
        if not needs_approval:
            deps.cost.reserved_cny = round(deps.cost.reserved_cny + batch_est, 6)
            for r_nid, r_cnt in pending_reroll_increments.items():
                deps.node_aesthetic_reroll_counts[r_nid] = r_cnt
        if is_single_audio_voice_dispatch:
            deps.turn_audio_voice_dispatches = prev_turn_voice_dispatches + 1
        deps.dispatched_generation_batches += 1

        for gc in new_gen_changesets:
            gc_nid = gc.get("node_id")
            nd_obj = next((u for u in updated_nodes_sse if gc_nid and u.id == gc_nid), None)
            if nd_obj is not None:
                gc["after_updated_at"] = nd_obj.updated_at.isoformat() if nd_obj.updated_at else ""
                gc["after_version"] = int(nd_obj.version or 1)
        deps.changeset.extend(new_gen_changesets)

        task_summary = "、".join(
            f"{deps.aliases.alias_of(t.target_node_id or '')}「{t.title}」(task_id={t.id})"
            for t in created_tasks
        )
        err_note = f"；跳过：{'; '.join(errors)}" if errors else ""
        smart_out = (
            f"当前为「生成前确认」模式，已挂起等待用户审批这 {len(created_tasks)} 项生成"
            f"（预估约 ¥{batch_est:.2f}）{err_note}。"
            "用户可在审批卡中自由勾选全部、部分或单个节点生成，或修改模型与提示词后再确认，也可跳过生成仅保留工作流；"
            "请简明说明已准备好的节点并等待用户确认。"
            + overflow_notice
        )
        if eff_gen_mode == "auto" and has_high_cost_guard:
            hc_items_desc = "、".join(
                f"{deps.aliases.alias_of(created_tasks[i].target_node_id or '')}"
                f"「{created_tasks[i].title}」(预估约 ¥{per_item_est[i]:.2f})"
                for i in sorted(high_cost_indices)
                if i < len(created_tasks)
            )
            approval_out = (
                f"触发单任务高额费用保护（单项预估超过 ¥{HIGH_COST_APPROVAL_THRESHOLD_CNY:.1f}：{hc_items_desc}），"
                f"本批 {len(created_tasks)} 项任务（合计预估约 ¥{batch_est:.2f}）"
                f"已暂停在 `waiting_approval` 等待用户确认{err_note}。"
                "严禁调用 `await_generations()`，也严禁告知用户后台生成已启动！"
                "请明确提示用户因单任务预估费用超过 ¥10.0 已挂起等待确认，"
                "用户可在审批卡中核对费用、调整参数或切换模型后再确认开始。"
                + overflow_notice
            )
        else:
            approval_out = smart_out
        base_dispatched_out = (
            f"已异步派发 {len(created_tasks)} 项生成（预估约 ¥{batch_est:.2f}）：{task_summary}{err_note}。"
            "如无需等待审片或下游推进，可直接回复用户结束；"
            "如需等出图/出视频完成后看片再决定下一步，请调用 await_generations()。"
            + overflow_notice
        )
        if needs_approval:
            deps.waiting_approval_task_ids.extend([t.id for t in created_tasks])
            new_note = _build_sanitized_approval_plan_note(
                deps, plan_note, created_tasks
            )
            if eff_gen_mode == "auto" and has_high_cost_guard:
                hc_notice = (
                    f"⚠️ 单任务预估费用 > ¥{HIGH_COST_APPROVAL_THRESHOLD_CNY:g}，已触发高额保护等待确认"
                )
                if new_note and hc_notice not in new_note:
                    new_note = f"{hc_notice}：{new_note}"
                elif not new_note:
                    new_note = f"{hc_notice}。"
            prev_note = str(deps.approval_plan_note or "").strip()
            if prev_note and new_note and new_note not in prev_note:
                if (
                    eff_gen_mode == "auto"
                    and has_high_cost_guard
                    and not prev_note.startswith("⚠️")
                ):
                    deps.approval_plan_note = f"{new_note}；{prev_note}"[:240]
                else:
                    deps.approval_plan_note = f"{prev_note}；{new_note}"[:240]
            elif new_note:
                deps.approval_plan_note = new_note[:240]
            deps.suspend_reason = "waiting_approval"
            if tc_id:
                deps.executed_tool_calls[tc_id] = approval_out
        else:
            deps.active_generation_task_ids.extend([t.id for t in created_tasks])
            if tc_id:
                deps.executed_tool_calls[tc_id] = base_dispatched_out
        if deps.run_id:
            from app.orchestration.lease import _coerce_lease_epoch, _persist_run_state

            await _persist_run_state(
                deps.run_id, deps, lease_epoch=_coerce_lease_epoch(deps)
            )

        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={
                    "actor": "agent",
                    "run_id": deps.run_id,
                    "nodes": [serialize_node_for_sse(n) for n in updated_nodes_sse],
                    "edges": [serialize_edge_for_sse(e) for e in auto_created_edges],
                },
            ),
        )
        all_run_tasks = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(TaskItem.run_id == deps.run_id)
                    .order_by(TaskItem.created_at.asc())
                )
            ).all()
        )
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="task.plan.created",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={
                    "tasks": [
                        {
                            "id": t.id,
                            "title": t.title,
                            "assigned_agent": t.assigned_agent,
                            "agent_name": (t.result_payload or {}).get("agent_name", "Agent"),
                            "agent_color": (t.result_payload or {}).get("agent_color", "#5E63F0"),
                            "agent_role": (t.result_payload or {}).get("agent_role", ""),
                            "target_node_id": t.target_node_id,
                            "depends_on": list(t.depends_on or []),
                            "estimated_cny": _safe_float(
                                (t.result_payload or {}).get("estimated_cny"), 0.0
                            ),
                            "modality": (t.result_payload or {}).get("modality")
                            or (t.assigned_agent or "").removesuffix("_agent")
                            or None,
                            "model_spec": (t.result_payload or {}).get("model_spec"),
                            "params": (t.result_payload or {}).get("params")
                            if isinstance((t.result_payload or {}).get("params"), dict)
                            else None,
                            "awaiting_approval": bool(
                                (t.result_payload or {}).get("awaiting_approval")
                            ),
                            "status": t.status,
                            "progress": t.progress,
                        }
                        for t in all_run_tasks
                    ],
                },
            ),
        )
        await _emit_cost(deps)

        if needs_approval:
            for nd in updated_nodes_sse:
                await _safe_publish(
                    deps.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=deps.canvas_id,
                        run_id=deps.run_id or None,
                        node_id=nd.id,
                        data={
                            "status": "needs_review",
                            "progress": 0,
                            "message": "等待你确认继续生成",
                        },
                    ),
                )
            await emit_step(
                deps,
                tool="generate",
                summary=(
                    f"高额费用保护（>¥{HIGH_COST_APPROVAL_THRESHOLD_CNY:g}）：等待确认 {len(created_tasks)} 项生成"
                    if (eff_gen_mode == "auto" and has_high_cost_guard)
                    else f"生成前确认：等待确认 {len(created_tasks)} 项生成"
                ),
                node_ids=[n.id for n in updated_nodes_sse],
                tool_call_id=tc_id,
            )
            return approval_out

        enqueued_root_ids: list[str] = []
        try:
            pool = await get_arq_pool()
            for rt in root_tasks:
                await pool.enqueue_job("job_execute_generation_task", rt.id, _job_id=f"gen_{rt.id}")
                enqueued_root_ids.append(rt.id)
        except BaseException as exc:
            is_cancelled = isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception)
            if not is_cancelled and deps.allow_sandbox:
                pass
            else:
                err_msg = (
                    "任务队列入队已取消"
                    if isinstance(exc, asyncio.CancelledError)
                    else f"任务队列入队失败: {exc}"
                )

                async def _rollback_enqueue_failure() -> None:
                    for enq_tid in enqueued_root_ids:
                        try:
                            await set_task_cancelled(enq_tid)
                        except Exception:
                            pass

                    created_task_meta: list[tuple[str, str | None]] = [
                        (t.id, t.target_node_id) for t in created_tasks
                    ]
                    created_ids = [tid for tid, _ in created_task_meta]
                    actually_failed_ids: set[str] = set()
                    failed_nodes_sse: list[CanvasNode] = []
                    failed_task_sse_targets: list[tuple[str, str | None]] = []
                    removed_enq_edge_ids: list[str] = []
                    try:
                        if created_ids:
                            upd_res = await db.execute(
                                update(TaskItem)
                                .where(
                                    TaskItem.id.in_(created_ids),
                                    TaskItem.status.in_(("pending", "ready")),
                                )
                                .values(status="failed", error_message=err_msg)
                                .returning(TaskItem.id)
                                .execution_options(synchronize_session=False)
                            )
                            actually_failed_ids = {str(row[0]) for row in upd_res.all()}
                        failed_task_sse_targets = [
                            (tid, nid)
                            for tid, nid in created_task_meta
                            if tid in actually_failed_ids
                        ]
                        failed_node_ids = list(
                            dict.fromkeys(
                                nid for _, nid in failed_task_sse_targets if nid
                            )
                        )
                        if failed_node_ids:
                            nd_upd = await db.execute(
                                update(CanvasNode)
                                .where(
                                    CanvasNode.canvas_id == deps.canvas_id,
                                    CanvasNode.id.in_(failed_node_ids),
                                    CanvasNode.status == "queued",
                                )
                                .values(status="failed")
                                .returning(CanvasNode.id)
                                .execution_options(synchronize_session=False)
                            )
                            actually_failed_nids = [str(row[0]) for row in nd_upd.all()]
                            if actually_failed_nids:
                                failed_nodes_sse = list(
                                    (
                                        await db.scalars(
                                            select(CanvasNode)
                                            .where(
                                                CanvasNode.canvas_id == deps.canvas_id,
                                                CanvasNode.id.in_(actually_failed_nids),
                                            )
                                            .execution_options(populate_existing=True)
                                        )
                                    ).all()
                                )
                        if auto_created_edges and actually_failed_ids:
                            if len(actually_failed_ids) == len(created_ids):
                                cand_rb_eids = [e.id for e in auto_created_edges]
                            else:
                                failed_auto_eids = {
                                    str(cs.get("edge_id"))
                                    for cs in new_gen_changesets
                                    if cs.get("kind") == "create_edge"
                                    and cs.get("task_id") in actually_failed_ids
                                    and cs.get("edge_id")
                                }
                                cand_rb_eids = [
                                    e.id for e in auto_created_edges if e.id in failed_auto_eids
                                ]
                            if cand_rb_eids:
                                rb_edges = list(
                                    (
                                        await db.scalars(
                                            select(CanvasEdge).where(
                                                CanvasEdge.canvas_id == deps.canvas_id,
                                                CanvasEdge.id.in_(cand_rb_eids),
                                            )
                                        )
                                    ).all()
                                )
                                for rb_ed in rb_edges:
                                    await db.delete(rb_ed)
                                    removed_enq_edge_ids.append(rb_ed.id)
                        await db.commit()
                    except Exception:
                        try:
                            await db.rollback()
                        except Exception:
                            pass
                        raise

                    for (tid, _), t in zip(created_task_meta, created_tasks, strict=False):
                        if tid in actually_failed_ids:
                            try:
                                db.expire(t)
                            except Exception:
                                pass

                    all_failed = len(actually_failed_ids) == len(created_ids)
                    failed_refund = round(
                        sum(est_by_task_id.get(tid, 0.0) for tid in actually_failed_ids), 6
                    )
                    if failed_refund > 0:
                        deps.cost.reserved_cny = round(
                            max(0.0, deps.cost.reserved_cny - failed_refund), 6
                        )
                    if all_failed:
                        deps.cost.has_unpriced = prev_has_unpriced
                        deps.dispatched_generation_batches = max(
                            0, deps.dispatched_generation_batches - 1
                        )
                        deps.node_aesthetic_reroll_counts = dict(prev_reroll_counts)
                        deps.turn_audio_voice_dispatches = prev_turn_voice_dispatches
                        del deps.changeset[prev_changeset_len:]
                    else:
                        surviving_nids = {
                            nid
                            for tid, nid in created_task_meta
                            if tid not in actually_failed_ids and nid
                        }
                        if (
                            0 <= counted_voice_item_idx < len(created_tasks)
                            and created_tasks[counted_voice_item_idx].id in actually_failed_ids
                        ):
                            deps.turn_audio_voice_dispatches = prev_turn_voice_dispatches
                        for r_nid in pending_reroll_increments:
                            if r_nid not in surviving_nids:
                                if r_nid in prev_reroll_counts:
                                    deps.node_aesthetic_reroll_counts[r_nid] = prev_reroll_counts[
                                        r_nid
                                    ]
                                else:
                                    deps.node_aesthetic_reroll_counts.pop(r_nid, None)
                        failed_cs_eids = {
                            cs.get("entry_id")
                            for cs in new_gen_changesets
                            if cs.get("task_id") in actually_failed_ids
                        }
                        if failed_cs_eids:
                            deps.changeset = [
                                cs
                                for cs in deps.changeset
                                if cs.get("entry_id") not in failed_cs_eids
                            ]

                    if actually_failed_ids:
                        deps.active_generation_task_ids = [
                            tid
                            for tid in deps.active_generation_task_ids
                            if tid not in actually_failed_ids
                        ]
                        rem_cs_ids = getattr(deps, "removed_changeset_task_ids", None)
                        if isinstance(rem_cs_ids, set):
                            rem_cs_ids.update(actually_failed_ids)
                        else:
                            deps.removed_changeset_task_ids = set(actually_failed_ids)
                    if tc_id and all_failed:
                        deps.executed_tool_calls.pop(tc_id, None)

                    keys_to_clean = (
                        inherited_mask_keys
                        if all_failed
                        else [
                            k
                            for tid in actually_failed_ids
                            for k in mask_keys_by_task_id.get(tid, ())
                        ]
                    )
                    await cleanup_orphan_storage_keys(deps.storage, keys_to_clean)

                    if deps.run_id:
                        from app.orchestration.lease import (
                            _coerce_lease_epoch,
                            _persist_run_state,
                        )

                        try:
                            await _persist_run_state(
                                deps.run_id, deps, lease_epoch=_coerce_lease_epoch(deps)
                            )
                        except Exception:
                            pass

                    if failed_nodes_sse:
                        await _safe_publish(
                            deps.canvas_id,
                            CanvasEvent(
                                type="canvas.patch",
                                canvas_id=deps.canvas_id,
                                run_id=deps.run_id or None,
                                thread_id=deps.thread_id,
                                data={
                                    "actor": "agent",
                                    "run_id": deps.run_id,
                                    "nodes": [
                                        serialize_node_for_sse(n) for n in failed_nodes_sse
                                    ],
                                    "edges": [],
                                },
                            ),
                        )
                    if removed_enq_edge_ids:
                        await _safe_publish(
                            deps.canvas_id,
                            CanvasEvent(
                                type="canvas.remove",
                                canvas_id=deps.canvas_id,
                                run_id=deps.run_id or None,
                                thread_id=deps.thread_id,
                                data={
                                    "actor": "agent",
                                    "run_id": deps.run_id,
                                    "node_ids": [],
                                    "edge_ids": removed_enq_edge_ids,
                                },
                            ),
                        )
                    for ftid, fnid in failed_task_sse_targets:
                        await _safe_publish(
                            deps.canvas_id,
                            CanvasEvent(
                                type="task.item.updated",
                                canvas_id=deps.canvas_id,
                                run_id=deps.run_id or None,
                                node_id=fnid,
                                data={
                                    "task_id": ftid,
                                    "status": "failed",
                                    "progress": 0,
                                    "error": err_msg,
                                },
                            ),
                        )
                    await _emit_cost(deps)

                if is_cancelled:
                    try:
                        await asyncio.shield(
                            asyncio.wait_for(_rollback_enqueue_failure(), timeout=5.0)
                        )
                    except BaseException:
                        pass
                    raise
                try:
                    await _rollback_enqueue_failure()
                except Exception as rb_exc:
                    return f"派发生成任务到后台队列失败（回滚异常: {rb_exc}）：{exc}"
                return f"派发生成任务到后台队列失败（已退回预留预算）：{exc}"

        await emit_step(
            deps,
            tool="generate",
            summary=f"已派发 {len(created_tasks)} 项生成（约 ¥{batch_est:.2f}）",
            node_ids=[n.id for n in updated_nodes_sse],
            tool_call_id=tc_id,
        )
        steer = await _drain_steers_suffix(deps)
        dispatched_out = base_dispatched_out + steer
        if tc_id:
            deps.executed_tool_calls[tc_id] = dispatched_out
        return dispatched_out


async def await_generations(ctx: RunContext[AgentDeps]) -> Any:
    """挂起当前 Run 等待本轮已派发的异步生成任务全部完成后自动唤醒继续审片/推进下游。
    注意：简单单步出图/配音无需调用此工具，直接向用户交付即可。
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    async with deps.op_lock:
        if deps.waiting_approval_task_ids:
            deps.suspend_reason = "waiting_approval"
            return (
                f"当前仍有 {len(deps.waiting_approval_task_ids)} 项生成任务等待用户审批确认，"
                "请先直接回复用户将控制权交还以完成审批，切勿覆盖审批挂起状态。"
            )
        if not deps.active_generation_task_ids:
            reminder = _check_loop_breaker(deps, "await_generations", {}, is_mutating=False)
            if deps.loop_breaker_triggered and reminder:
                return reminder
            msg = "当前没有进行中的生成任务，无需挂起。"
            return f"{msg}\n\n{reminder}" if reminder else msg
        reset_loop_breaker(deps)
        rows = list(
            (
                await deps.db.scalars(
                    select(TaskItem)
                    .where(TaskItem.id.in_(deps.active_generation_task_ids))
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        pending = [r for r in rows if r.status in ("pending", "ready", "running")]
        if not pending:
            done_nodes: list[CanvasNode] = []
            lines: list[str] = []
            for r in rows:
                al = deps.aliases.alias_of(r.target_node_id or "")
                if r.status == "failed" and r.target_node_id:
                    deps.node_retry_counts[r.target_node_id] = (
                        deps.node_retry_counts.get(r.target_node_id, 0) + 1
                    )
                nd = (
                    await deps.db.scalar(
                        select(CanvasNode)
                        .where(CanvasNode.id == r.target_node_id)
                        .execution_options(populate_existing=True)
                    )
                    if r.target_node_id
                    else None
                )
                if r.status == "completed" and nd is not None:
                    done_nodes.append(nd)
                    nd_out = dict(nd.output or {})
                    extra_bits: list[str] = [nd.node_type]
                    if nd.node_type == "video":
                        if nd_out.get("duration") is not None:
                            dur_vf = _safe_float(nd_out.get("duration"), -1.0)
                            if dur_vf >= 0.0:
                                extra_bits.append(f"时长 {dur_vf:.1f}s")
                        if bool(nd_out.get("is_draft")):
                            v_tid = str(nd_out.get("vendor_task_id") or "").strip()
                            if v_tid:
                                extra_bits.append(
                                    f"is_draft=True, draft_task_id={v_tid}"
                                    "（内部参数仅用于 generate 升清，勿向用户展示原始 ID）"
                                )
                            else:
                                extra_bits.append("is_draft=True")
                    elif nd.node_type == "audio":
                        if nd_out.get("duration") is not None:
                            dur_f = _safe_float(nd_out.get("duration"), -1.0)
                            if dur_f >= 0.0:
                                extra_bits.append(f"实测时长 {dur_f:.2f}s")
                        sub_nid = str(nd_out.get("spawned_subtitle_node_id") or "").strip()
                        if sub_nid:
                            sub_nd = await deps.db.get(CanvasNode, sub_nid)
                            if sub_nd is not None:
                                deps.aliases.register_node(sub_nd)
                                sub_al = deps.aliases.alias_of(sub_nd.id)
                                extra_bits.append(f"自动字幕节点 {sub_al}「{sub_nd.title}」")
                        if nd_out.get("spawned_audio_derived_node_ids"):
                            derived_labels: list[str] = []
                            for raw_dnid in list(
                                nd_out.get("spawned_audio_derived_node_ids") or []
                            ):
                                dnid_s = str(raw_dnid or "").strip()
                                if not dnid_s:
                                    continue
                                d_nd = await deps.db.get(CanvasNode, dnid_s)
                                if d_nd is not None:
                                    d_al = deps.aliases.register_node(d_nd)
                                    derived_labels.append(f"{d_al}「{d_nd.title}」")
                                    if all(d.id != d_nd.id for d in done_nodes):
                                        done_nodes.append(d_nd)
                            if derived_labels:
                                extra_bits.append(
                                    f"已派生分轨/视频节点: {'、'.join(derived_labels)}"
                                )
                        if nd_out.get("dubbed_video_error"):
                            extra_bits.append(
                                f"配音视频警告: {str(nd_out['dubbed_video_error'])[:80]}"
                            )
                        if nd_out.get("partial_stem_errors"):
                            extra_bits.append(
                                f"部分分轨失败: {len(list(nd_out['partial_stem_errors']))}项"
                            )
                    lines.append(
                        f"- [已完成 v{nd.version}] {al}「{nd.title}」({' · '.join(extra_bits)})"
                    )
                else:
                    err_suffix = f": {r.error_message}" if r.error_message else ""
                    lines.append(f"- [{r.status}] {al}「{r.title}」{err_suffix}")
            deps.active_generation_task_ids = []
            perception = await perceive_media_nodes_for_agent(
                db=deps.db,
                nodes=done_nodes,
                models=deps.models,
                storage=deps.storage,
                agent_model_spec=deps.agent_model,
                requester_user_id=deps.requester_user_id,
                aliases=deps.aliases,
                spatial_annotations=deps.spatial_annotations,
                character_cards=getattr(deps, "character_cards", None),
                explicit_character_ids=getattr(deps, "explicit_character_ids", None),
                deps=deps,
            )
            await emit_step(
                deps,
                tool="await_generations",
                summary=f"生成已完成（{len(done_nodes)}/{len(rows)} 项成功）",
                node_ids=[r.target_node_id for r in rows if r.target_node_id],
                tool_call_id=tc_id,
            )
            if deps.run_id:
                from app.orchestration.lease import _coerce_lease_epoch, _persist_run_state

                await _persist_run_state(
                    deps.run_id, deps, lease_epoch=_coerce_lease_epoch(deps)
                )
            steer = await _drain_steers_suffix(deps)
            txt = "所有生成任务已结束，结果如下：\n" + "\n".join(lines)
            if perception.context_block:
                txt += "\n\n" + perception.context_block
            if steer:
                txt += steer
            if perception.binary_images:
                return ToolReturn(return_value=txt, content=perception.binary_images)
            return txt

        deps.suspend_reason = "waiting_generation"
        await emit_step(
            deps,
            tool="await_generations",
            summary=f"等待 {len(pending)} 项生成完成后继续审片",
            node_ids=[r.target_node_id for r in pending if r.target_node_id],
            tool_call_id=tc_id,
        )
        return f"已进入挂起状态，等待 {len(pending)} 项生成完成后自动唤醒。"


async def cancel_generations(ctx: RunContext[AgentDeps], task_ids: list[str] | None = None) -> str:
    """取消排队中的生成任务（用户中途改主意时使用）；若 task_ids 为空则取消本 Run 全部排队中的任务。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    reminder = _check_loop_breaker(
        deps, "cancel_generations", {"task_ids": task_ids}, is_mutating=False
    )
    if deps.loop_breaker_triggered and reminder:
        return reminder

    def _with_reminder(body: str) -> str:
        return f"{body}\n\n{reminder}" if reminder else body

    async with deps.op_lock:
        db = deps.db
        target_ids = _as_str_list(task_ids) or list(
            dict.fromkeys([*deps.active_generation_task_ids, *deps.waiting_approval_task_ids])
        )
        if not target_ids:
            return _with_reminder("当前没有可取消的生成任务。")
        cancelled_n = 0
        running_n = 0
        refund = 0.0
        unapproved_refund = 0.0
        voice_dispatch_refund_cnt = 0
        cancelled_tids: set[str] = set()
        auto_edge_ids_to_rollback: set[str] = set()
        restored_nodes_sse: list[CanvasNode] = []
        restored_node_ids_seen: set[str] = set()

        before_gen_by_task: dict[str, dict[str, Any]] = {}
        for cs in list(deps.changeset or []):
            if cs.get("kind") == "generate" and cs.get("task_id"):
                before_gen_by_task[str(cs["task_id"])] = cs

        buffered_sse_events: list[CanvasEvent] = []
        removed_auto_edge_ids: list[str] = []
        all_run_rows: list[TaskItem] = []
        try:
            is_pg = bool(
                db.bind is not None
                and getattr(db.bind.dialect, "name", "") == "postgresql"
            )
            run_tasks_stmt = (
                select(TaskItem)
                .where(
                    TaskItem.run_id == deps.run_id,
                    TaskItem.canvas_id == deps.canvas_id,
                )
                .order_by(TaskItem.id.asc())
                .execution_options(populate_existing=True)
            )
            if is_pg:
                run_tasks_stmt = run_tasks_stmt.with_for_update()
            all_run_rows = list((await db.scalars(run_tasks_stmt)).all())
            cancel_set = set(target_ids)
            changed = True
            while changed:
                changed = False
                for r in all_run_rows:
                    if r.id not in cancel_set and any(
                        d in cancel_set for d in list(r.depends_on or [])
                    ):
                        cancel_set.add(r.id)
                        changed = True

            target_nids_to_cancel = list(
                {
                    r.target_node_id
                    for r in all_run_rows
                    if r.id in cancel_set
                    and r.status in ("pending", "ready")
                    and r.target_node_id
                }
            )
            cancel_nodes_by_id: dict[str, CanvasNode] = {}
            if target_nids_to_cancel:
                cancel_nodes_by_id = {
                    n.id: n
                    for n in (
                        await db.scalars(
                            select(CanvasNode)
                            .where(
                                CanvasNode.canvas_id == deps.canvas_id,
                                CanvasNode.id.in_(target_nids_to_cancel),
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                }

            cancelled_task_objs: list[TaskItem] = []
            for r in all_run_rows:
                if r.id not in cancel_set:
                    continue
                if r.status in ("pending", "ready"):
                    pl = dict(r.result_payload or {})
                    was_awaiting = bool(pl.get("awaiting_approval"))
                    if was_awaiting:
                        pl["awaiting_approval"] = False
                    had_counted_voice_dispatch = (
                        pl.get("counted_turn_audio_voice_dispatch") is True
                    )
                    if had_counted_voice_dispatch:
                        pl["counted_turn_audio_voice_dispatch"] = False
                    item_refund = 0.0
                    item_unapproved_refund = 0.0
                    if not was_awaiting and not pl.get("refunded"):
                        est_val = _safe_float(pl.get("estimated_cny"), 0.0)
                        item_refund = est_val
                        if bool(pl.get("counted_unapproved")):
                            item_unapproved_refund = est_val
                        pl["refunded"] = True
                    upd_res = await db.execute(
                        update(TaskItem)
                        .where(
                            TaskItem.id == r.id,
                            TaskItem.status.in_(("pending", "ready")),
                        )
                        .values(
                            status="cancelled",
                            progress=0,
                            error_message="已由 Agent 取消",
                            result_payload=pl,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if (upd_res.rowcount or 0) != 1:
                        fresh_st = await db.scalar(
                            select(TaskItem.status).where(TaskItem.id == r.id)
                        )
                        if fresh_st == "running":
                            running_n += 1
                        continue
                    r.result_payload = pl
                    flag_modified(r, "result_payload")
                    if had_counted_voice_dispatch:
                        voice_dispatch_refund_cnt += 1
                    cancelled_n += 1
                    cancelled_tids.add(r.id)
                    cancelled_task_objs.append(r)
                    refund += item_refund
                    unapproved_refund += item_unapproved_refund
                    for ceid in list(pl.get("created_edge_ids") or []):
                        if str(ceid or "").strip():
                            auto_edge_ids_to_rollback.add(str(ceid).strip())
                    if r.target_node_id:
                        nd = cancel_nodes_by_id.get(r.target_node_id)
                        if (
                            nd
                            and nd.canvas_id == deps.canvas_id
                            and nd.status in ("queued", "needs_review")
                        ):
                            cs_before = before_gen_by_task.get(r.id) or {}
                            if isinstance(cs_before.get("before_config"), dict):
                                nd.config = copy.deepcopy(cs_before["before_config"])
                                flag_modified(nd, "config")
                            b_st = str(cs_before.get("before_status") or "").strip().lower()
                            if b_st in ("idle", "done", "failed"):
                                nd.status = b_st
                            else:
                                nd.status = _reset_cancelled_node_status(nd)
                            if nd.id not in restored_node_ids_seen:
                                restored_node_ids_seen.add(nd.id)
                                restored_nodes_sse.append(nd)
                            buffered_sse_events.append(
                                CanvasEvent(
                                    type="node.status",
                                    canvas_id=deps.canvas_id,
                                    run_id=deps.run_id or None,
                                    node_id=nd.id,
                                    data={
                                        "status": nd.status,
                                        "progress": 0,
                                        "message": "已取消生成",
                                    },
                                )
                            )
                    buffered_sse_events.append(
                        CanvasEvent(
                            type="task.item.updated",
                            canvas_id=deps.canvas_id,
                            run_id=deps.run_id or None,
                            node_id=r.target_node_id,
                            data={"task_id": r.id, "status": "cancelled", "progress": 0},
                        )
                    )
                elif r.status == "running":
                    running_n += 1

            # Roll back auto-created dependency edges for cancelled/unapproved tasks
            if cancelled_tids:
                from app.orchestration.approvals import _rollback_rejected_auto_edges

                cs_state: dict[str, object] = {"changeset": list(deps.changeset or [])}
                cancelled_nids = {
                    ct.target_node_id for ct in cancelled_task_objs if ct.target_node_id
                }
                helper_removed_eids = await _rollback_rejected_auto_edges(
                    db,
                    canvas_id=deps.canvas_id,
                    state=cs_state,
                    cancelled_tasks=cancelled_task_objs,
                    cancelled_task_ids=cancelled_tids,
                    cancelled_node_ids=cancelled_nids,
                )
                for heid in helper_removed_eids:
                    auto_edge_ids_to_rollback.add(heid)
                    if heid not in removed_auto_edge_ids:
                        removed_auto_edge_ids.append(heid)
                if deps.changeset:
                    for cs in deps.changeset:
                        if cs.get("kind") == "generate" and cs.get("task_id") in cancelled_tids:
                            for ceid in list(cs.get("created_edge_ids") or []):
                                if str(ceid or "").strip():
                                    auto_edge_ids_to_rollback.add(str(ceid).strip())
                        elif (
                            cs.get("kind") == "create_edge"
                            and cs.get("task_id") in cancelled_tids
                        ):
                            ceid = str(cs.get("edge_id") or "").strip()
                            if ceid:
                                auto_edge_ids_to_rollback.add(ceid)

            remaining_auto_eids = [
                eid for eid in auto_edge_ids_to_rollback if eid not in set(removed_auto_edge_ids)
            ]
            if remaining_auto_eids:
                rollback_edges = list(
                    (
                        await db.scalars(
                            select(CanvasEdge).where(
                                CanvasEdge.canvas_id == deps.canvas_id,
                                CanvasEdge.id.in_(remaining_auto_eids),
                            )
                        )
                    ).all()
                )
                for ed in rollback_edges:
                    await db.delete(ed)
                    removed_auto_edge_ids.append(ed.id)

            await db.commit()
        except asyncio.CancelledError:
            try:
                await asyncio.shield(asyncio.wait_for(db.rollback(), timeout=5.0))
            except BaseException:
                pass
            raise
        except Exception as exc:
            await db.rollback()
            return _with_reminder(f"取消生成任务异常已回滚：{exc}")

        for r in all_run_rows:
            if r.id in cancelled_tids:
                try:
                    db.expire(r)
                except Exception:
                    pass

        for ctid in cancelled_tids:
            try:
                await set_task_cancelled(ctid)
            except Exception:
                pass

        if cancelled_tids:
            deps.active_generation_task_ids = [
                tid for tid in deps.active_generation_task_ids if tid not in cancelled_tids
            ]
            if deps.waiting_approval_task_ids:
                deps.waiting_approval_task_ids = [
                    tid for tid in deps.waiting_approval_task_ids if tid not in cancelled_tids
                ]
            if not deps.waiting_approval_task_ids:
                deps.approval_plan_note = ""
                if deps.suspend_reason == "waiting_approval":
                    deps.suspend_reason = None
            rem_cs_ids = getattr(deps, "removed_changeset_task_ids", None)
            if isinstance(rem_cs_ids, set):
                rem_cs_ids.update(cancelled_tids)
            else:
                deps.removed_changeset_task_ids = set(cancelled_tids)
        if (cancelled_tids or auto_edge_ids_to_rollback) and deps.changeset:
            deps.changeset = [
                cs
                for cs in deps.changeset
                if not (
                    (cs.get("kind") == "generate" and cs.get("task_id") in cancelled_tids)
                    or (
                        cs.get("kind") == "create_edge"
                        and (
                            cs.get("task_id") in cancelled_tids
                            or cs.get("edge_id") in auto_edge_ids_to_rollback
                        )
                    )
                )
            ]
        if unapproved_refund > 0 and hasattr(deps, "unapproved_spent_cny"):
            deps.unapproved_spent_cny = round(
                max(0.0, float(deps.unapproved_spent_cny or 0.0) - unapproved_refund), 6
            )
        if refund > 0:
            deps.cost.reserved_cny = round(max(0.0, deps.cost.reserved_cny - refund), 6)
        if voice_dispatch_refund_cnt > 0:
            cur_vd = int(getattr(deps, "turn_audio_voice_dispatches", 0) or 0)
            deps.turn_audio_voice_dispatches = max(0, cur_vd - voice_dispatch_refund_cnt)

        for ev in buffered_sse_events:
            await _safe_publish(deps.canvas_id, ev)
        if refund > 0:
            await _emit_cost(deps)
        if restored_nodes_sse:
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={
                        "actor": "agent",
                        "run_id": deps.run_id,
                        "nodes": [serialize_node_for_sse(n) for n in restored_nodes_sse],
                        "edges": [],
                    },
                ),
            )
        if removed_auto_edge_ids:
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.remove",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={
                        "actor": "agent",
                        "run_id": deps.run_id,
                        "node_ids": [],
                        "edge_ids": removed_auto_edge_ids,
                    },
                ),
            )
        if deps.run_id:
            from app.orchestration.lease import _coerce_lease_epoch, _persist_run_state

            await _persist_run_state(
                deps.run_id, deps, lease_epoch=_coerce_lease_epoch(deps)
            )
        await emit_step(
            deps,
            tool="cancel_generations",
            summary=f"取消 {cancelled_n} 项排队生成",
            tool_call_id=tc_id,
        )
        note = (
            f"（另有 {running_n} 项已在模型推理中，将自然落盘不再触发后续步骤）"
            if running_n
            else ""
        )
        return _with_reminder(f"已取消 {cancelled_n} 项排队中的生成任务{note}。")
