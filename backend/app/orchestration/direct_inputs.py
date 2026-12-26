"""Pure snapshots used before preparation and while merging a fresh result."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.orchestration.generation_rules import (
    _CANONICAL_IMAGE_RATIO_SET,
    _STUDIO_SKIP_BIBLE_MODES,
    _closest_canonical_image_ratio,
    _coerce_bool,
    _safe_num,
)


@dataclass(frozen=True, slots=True)
class DirectInputs:
    persisted_params: dict[str, Any]
    inpaint: dict[str, Any]
    character_ids: list[str] | None
    draft_task_id: str | None
    confirm_overwrite: bool


def split_inputs(
    node_type: str, params: dict[str, Any] | None, ephemeral_inpaint: dict[str, Any] | None
) -> DirectInputs:
    params = dict(params) if isinstance(params, dict) else {}
    ephemeral_char_ids_raw = params.pop("_explicit_character_ids", None)
    transient_inpaint = params.pop("_ephemeral_inpaint", None)
    popped_mask_url = params.pop("mask_url", None)
    popped_mask_bbox = params.pop("mask_bbox_pct", None)
    popped_draft_task_id = params.pop("draft_task_id", None)
    params.pop("last_skip_reason", None)
    confirm_overwrite_flag = _coerce_bool(params.pop("confirm_overwrite", False), False)
    eff_inpaint: dict[str, Any] = {}
    if isinstance(transient_inpaint, dict):
        eff_inpaint.update(transient_inpaint)
    if isinstance(ephemeral_inpaint, dict):
        eff_inpaint.update(ephemeral_inpaint)
    if popped_mask_url and not eff_inpaint.get("mask_url"):
        eff_inpaint["mask_url"] = popped_mask_url
    if popped_mask_bbox is not None and eff_inpaint.get("mask_bbox_pct") is None:
        eff_inpaint["mask_bbox_pct"] = popped_mask_bbox
    combined_char_ids: list[str] = []
    for raw_cid_src in (params.get("character_ids"), ephemeral_char_ids_raw):
        if isinstance(raw_cid_src, str) and raw_cid_src.strip():
            combined_char_ids.append(raw_cid_src.strip())
        elif isinstance(raw_cid_src, (list, tuple, set)):
            for cid_item in raw_cid_src:
                cid_s = str(cid_item or "").strip()
                if cid_s:
                    combined_char_ids.append(cid_s)
    explicit_char_ids = list(dict.fromkeys(combined_char_ids)) or None

    draft_id = (str(popped_draft_task_id or "").strip() or None) if node_type == "video" else None
    return DirectInputs(params, eff_inpaint, explicit_char_ids, draft_id, confirm_overwrite_flag)


@dataclass(frozen=True, slots=True)
class PromptContext:
    upstream: str
    capped: str
    effective: str


def prepare_prompt(
    *,
    node_type: str,
    prompt: str,
    upstream: str,
    captions: str,
    execution_mode: str,
    inject_upstream_text: bool,
    is_image_layer_decomp: bool,
    draft_task_id: str | None,
) -> PromptContext:
    # Strictly isolate `upstream_text` (text nodes ONLY) from non-text `media_caption`/`sn.summary`!
    # Only `text` LLM nodes consume upstream media captions; `image`/`video` NEVER receive media captions/summaries.
    if node_type == "text":
        upstream_text = "\n".join(p for p in (upstream, captions) if p)
    else:
        upstream_text = upstream
    # Cap upstream context to <= 400 chars for image/video/agent generation, and never inject into spoken TTS!
    capped_upstream_text = (
        upstream_text[:400] if (node_type in ("image", "video") or execution_mode == "agent") else upstream_text
    )
    effective_prompt = (
        f"{prompt}\n\n参考上下文:\n{capped_upstream_text}"
        if (
            inject_upstream_text
            and capped_upstream_text
            and node_type != "audio"
            and not is_image_layer_decomp
            and not draft_task_id
        )
        else prompt
    )

    return PromptContext(upstream_text, capped_upstream_text, effective_prompt)


@dataclass(frozen=True, slots=True, kw_only=True)
class CardReferences:
    all_cards: list[dict[str, Any]]
    matched: list[dict[str, Any]]
    images: list[str]
    standard: list[tuple[str, str | None, str | None]]
    seedance: list[tuple[str, str | None, str | None]]
    aliases: dict[str, list[str]]
    ark_only: list[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class GenerationInput:
    prompt: str
    model_spec: str | None
    params: dict[str, Any]
    owner_user_id: str | None
    watermark: bool
    prev_output: dict[str, Any]
    next_version: int


def next_version(version: int | None, output: dict[str, Any]) -> int:
    versions = list(output.get("versions") or [])
    if not (versions or output.get("url") or output.get("text")):
        return 1
    return 1 + max(int(version or 0), *(int(v.get("version") or 0) for v in versions if isinstance(v, dict)), 0)


@dataclass(frozen=True, slots=True)
class VisualContext:
    cards: CardReferences
    production_bible: dict[str, Any]
    upstream: str
    inject_upstream: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageSettings:
    ratio: str
    explicit_ratio: str
    inferred_ratio: str
    transparent_bg: bool
    decompose: bool
    inpaint: dict[str, Any]
    studio_mode: str


def resolve_image_settings(
    *,
    node_type: str,
    params: dict[str, Any],
    prompt: str,
    eff_inpaint: dict[str, Any],
    prev_output: dict[str, Any],
    production_bible: dict[str, Any],
    upstream_images: list[dict[str, Any]],
) -> ImageSettings:
    """Compute the canvas ratio shared by image, video and sandbox requests."""
    is_image_layer_decomp = node_type == "image" and _coerce_bool(params.get("layer_decomposition"), False)
    transparent_bg = bool(
        _coerce_bool(params.get("transparent_bg"), False)
        or ("抠图" in prompt and "不要抠图" not in prompt and "勿抠图" not in prompt)
    )
    studio_mode = (
        str(
            params.get("studio_mode")
            or params.get("image_process_mode")
            or params.get("studio_action")
            or params.get("action")
            or params.get("mode")
            or ""
        )
        .strip()
        .lower()
    )
    explicit_ratio = str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
    ignore_pb = _coerce_bool(params.get("ignore_production_bible"), False)
    bible_default_ratio = "" if ignore_pb else str((production_bible or {}).get("default_ratio") or "").strip()
    _pre_is_img_studio_op = node_type == "image" and bool(
        transparent_bg
        or _coerce_bool(params.get("cutout"), False)
        or str(params.get("background") or "").strip().lower() == "transparent"
        or str(params.get("annotated_ref_url") or "").strip()
        or str(params.get("mask_url") or eff_inpaint.get("mask_url") or "").strip()
        or isinstance(params.get("mask_bbox_pct") or eff_inpaint.get("mask_bbox_pct"), dict)
        or studio_mode in _STUDIO_SKIP_BIBLE_MODES
    )
    _pre_is_outpaint = studio_mode == "outpaint"
    _pre_lock_studio_src_ratio = _pre_is_img_studio_op and not _pre_is_outpaint
    inferred_studio_src_ratio = ""
    if node_type == "image" and not explicit_ratio and _pre_lock_studio_src_ratio:
        prev_out_url_pre = str(prev_output.get("url") or "").strip()
        raw_param_refs_pre: list[str] = []
        if isinstance(params.get("reference_images"), list):
            for r_tok_pre in params["reference_images"]:
                rs_pre = str(r_tok_pre or "").strip()
                if rs_pre:
                    raw_param_refs_pre.append(rs_pre)
        for single_rk_pre in ("reference_image_url", "image_url"):
            rs_single_pre = str(params.get(single_rk_pre) or "").strip()
            if rs_single_pre and rs_single_pre not in raw_param_refs_pre:
                raw_param_refs_pre.append(rs_single_pre)
        first_param_ref_pre = raw_param_refs_pre[0] if raw_param_refs_pre else ""
        has_external_param_ref = bool(
            first_param_ref_pre and (not prev_out_url_pre or first_param_ref_pre != prev_out_url_pre)
        )
        if upstream_images:
            um0 = upstream_images[0]
            um0_r = str(um0.get("ratio") or "").strip().replace("：", ":")
            if um0.get("width") and um0.get("height"):
                inferred_studio_src_ratio = _closest_canonical_image_ratio(
                    _safe_num(um0.get("width"), 0.0),
                    _safe_num(um0.get("height"), 0.0),
                ) or (um0_r if um0_r in _CANONICAL_IMAGE_RATIO_SET else "")
            elif um0_r in _CANONICAL_IMAGE_RATIO_SET:
                inferred_studio_src_ratio = um0_r
        elif not has_external_param_ref:
            prev_r_cand = str(prev_output.get("ratio") or "").strip().replace("：", ":")
            if prev_r_cand in _CANONICAL_IMAGE_RATIO_SET:
                inferred_studio_src_ratio = prev_r_cand
            elif prev_output.get("width") and prev_output.get("height"):
                inferred_studio_src_ratio = (
                    _closest_canonical_image_ratio(
                        _safe_num(prev_output.get("width"), 0.0),
                        _safe_num(prev_output.get("height"), 0.0),
                    )
                    or ""
                )
    ratio = (
        explicit_ratio
        or inferred_studio_src_ratio
        or ("" if _pre_lock_studio_src_ratio else bible_default_ratio)
        or "16:9"
    )

    return ImageSettings(
        ratio=ratio,
        explicit_ratio=explicit_ratio,
        inferred_ratio=inferred_studio_src_ratio,
        transparent_bg=transparent_bg,
        decompose=is_image_layer_decomp,
        inpaint=eff_inpaint,
        studio_mode=studio_mode,
    )
