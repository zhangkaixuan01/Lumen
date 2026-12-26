"""Deterministic prompt references and display labels for node inputs."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from app.agents.character_cards import (
    VOICE_PRESET_MAP,
    normalize_ark_asset_id,
    resolve_voice_preset,
)
from app.agents.model_policy import is_voice_clone_audio_model
from app.agents.ops.edge_rules import normalize_edge_slot
from app.models.canvas import CanvasEdge, CanvasNode
from app.orchestration.audio_subtitles import _SA15_QUOTED_DIALOGUE_RE
from app.orchestration.generation_rules import (
    _CANONICAL_MODALITY_TOKEN_RE,
    _QUOTE_SPAN_RE,
    _RAW_ARK_ASSET_LEAK_RE,
    _SPATIAL_TAG_SPAN_RE,
    _coerce_bool,
    _image_model_max_refs,
    _infer_video_provider_name,
    _is_minimax_hailuo_23_model,
    _is_non_omni_single_i2v_video_model,
    _is_wan22_s2v_model,
    _normalize_audio_task_token,
    _video_model_ref_limits,
    sort_incoming_edges_deterministically,
)
from app.providers.volcengine.audio import (
    format_seed_audio_1_5_voice_uri,
    is_seed_audio_1_5_model,
)


def _dedup_labeled_urls(
    entries: Sequence[tuple[str, str | None, str | None]],
) -> list[tuple[str, list[str], list[str]]]:
    """Deduplicate `(url, node_title, char_name)` entries preserving first-seen order and merging labels."""
    by_url: dict[str, tuple[list[str], list[str]]] = {}
    ordered_urls: list[str] = []
    for raw_url, raw_title, raw_char in entries:
        u = (raw_url or "").strip()
        if not u:
            continue
        if u not in by_url:
            by_url[u] = ([], [])
            ordered_urls.append(u)
        titles, chars = by_url[u]
        t_clean = (raw_title or "").strip().lstrip("@").strip()
        if t_clean and t_clean not in titles:
            titles.append(t_clean)
        c_clean = (raw_char or "").strip().lstrip("@").strip()
        if c_clean and c_clean not in chars:
            chars.append(c_clean)
    return [(u, by_url[u][0], by_url[u][1]) for u in ordered_urls]


def _substitute_at_tokens_in_place(
    text: str,
    token_map: dict[str, str],
    *,
    preserve_tokens: Sequence[str] | None = None,
    skip_quotes: bool = False,
    skip_spatial_tags: bool = False,
    character_tokens: set[str] | frozenset[str] | None = None,
    prevent_numeric_adhesion: bool = False,
) -> str:
    """Deterministically replace explicit `@<label>` mentions in-place without prepending headers.

    Uses a single-pass longest-first alternation regex so longer names (mapped or preserved)
    never get partially corrupted by shorter prefixes. Optionally protects quoted dialogue
    (`skip_quotes=True`) and `<point>`/`<bbox>` tags (`skip_spatial_tags=True`), formats
    character bindings as `角色（@图片N/@音频N）` (avoiding doubling when already inside parens),
    and avoids bare numeric adhesion (`@图片1跑向` -> `节点名（@图片1）跑向`).
    """
    if not text or "@" not in text or not token_map:
        return text
    lower_map: dict[str, str | None] = {}
    for raw_k, raw_v in token_map.items():
        k_clean = (raw_k or "").strip().lstrip("@").strip()
        if not k_clean or _CANONICAL_MODALITY_TOKEN_RE.match(k_clean):
            continue
        lower_map[k_clean.lower()] = raw_v
    if not lower_map:
        return text
    for raw_p in preserve_tokens or ():
        p_clean = (raw_p or "").strip().lstrip("@").strip()
        if p_clean and p_clean.lower() not in lower_map:
            lower_map[p_clean.lower()] = None

    char_keys_low = {
        (ck or "").strip().lstrip("@").strip().lower()
        for ck in (character_tokens or ())
        if (ck or "").strip().lstrip("@").strip()
    }
    protected_spans: list[tuple[int, int]] = []
    if skip_quotes:
        for qm in _QUOTE_SPAN_RE.finditer(text):
            protected_spans.append((qm.start(), qm.end()))
    if skip_spatial_tags:
        for sm in _SPATIAL_TAG_SPAN_RE.finditer(text):
            protected_spans.append((sm.start(), sm.end()))

    sorted_keys = sorted(lower_map.keys(), key=lambda s: (-len(s), s))
    pattern = re.compile(
        r"@(" + "|".join(re.escape(k) for k in sorted_keys) + r")(?![0-9a-zA-Z_])",
        re.IGNORECASE,
    )

    def _repl(m: re.Match[str]) -> str:
        start_pos = m.start()
        end_pos = m.end()
        if protected_spans and any(ps <= start_pos < pe for ps, pe in protected_spans):
            return m.group(0)
        hit_raw = m.group(1)
        hit_low = hit_raw.lower()
        target = lower_map.get(hit_low)
        if target is None:
            return m.group(0)
        prefix = text[:start_pos]
        if hit_low in char_keys_low:
            already_named_in_paren = bool(
                re.search(
                    rf"{re.escape(hit_raw)}\s*[（(][^）)\n]{{0,32}}$",
                    prefix,
                    re.IGNORECASE,
                )
            )
            if already_named_in_paren:
                return target
            return f"{hit_raw}（{target}）"
        if prevent_numeric_adhesion and target and target[-1].isdigit() and end_pos < len(text):
            nxt_ch = text[end_pos]
            if ("\u4e00" <= nxt_ch <= "\u9fff") or nxt_ch.isalnum():
                if prefix.rstrip().endswith(("（", "(")):
                    return target
                already_named_in_paren = bool(
                    re.search(
                        rf"{re.escape(hit_raw)}\s*[（(][^）)\n]{{0,32}}$",
                        prefix,
                        re.IGNORECASE,
                    )
                )
                if already_named_in_paren:
                    return target
                return f"{hit_raw}（{target}）"
        return target

    return pattern.sub(_repl, text)


def _sanitize_label_for_display(raw: str | None, fallback: str) -> str:
    s = (raw or "").strip()
    if s:
        s = _RAW_ARK_ASSET_LEAK_RE.sub("", s).strip()
    return (s or fallback)[:64]


def _resolve_param_ref_display_entry(
    raw_tok: Any,
    nodes_by_id: dict[str, CanvasNode],
    *,
    allow_ark_asset: bool,
    fallback_label: str,
) -> tuple[str, str] | None:
    tok = str(raw_tok or "").strip()
    if not tok:
        return None
    if tok.startswith(("asset://", "asset-")):
        norm_ark = normalize_ark_asset_id(tok)
        if not allow_ark_asset or not norm_ark:
            return None
        return (norm_ark, fallback_label)
    cand: CanvasNode | None = nodes_by_id.get(tok)
    if cand is None and tok.startswith("node://"):
        cand = nodes_by_id.get(tok[7:].strip())
    if cand is None:
        stripped = tok.lstrip("@").strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            stripped = stripped[1:-1].strip()
        if stripped:
            for nd in nodes_by_id.values():
                if (nd.title or "").strip() == stripped:
                    cand = nd
                    break
    if cand is not None:
        key_u = str((cand.output or {}).get("url") or cand.id).strip()
        lbl = _sanitize_label_for_display(cand.title, fallback_label)
        return (key_u, lbl)
    if tok.startswith("speaker://"):
        sp_name = tok[len("speaker://") :].strip() or fallback_label
        return (tok, _sanitize_label_for_display(f"音色:{sp_name}", fallback_label))
    if tok.startswith(("http://", "https://", "/static/", "tos://", "file://")):
        path_tail = tok.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if path_tail and len(path_tail) <= 40 and "." in path_tail:
            lbl = _sanitize_label_for_display(path_tail, fallback_label)
        else:
            lbl = fallback_label
        return (tok, lbl)
    if tok.startswith("data:"):
        return (tok, fallback_label)
    return (tok, _sanitize_label_for_display(tok, fallback_label))


def _is_derived_provenance_edge(edge: CanvasEdge) -> bool:
    meta = edge.edge_meta
    return isinstance(meta, dict) and str(meta.get("relation") or "").strip().lower() == "derived"


def compute_node_input_ref_mapping(
    node: CanvasNode,
    incoming_edges: Sequence[CanvasEdge],
    nodes_by_id: dict[str, CanvasNode],
    *,
    matched_cards: Sequence[dict[str, Any]] | None = None,
    model_spec: str | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute deterministic 1-based `@图片N/@视频N/@音频N` label mapping mirroring `execute_node_directly`.

    NEVER exposes raw `asset://...` IDs in returned labels.
    """
    eff_params = params if params is not None else dict((node.config or {}).get("params") or {})
    eff_model = (model_spec or str((node.config or {}).get("model") or "")).strip()
    non_derived_edges = [e for e in incoming_edges if not _is_derived_provenance_edge(e)]
    sorted_edges = sort_incoming_edges_deterministically(non_derived_edges, nodes_by_id)

    if node.node_type == "image":
        is_layer_decomp = _coerce_bool(eff_params.get("layer_decomposition"), False)
        img_out_i: list[str] = []
        seen_img_keys_i: set[str] = set()
        if isinstance(eff_params.get("reference_images"), list):
            for tok in eff_params["reference_images"]:
                ent = _resolve_param_ref_display_entry(
                    tok, nodes_by_id, allow_ark_asset=False, fallback_label="参数参考图"
                )
                if ent is not None and ent[0] not in seen_img_keys_i:
                    seen_img_keys_i.add(ent[0])
                    img_out_i.append(ent[1])
        for e in sorted_edges:
            sn = nodes_by_id.get(e.source_node_id)
            if sn is None or sn.node_type != "image":
                continue
            lbl = _sanitize_label_for_display(sn.title, "参考图")
            key_u = str((sn.output or {}).get("url") or sn.id).strip()
            if key_u not in seen_img_keys_i:
                seen_img_keys_i.add(key_u)
                img_out_i.append(lbl)
        if not is_layer_decomp:
            for mc in matched_cards or ():
                if not isinstance(mc, dict):
                    continue
                cname = _sanitize_label_for_display(mc.get("name"), "")
                if not cname:
                    continue
                c_refs = [
                    str(u or "").strip()
                    for u in list(mc.get("reference_image_urls") or [])
                    if str(u or "").strip() and not str(u or "").strip().startswith(("asset://", "asset-"))
                ]
                unresolved_sids: list[str] = []
                for raw_sid in list(mc.get("source_node_ids") or []):
                    sid = str(raw_sid or "").strip()
                    if not sid:
                        continue
                    s_nd = nodes_by_id.get(sid)
                    if s_nd is not None:
                        if s_nd.node_type == "image":
                            su = str((s_nd.output or {}).get("url") or "").strip()
                            if su and su not in c_refs:
                                c_refs.append(su)
                    else:
                        unresolved_sids.append(sid)
                if c_refs:
                    for ru in c_refs:
                        if ru not in seen_img_keys_i:
                            seen_img_keys_i.add(ru)
                            img_out_i.append(f"{cname}(角色卡)")
                elif unresolved_sids:
                    for sid in unresolved_sids:
                        c_key = f"char_node:{sid}"
                        if c_key not in seen_img_keys_i:
                            seen_img_keys_i.add(c_key)
                            img_out_i.append(f"{cname}(角色卡)")
        max_img_map_refs = (
            1 if is_layer_decomp else _image_model_max_refs(eff_model, has_mask=bool(eff_params.get("mask_url")))
        )
        return {
            "images": img_out_i[:max_img_map_refs],
            "videos": [],
            "audios": [],
            "first_frame": None,
            "last_frame": None,
            "use_frame_roles": False,
        }

    if node.node_type == "video":
        vid_prov_map = _infer_video_provider_name(eff_model)
        is_seedance = vid_prov_map == "volcengine"
        is_wan22_s2v_map = vid_prov_map == "dashscope" and _is_wan22_s2v_model(eff_model)
        is_hailuo_23_map = vid_prov_map == "minimax" and _is_minimax_hailuo_23_model(eff_model)
        is_non_omni_i2v_map = _is_non_omni_single_i2v_video_model(eff_model)
        raw_mode = str(eff_params.get("omni_reference_task_type") or eff_params.get("video_mode") or "").strip().lower()
        slot_ff_lbl: str | None = None
        slot_ff_key: str | None = None
        slot_lf_lbl: str | None = None
        has_slot_audio_drive = False
        has_slot_video_ref = False
        unslotted_img_entries: list[tuple[str, str]] = []
        manual_unslotted_img_entries: list[tuple[str, str]] = []
        slotted_ref_img_lbls: list[str] = []
        edge_img_entries: list[tuple[str, str]] = []
        edge_vid_entries: list[tuple[str, str]] = []
        edge_aud_entries: list[tuple[str, str]] = []

        for e in sorted_edges:
            sn = nodes_by_id.get(e.source_node_id)
            if sn is None:
                continue
            norm_slot, _ = normalize_edge_slot((e.edge_meta or {}).get("slot"))
            raw_slot = norm_slot or ""
            lbl = _sanitize_label_for_display(sn.title, sn.node_type)
            sn_out = dict(sn.output or {})
            key_u = str(sn_out.get("url") or sn.id).strip()

            if sn.node_type == "video" and raw_slot in ("first_frame", "last_frame"):
                frame_lbl = f"{lbl}(尾帧)"
                frame_key = f"{sn.id}:frame"
                if raw_slot == "first_frame" and slot_ff_lbl is None:
                    slot_ff_lbl = frame_lbl
                    slot_ff_key = frame_key
                elif raw_slot == "last_frame" and slot_lf_lbl is None:
                    slot_lf_lbl = frame_lbl
                edge_img_entries.append((frame_key, frame_lbl))
                continue

            if sn.node_type == "image":
                edge_img_entries.append((key_u, lbl))
                if raw_slot == "first_frame":
                    if slot_ff_lbl is None:
                        slot_ff_lbl = lbl
                        slot_ff_key = key_u
                elif raw_slot == "last_frame":
                    if slot_lf_lbl is None:
                        slot_lf_lbl = lbl
                elif raw_slot == "reference":
                    slotted_ref_img_lbls.append(lbl)
                else:
                    unslotted_img_entries.append((key_u, lbl))
                    if not bool((e.edge_meta or {}).get("auto_dependency")):
                        manual_unslotted_img_entries.append((key_u, lbl))
            elif sn.node_type == "video":
                edge_vid_entries.append((key_u, lbl))
                if raw_slot == "video_ref":
                    has_slot_video_ref = True
            elif sn.node_type == "audio":
                edge_aud_entries.append((key_u, lbl))
                if raw_slot == "audio_drive":
                    has_slot_audio_drive = True

        param_img_entries: list[tuple[str, str]] = []
        if isinstance(eff_params.get("reference_images"), list):
            for tok in eff_params["reference_images"]:
                ent = _resolve_param_ref_display_entry(
                    tok, nodes_by_id, allow_ark_asset=is_seedance, fallback_label="参数参考图"
                )
                if ent is not None:
                    param_img_entries.append(ent)

        param_vid_entries: list[tuple[str, str]] = []
        if isinstance(eff_params.get("reference_videos"), list):
            for tok in eff_params["reference_videos"]:
                ent = _resolve_param_ref_display_entry(
                    tok, nodes_by_id, allow_ark_asset=is_seedance, fallback_label="参数参考视频"
                )
                if ent is not None:
                    param_vid_entries.append(ent)

        param_aud_entries: list[tuple[str, str]] = []
        if isinstance(eff_params.get("reference_audios"), list):
            for tok in eff_params["reference_audios"]:
                ent = _resolve_param_ref_display_entry(
                    tok, nodes_by_id, allow_ark_asset=is_seedance, fallback_label="参数参考音频"
                )
                if ent is not None:
                    param_aud_entries.append(ent)

        raw_exp_ff = eff_params.get("first_frame_url") or eff_params.get("first_frame")
        raw_exp_lf = eff_params.get("last_frame_url") or eff_params.get("last_frame")
        exp_ff_ent = (
            _resolve_param_ref_display_entry(raw_exp_ff, nodes_by_id, allow_ark_asset=False, fallback_label="参数首帧")
            if raw_exp_ff
            else None
        )
        exp_lf_ent = (
            _resolve_param_ref_display_entry(raw_exp_lf, nodes_by_id, allow_ark_asset=False, fallback_label="参数尾帧")
            if raw_exp_lf
            else None
        )
        has_explicit_ff = exp_ff_ent is not None
        has_explicit_lf = exp_lf_ent is not None
        has_frame_slots = bool(slot_ff_lbl or slot_lf_lbl)
        has_omni_drive_slots = bool(has_slot_audio_drive or has_slot_video_ref)
        is_edit_or_extend = raw_mode in ("edit", "extend")
        is_explicit_reference = raw_mode == "reference"
        is_first_last_mode = raw_mode == "first_last"

        standalone_char_ff_lbl: str | None = None
        for mc in matched_cards or ():
            if not isinstance(mc, dict):
                continue
            cname_ff = _sanitize_label_for_display(mc.get("name"), "")
            if not cname_ff:
                continue
            has_live_card_img = any(
                str(u or "").strip() and not str(u or "").strip().startswith(("asset://", "asset-"))
                for u in list(mc.get("reference_image_urls") or [])
            )
            if not has_live_card_img:
                for raw_sid in list(mc.get("source_node_ids") or []):
                    sid = str(raw_sid or "").strip()
                    if not sid:
                        continue
                    s_nd = nodes_by_id.get(sid)
                    if s_nd is None or (
                        s_nd.node_type == "image" and str((s_nd.output or {}).get("url") or "").strip()
                    ):
                        has_live_card_img = True
                        break
            if has_live_card_img:
                standalone_char_ff_lbl = f"{cname_ff}(角色卡)"
                break

        has_standalone_char_first_frame = (
            is_first_last_mode
            and not has_explicit_ff
            and not has_explicit_lf
            and not has_frame_slots
            and not unslotted_img_entries
            and not param_img_entries
            and not slotted_ref_img_lbls
            and not param_vid_entries
            and not edge_vid_entries
            and not param_aud_entries
            and not edge_aud_entries
            and standalone_char_ff_lbl is not None
        )

        if is_edit_or_extend or is_explicit_reference:
            use_frame_roles = False
        elif has_omni_drive_slots and not (is_first_last_mode and has_frame_slots):
            use_frame_roles = False
        else:
            use_frame_roles = (
                has_frame_slots
                or has_explicit_ff
                or has_explicit_lf
                or (is_first_last_mode and bool(unslotted_img_entries))
                or has_standalone_char_first_frame
            )

        if use_frame_roles:
            ff_out: str | None = None
            ff_key: str | None = None
            if slot_ff_lbl:
                ff_out, ff_key = slot_ff_lbl, slot_ff_key
            elif exp_ff_ent:
                ff_key, ff_out = exp_ff_ent
            elif unslotted_img_entries:
                ff_key, ff_out = unslotted_img_entries[0]
            elif has_standalone_char_first_frame:
                ff_out = standalone_char_ff_lbl

            lf_out: str | None = None
            if slot_lf_lbl:
                lf_out = slot_lf_lbl
            elif exp_lf_ent:
                lf_out = exp_lf_ent[1]
            elif is_first_last_mode:
                if not slot_ff_lbl and not exp_ff_ent and len(manual_unslotted_img_entries) > 1:
                    lf_out = manual_unslotted_img_entries[1][1]
                elif (
                    (slot_ff_lbl or exp_ff_ent)
                    and manual_unslotted_img_entries
                    and manual_unslotted_img_entries[0][0] != ff_key
                ):
                    lf_out = manual_unslotted_img_entries[0][1]
            return {
                "images": [],
                "videos": [],
                "audios": [lbl for _, lbl in (*param_aud_entries, *edge_aud_entries)][:1] if is_wan22_s2v_map else [],
                "first_frame": ff_out,
                "last_frame": None if (is_wan22_s2v_map or is_hailuo_23_map) else lf_out,
                "use_frame_roles": True,
            }

        max_imgs, max_vids, max_auds = _video_model_ref_limits(eff_model)
        img_out: list[str] = []
        seen_img_keys: set[str] = set()
        for k, lbl in (*param_img_entries, *edge_img_entries):
            if k not in seen_img_keys:
                seen_img_keys.add(k)
                img_out.append(lbl)
        for mc in matched_cards or ():
            if not isinstance(mc, dict):
                continue
            cname = _sanitize_label_for_display(mc.get("name"), "")
            if not cname:
                continue
            ark_id = normalize_ark_asset_id(mc.get("ark_asset_id"))
            if is_seedance and ark_id:
                # Runtime (`direct_runner.py`) sends ONLY `ark_id` for this card on Seedance,
                # so dedup strictly by `ark_id` rather than `reference_image_urls[0]`.
                if ark_id not in seen_img_keys:
                    seen_img_keys.add(ark_id)
                    img_out.append(f"{cname}(角色卡)")
                continue

            c_refs = [
                str(u or "").strip()
                for u in list(mc.get("reference_image_urls") or [])
                if str(u or "").strip() and (is_seedance or not str(u or "").strip().startswith(("asset://", "asset-")))
            ]
            unresolved_sids: list[str] = []
            for raw_sid in list(mc.get("source_node_ids") or []):
                sid = str(raw_sid or "").strip()
                if not sid:
                    continue
                s_nd = nodes_by_id.get(sid)
                if s_nd is not None:
                    if s_nd.node_type == "image":
                        su = str((s_nd.output or {}).get("url") or "").strip()
                        if su and su not in c_refs:
                            c_refs.append(su)
                else:
                    unresolved_sids.append(sid)

            # On non-Seedance providers, filter out `ark_asset_id`-only cards (no live image URLs / source nodes).
            if c_refs:
                for ru in c_refs:
                    if ru not in seen_img_keys:
                        seen_img_keys.add(ru)
                        img_out.append(f"{cname}(角色卡)")
            elif unresolved_sids and not (not is_seedance and ark_id):
                for sid in unresolved_sids:
                    c_key = f"char_node:{sid}"
                    if c_key not in seen_img_keys:
                        seen_img_keys.add(c_key)
                        img_out.append(f"{cname}(角色卡)")

        vid_out: list[str] = []
        seen_vid_keys: set[str] = set()
        for k, lbl in (*param_vid_entries, *edge_vid_entries):
            if k not in seen_vid_keys:
                seen_vid_keys.add(k)
                vid_out.append(lbl)

        aud_out: list[str] = []
        seen_aud_keys: set[str] = set()
        for k, lbl in (*param_aud_entries, *edge_aud_entries):
            if k not in seen_aud_keys:
                seen_aud_keys.add(k)
                aud_out.append(lbl)

        if is_non_omni_i2v_map and img_out:
            return {
                "images": [],
                "videos": [],
                "audios": aud_out[:max_auds] if is_wan22_s2v_map else [],
                "first_frame": img_out[0],
                "last_frame": (
                    img_out[1] if (not is_wan22_s2v_map and not is_hailuo_23_map and len(img_out) > 1) else None
                ),
                "use_frame_roles": True,
            }

        return {
            "images": img_out[:max_imgs],
            "videos": vid_out[:max_vids],
            "audios": aud_out[:max_auds],
            "first_frame": None,
            "last_frame": None,
            "use_frame_roles": False,
        }

    if node.node_type == "audio":
        is_sa15 = is_seed_audio_1_5_model(eff_model)
        raw_p_task = _normalize_audio_task_token(str(eff_params.get("purpose") or ""))
        raw_t_task = _normalize_audio_task_token(str(eff_params.get("audio_task_type") or ""))
        if not is_sa15:
            eff_audio_task = "generate"
        elif raw_t_task:
            eff_audio_task = raw_t_task
        elif raw_p_task in ("separate", "dubbing"):
            eff_audio_task = raw_p_task
        else:
            eff_audio_task = "generate"

        aud_pairs: list[tuple[str, str]] = []
        seen_aud_keys = set()
        vid_out = []
        seen_vid_keys = set()
        img_out = []
        seen_img_keys = set()

        # Prepend explicit `params.reference_*` before incoming edges (mirroring `execute_node_directly`).
        if isinstance(eff_params.get("reference_audios"), list):
            for tok in eff_params["reference_audios"]:
                ent = _resolve_param_ref_display_entry(
                    tok, nodes_by_id, allow_ark_asset=False, fallback_label="参数参考音频"
                )
                if ent is not None and ent[0] not in seen_aud_keys:
                    seen_aud_keys.add(ent[0])
                    aud_pairs.append((ent[0], ent[1]))

        raw_ref_vid_single = str(eff_params.get("reference_video_url") or "").strip()
        raw_param_vids = (
            [raw_ref_vid_single]
            if raw_ref_vid_single
            else (list(eff_params["reference_videos"]) if isinstance(eff_params.get("reference_videos"), list) else [])
        )
        for tok in raw_param_vids:
            ent = _resolve_param_ref_display_entry(
                tok, nodes_by_id, allow_ark_asset=False, fallback_label="参数参考视频"
            )
            if ent is not None and ent[0] not in seen_vid_keys:
                seen_vid_keys.add(ent[0])
                vid_out.append(ent[1])

        raw_ref_img_single = str(eff_params.get("reference_image_url") or "").strip()
        raw_param_imgs = (
            [raw_ref_img_single]
            if raw_ref_img_single
            else (list(eff_params["reference_images"]) if isinstance(eff_params.get("reference_images"), list) else [])
        )
        for tok in raw_param_imgs:
            ent = _resolve_param_ref_display_entry(tok, nodes_by_id, allow_ark_asset=False, fallback_label="参数参考图")
            if ent is not None and ent[0] not in seen_img_keys:
                seen_img_keys.add(ent[0])
                img_out.append(ent[1])

        for e in sorted_edges:
            sn = nodes_by_id.get(e.source_node_id)
            if sn is None:
                continue
            lbl = _sanitize_label_for_display(sn.title, sn.node_type)
            sn_out = dict(sn.output or {})
            key_u = str(sn_out.get("url") or sn.id).strip()
            if sn.node_type == "audio":
                if key_u not in seen_aud_keys:
                    seen_aud_keys.add(key_u)
                    aud_pairs.append((key_u, lbl))
            elif sn.node_type == "video":
                if key_u not in seen_vid_keys:
                    seen_vid_keys.add(key_u)
                    vid_out.append(lbl)
            elif sn.node_type == "image":
                if key_u not in seen_img_keys:
                    seen_img_keys.add(key_u)
                    img_out.append(lbl)

        raw_explicit_purpose_m = str(eff_params.get("purpose") or "").strip().lower()
        node_prompt_m = str((node.config or {}).get("prompt") or "")
        has_quoted_dialogue_m = bool(_SA15_QUOTED_DIALOGUE_RE.search(node_prompt_m) or "{" in node_prompt_m)
        ignore_stale_voice_m = raw_explicit_purpose_m in ("music", "sfx") and not has_quoted_dialogue_m

        explicit_voice = (
            None
            if ignore_stale_voice_m
            else resolve_voice_preset(
                eff_params.get("voice_id")
                or eff_params.get("voice_type")
                or eff_params.get("speaker")
                or eff_params.get("voice")
            )
        )
        if explicit_voice:
            explicit_voice = VOICE_PRESET_MAP.get(explicit_voice, explicit_voice)

        eff_aud_m_low = str(eff_model or "").strip().lower().replace("_", "-")
        is_minimax_aud_map = eff_aud_m_low.startswith("minimax:") or eff_aud_m_low.startswith(
            ("speech-2.8", "speech-02", "music-3")
        )
        is_deepseek_aud_map = eff_aud_m_low.startswith("deepseek:") or "deepseek-tts" in eff_aud_m_low
        is_vc_aud_map = is_voice_clone_audio_model(eff_model)
        is_volc_seed_audio_map = bool(
            is_sa15 or (not is_minimax_aud_map and not is_deepseek_aud_map and not is_vc_aud_map)
        )

        is_ti2a_image_connected = (
            is_volc_seed_audio_map
            and bool(img_out)
            and not aud_pairs
            and not vid_out
            and eff_audio_task not in ("separate", "dubbing")
        )
        voice_id_val: str | None = explicit_voice
        voice_id_label: str | None = f"音色:{explicit_voice}" if explicit_voice else None

        if (
            eff_audio_task not in ("separate", "dubbing")
            and matched_cards
            and not ignore_stale_voice_m
            and not (is_ti2a_image_connected and not explicit_voice)
        ):
            char_voices: list[tuple[str, str]] = []
            is_vc_model_m = is_voice_clone_audio_model(eff_model)
            for mc in matched_cards:
                if not isinstance(mc, dict):
                    continue
                if not is_vc_model_m:
                    c_vcl_m = str(mc.get("voice_clone_id") or "").strip()
                    c_vmodel_m = str(mc.get("voice_model_spec") or "").strip()
                    c_raw_vid_m = str(mc.get("voice_id") or "").strip()
                    if (
                        c_vcl_m
                        or (c_vmodel_m and is_voice_clone_audio_model(c_vmodel_m))
                        or c_raw_vid_m.startswith(("qwen-tts-vc-", "cosyvoice-", "vcl_", "S_"))
                    ):
                        if is_sa15:
                            c_vref_m = str(mc.get("voice_reference_audio_url") or "").strip()
                            if (
                                c_vref_m
                                and not c_vref_m.startswith(("speaker://", "file://", "asset://", "tos://"))
                                and c_vref_m not in seen_aud_keys
                            ):
                                seen_aud_keys.add(c_vref_m)
                                cname_m = _sanitize_label_for_display(mc.get("name"), "角色音色")
                                aud_pairs.append((c_vref_m, f"{cname_m}(音色)"))
                        continue
                cv = resolve_voice_preset(mc.get("voice_id"))
                if not cv:
                    continue
                cv_mapped = VOICE_PRESET_MAP.get(cv, cv)
                cname = _sanitize_label_for_display(mc.get("name"), "角色音色")
                char_voices.append((cname, cv_mapped))

            if char_voices:
                if not is_sa15:
                    if not voice_id_val:
                        voice_id_val = char_voices[0][1]
                        voice_id_label = f"{char_voices[0][0]}(音色)"
                else:
                    if explicit_voice:
                        exp_uri = format_seed_audio_1_5_voice_uri(explicit_voice)
                        for cname, mv in char_voices:
                            mv_uri = format_seed_audio_1_5_voice_uri(mv)
                            if mv_uri == exp_uri:
                                voice_id_label = f"{cname}(音色)"
                            elif mv_uri and mv_uri not in seen_aud_keys:
                                seen_aud_keys.add(mv_uri)
                                aud_pairs.append((mv_uri, f"{cname}(音色)"))
                    elif len(char_voices) == 1:
                        voice_id_val = char_voices[0][1]
                        voice_id_label = f"{char_voices[0][0]}(音色)"
                    else:
                        voice_id_val = None
                        voice_id_label = None
                        for cname, mv in char_voices:
                            mv_uri = format_seed_audio_1_5_voice_uri(mv)
                            if mv_uri and mv_uri not in seen_aud_keys:
                                seen_aud_keys.add(mv_uri)
                                aud_pairs.append((mv_uri, f"{cname}(音色)"))

        if eff_audio_task in ("separate", "dubbing"):
            voice_id_val = None
            voice_id_label = None

        if is_minimax_aud_map or is_deepseek_aud_map:
            max_auds = 0
        elif is_vc_aud_map:
            max_auds = 1
        elif is_sa15:
            max_auds = 6
        else:
            max_auds = 3
        if is_sa15:
            if voice_id_val:
                ev_uri = format_seed_audio_1_5_voice_uri(voice_id_val)
                if ev_uri and ev_uri in [k for k, _ in aud_pairs[:max_auds]]:
                    aud_pairs = aud_pairs[:max_auds]
                elif ev_uri:
                    aud_pairs = aud_pairs[: max_auds - 1]
                    aud_pairs.append((ev_uri, voice_id_label or f"音色:{voice_id_val}"))
                else:
                    aud_pairs = aud_pairs[:max_auds]
            else:
                aud_pairs = aud_pairs[:max_auds]
            aud_out = [lbl for _, lbl in aud_pairs]
        elif max_auds == 0:
            aud_out = []
        elif is_vc_aud_map:
            aud_out = [lbl for _, lbl in aud_pairs[:1]]
        else:
            aud_out = [lbl for _, lbl in aud_pairs]
            if not aud_out and voice_id_val:
                aud_out.append(voice_id_label or f"音色:{voice_id_val}")
            aud_out = aud_out[:max_auds]

        if eff_audio_task == "separate":
            return {
                "images": [],
                "videos": [],
                "audios": aud_out[:1],
                "first_frame": None,
                "last_frame": None,
                "use_frame_roles": False,
            }
        if eff_audio_task == "dubbing":
            return {
                "images": [],
                "videos": vid_out[:1] if is_sa15 else [],
                "audios": [],
                "first_frame": None,
                "last_frame": None,
                "use_frame_roles": False,
            }
        is_ti2a_final = (
            is_volc_seed_audio_map
            and bool(img_out)
            and not aud_out
            and not vid_out
            and eff_audio_task not in ("separate", "dubbing")
        )
        return {
            "images": img_out[:1] if is_ti2a_final else [],
            "videos": vid_out[:1] if is_sa15 else [],
            "audios": aud_out,
            "first_frame": None,
            "last_frame": None,
            "use_frame_roles": False,
        }

    return {
        "images": [],
        "videos": [],
        "audios": [],
        "first_frame": None,
        "last_frame": None,
        "use_frame_roles": False,
    }


def format_node_input_ref_mapping(
    mapping: dict[str, Any],
    *,
    node_type: str | None = None,
) -> str:
    """Format `compute_node_input_ref_mapping` result as deterministic reference mapping text.

    For video nodes (default), formats `@图片1=..., @视频1=..., @音频1=...`.
    For audio nodes (`node_type == "audio"`), Seed Audio 1.5 binds images & videos implicitly via
    `role` (NOT `@图片1` / `@视频1` prompt tokens), so images/videos format as `参考图=...` /
    `参考视频=...` while audios keep `@音频1=...`.
    """
    parts: list[str] = []
    if mapping.get("use_frame_roles"):
        if mapping.get("first_frame"):
            parts.append(f"首帧={mapping['first_frame']}")
        if mapping.get("last_frame"):
            parts.append(f"尾帧={mapping['last_frame']}")
        return ", ".join(parts)
    nt_low = (node_type or "").strip().lower()
    is_audio = nt_low == "audio"
    is_image = nt_low == "image"
    imgs = list(mapping.get("images") or [])
    vids = list(mapping.get("videos") or [])
    auds = list(mapping.get("audios") or [])
    if is_image:
        for idx, lbl in enumerate(imgs, start=1):
            parts.append(f"图{idx}={lbl}")
        return ", ".join(parts)
    if is_audio:
        for lbl in imgs:
            parts.append(f"参考图={lbl}")
        for lbl in vids:
            parts.append(f"参考视频={lbl}")
    else:
        for idx, lbl in enumerate(imgs, start=1):
            parts.append(f"@图片{idx}={lbl}")
        for idx, lbl in enumerate(vids, start=1):
            parts.append(f"@视频{idx}={lbl}")
    for idx, lbl in enumerate(auds, start=1):
        parts.append(f"@音频{idx}={lbl}")
    return ", ".join(parts)
