"""Image editing, mask and layer planning, generation and asset conversion."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.core.database import release_readonly_tx
from app.models.asset import Asset
from app.orchestration.direct_dispatch import Dispatch, ExecutionCancelledError, GenerationIO
from app.orchestration.direct_inputs import GenerationInput, ImageSettings, VisualContext
from app.orchestration.direct_result import Candidate, ImageOutput
from app.orchestration.generation_rules import (
    _CANONICAL_IMAGE_RATIO_SET,
    _CANONICAL_MODALITY_TOKEN_RE,
    _DEFAULT_AUTO_LAYER_PROMPTS,
    _LAYER_DECOMP_UNSUPPORTED_IMAGE_EXTS,
    _RAW_ARK_ASSET_LEAK_RE,
    _SPATIAL_TAG_SPAN_RE,
    _STUDIO_SKIP_BIBLE_MODES,
    MAX_SPAWNED_LAYER_NODES,
    MAX_TOTAL_INLINE_BYTES_SEEDANCE,
    _assemble_budgeted_media_prompt,
    _closest_canonical_image_ratio,
    _coerce_bool,
    _coerce_seed_int,
    _enforce_inline_payload_budget,
    _extract_card_clean_aliases,
    _image_model_max_refs,
    _image_vendor_prompt_max_chars,
    _InlinePayloadBudget,
    _is_seedream_5_0_model,
    _is_seedream_5_5_model,
    _safe_num,
)
from app.orchestration.input_references import (
    _dedup_labeled_urls,
    _substitute_at_tokens_in_place,
)
from app.orchestration.media_processing import (
    _b64decode_async,
    _b64encode_async,
    _load_media_bytes_for_processing,
    _prepare_layer_decomp_image_sync,
    _probe_image_dimensions_sync,
    _run_pillow_inpaint_composite,
    _synthesize_bbox_mask_bytes_sync,
)
from app.orchestration.media_result import decode_generated_data_uri
from app.orchestration.provider_call import image_call_options
from app.orchestration.upstream_media import (
    _resolve_ref_tokens_to_provider_urls,
    _resolve_ref_tokens_with_labels,
    _SlottedUpstreamContext,
)
from app.providers import (
    ImageGenerationRequest,
    ImageGenProvider,
    MediaGenerationResult,
)
from app.services.usage_audit import AuditHandle
from app.storage.auth import is_internal_storage_url
from app.storage.media import upload_media_bytes

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class _ImagePlan:
    provider: ImageGenProvider
    request: ImageGenerationRequest
    audit: dict[str, Any]
    bbox: tuple[float, float, float, float] | None
    base_url: str | None
    original: bytes | None
    transparent_bg: bool
    seed: int | None
    edit_source: dict | None = None
    region_mask: bytes | None = None


async def generate_image(
    io: GenerationIO,
    inputs: GenerationInput,
    dispatch: Dispatch,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    visual: VisualContext,
    inline_budget: _InlinePayloadBudget | None,
    settings: ImageSettings,
) -> Candidate:
    plan = await _prepare_image(
        io,
        inputs,
        slotted_ctx=slotted_ctx,
        visual=visual,
        inline_budget=inline_budget,
        settings=settings,
    )
    options = image_call_options(plan.provider.generate_image, dispatch.progress, dispatch.cancelled)
    async with dispatch.audit(io.db, **plan.audit) as audit:
        with dispatch.submit(audit):
            res = await plan.provider.generate_image(plan.request, **options)
        return await _convert_image(io, inputs, plan, res, audit)


async def _prepare_image(
    io: GenerationIO,
    inputs: GenerationInput,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    visual: VisualContext,
    inline_budget: _InlinePayloadBudget | None,
    settings: ImageSettings,
) -> _ImagePlan:
    db = io.db
    node = io.node
    canvas_id = io.node.canvas_id
    storage = io.storage
    models = io.models
    model_spec = inputs.model_spec
    owner_user_id = inputs.owner_user_id
    params = inputs.params
    prompt = inputs.prompt
    watermark = inputs.watermark

    cards = visual.cards
    production_bible = visual.production_bible
    capped_upstream_text = visual.upstream
    inject_upstream_text = visual.inject_upstream
    ratio = settings.ratio
    explicit_ratio = settings.explicit_ratio
    inferred_studio_src_ratio = settings.inferred_ratio
    transparent_bg = settings.transparent_bg
    is_image_layer_decomp = settings.decompose
    eff_inpaint = settings.inpaint
    edit_source = dict(eff_inpaint["edit_source"]) if eff_inpaint.get("edit_source") else None
    region_mask = None
    studio_mode = settings.studio_mode
    all_cards = cards.all_cards
    matched_cards = cards.matched
    char_aliases_by_name_low = cards.aliases
    character_ref_entries_standard = cards.standard
    prev_output = inputs.prev_output
    upstream_images = slotted_ctx.all_edge_images
    dropped_img_refs = [item for item in slotted_ctx.dropped_media_refs if item[1] == "image"]
    if dropped_img_refs:
        bad_titles = "、".join(dict.fromkeys(item[0] for item in dropped_img_refs[:3]))
        raise RuntimeError(
            f"上游参考图片节点「{bad_titles}」读取或编码失败，已中止生成以防退化为纯文生图，"
            "请检查原图是否已失效、格式是否受支持或超出体积上限"
        )
    provider, model_id = models.resolve_image(model_spec)
    generated_provider_name = getattr(provider, "provider_name", None)
    img_prov_name = str(generated_provider_name or "").strip().lower()
    layer_decomp = is_image_layer_decomp
    if layer_decomp and img_prov_name != "volcengine":
        raise ValueError("图层拆分仅火山方舟 Seedream 5.5 支持，请切换至 Seedream 5.5 后再开启图层拆分")
    raw_refs = params.get("reference_images")
    explicit_ref_pairs: list[tuple[str, str | None]] = []
    if isinstance(raw_refs, list) and raw_refs:
        explicit_ref_pairs = await _resolve_ref_tokens_with_labels(
            raw_refs[:1] if layer_decomp else raw_refs,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_ark_asset=False,
            allow_tos_uri=False,
            inline_budget=inline_budget,
        )
    explicit_refs = [u for u, _ in explicit_ref_pairs]

    resolved_mask: str | None = None
    bbox_postprocess_pct: tuple[float, float, float, float] | None = None
    inpaint_base_raw_url: str | None = None
    inpaint_orig_bytes_cached: bytes | None = None
    bbox_constraint_block: str | None = None

    if layer_decomp:
        ref_imgs, effective_prompt = await _prepare_layers(io, inputs, slotted_ctx, explicit_refs, inline_budget)
    else:
        raw_mask_url = eff_inpaint.get("mask_url") or params.get("mask_url")
        if raw_mask_url:
            mask_urls = await _resolve_ref_tokens_to_provider_urls(
                [raw_mask_url],
                db=db,
                canvas_id=canvas_id,
                context_node=node,
                storage=storage,
                requester_user_id=owner_user_id,
                allow_ark_asset=False,
                allow_tos_uri=False,
                inline_budget=inline_budget,
            )
            resolved_mask = mask_urls[0] if mask_urls else None

        raw_point_tags = eff_inpaint.get("point_tags")
        point_tags: list[str] = (
            [str(pt).strip() for pt in raw_point_tags if str(pt or "").strip()]
            if isinstance(raw_point_tags, list)
            else []
        )

        raw_bbox = eff_inpaint.get("mask_bbox_pct") or params.get("mask_bbox_pct")
        if isinstance(raw_bbox, dict):
            if any(k in raw_bbox for k in ("x0", "x1", "y0", "y1")):
                rx0 = _safe_num(raw_bbox.get("x0", 0), 0.0)
                rx1 = _safe_num(raw_bbox.get("x1", 100), 100.0)
                ry0 = _safe_num(raw_bbox.get("y0", 0), 0.0)
                ry1 = _safe_num(raw_bbox.get("y1", 100), 100.0)
                bbox_vals = (rx0, rx1, ry0, ry1)
                is_frac_bbox = not edit_source and max(bbox_vals) <= 1.0 and any(0.0 < v < 1.0 for v in bbox_vals)
                scale_pct = 100.0 if is_frac_bbox else 1.0
                x0_f = max(0.0, min(100.0, rx0 * scale_pct))
                x1_f = max(x0_f, min(100.0, rx1 * scale_pct))
                y0_f = max(0.0, min(100.0, ry0 * scale_pct))
                y1_f = max(y0_f, min(100.0, ry1 * scale_pct))
            else:
                bx = _safe_num(raw_bbox.get("x", 0), 0.0)
                by = _safe_num(raw_bbox.get("y", 0), 0.0)
                bw = _safe_num(raw_bbox.get("w", 100), 100.0)
                bh = _safe_num(raw_bbox.get("h", 100), 100.0)
                bbox_vals = (bx, by, bw, bh)
                is_frac_bbox = not edit_source and max(bbox_vals) <= 1.0 and any(0.0 < v < 1.0 for v in bbox_vals)
                scale_pct = 100.0 if is_frac_bbox else 1.0
                x0_f = max(0.0, min(100.0, bx * scale_pct))
                x1_f = max(x0_f, min(100.0, (bx + bw) * scale_pct))
                y0_f = max(0.0, min(100.0, by * scale_pct))
                y1_f = max(y0_f, min(100.0, (by + bh) * scale_pct))
            x0, x1 = round(x0_f), round(x1_f)
            y0, y1 = round(y0_f), round(y1_f)
            bx1 = max(0, min(999, int(round((x0_f / 100.0) * 1000.0))))
            by1 = max(0, min(999, int(round((y0_f / 100.0) * 1000.0))))
            bx2 = max(bx1, min(999, int(round((x1_f / 100.0) * 1000.0))))
            by2 = max(by1, min(999, int(round((y1_f / 100.0) * 1000.0))))
            nl_bbox_block = (
                f"[局部重绘选区约束：仅修改画面左起 {x0}%~{x1}%、上起 {y0}%~{y1}% 涂抹区域，"
                "其余未涂抹背景与主体像素严格保持原图不变]"
            )
            bbox_constraint_block = (
                f"图 1 <bbox>{bx1} {by1} {bx2} {by2}</bbox>\n{nl_bbox_block}"
                if img_prov_name == "volcengine"
                else nl_bbox_block
            )
            bbox_postprocess_pct = (x0_f, y0_f, x1_f, y1_f)

        _omit_outpaint_edge_imgs = bool(studio_mode == "outpaint" and resolved_mask and explicit_ref_pairs)
        _eff_edge_img_entries = [] if _omit_outpaint_edge_imgs else slotted_ctx.edge_image_entries
        base_img_entries_ordered: list[tuple[str, str | None, str | None]] = [
            *((u, lbl, None) for u, lbl in explicit_ref_pairs),
            *((u, lbl, None) for lbl, u in _eff_edge_img_entries),
            *character_ref_entries_standard,
        ]
        if edit_source and (layer_decomp or (raw_mask_url and not resolved_mask)):
            raise ValueError("局部修改缺少有效蒙版或所选路线不能保留底图。")
        if edit_source or resolved_mask or isinstance(raw_bbox, dict) or point_tags:
            inpaint_base_raw_url = (
                str(
                    eff_inpaint.get("source_image_url")
                    or (raw_refs[0] if isinstance(raw_refs, list) and raw_refs else "")
                    or prev_output.get("url")
                    or (slotted_ctx.raw_edge_image_urls[0] if slotted_ctx.raw_edge_image_urls else "")
                    or (upstream_images[0] if upstream_images else "")
                ).strip()
                or None
            )
            if inpaint_base_raw_url:
                base_provider_pairs = await _resolve_ref_tokens_with_labels(
                    [inpaint_base_raw_url],
                    db=db,
                    canvas_id=canvas_id,
                    context_node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                    allow_ark_asset=False,
                    allow_tos_uri=False,
                )
                if edit_source:
                    from app.orchestration.image_evidence import measure_region, visual_size

                    if not base_provider_pairs or base_provider_pairs[0][0] == resolved_mask:
                        raise ValueError("底图未能转换成模型输入，已阻止整图重画。")
                    inpaint_orig_bytes_cached = await _load_media_bytes_for_processing(
                        inpaint_base_raw_url, db=db, node=node, storage=storage, requester_user_id=owner_user_id
                    )
                    if not inpaint_orig_bytes_cached:
                        raise ValueError("无法核对局部修改底图，请重新选择。")
                    dims = await asyncio.to_thread(visual_size, inpaint_orig_bytes_cached)
                    if not explicit_ratio or explicit_ratio == "auto":
                        ratio = _closest_canonical_image_ratio(*dims) or ratio
                    if resolved_mask:
                        region_mask = await _load_media_bytes_for_processing(
                            resolved_mask, db=db, node=node, storage=storage, requester_user_id=owner_user_id
                        )
                        if not region_mask:
                            raise ValueError("无法读取蒙版，请重新圈选。")
                    elif bbox_postprocess_pct is not None:
                        region_mask = await asyncio.to_thread(
                            _synthesize_bbox_mask_bytes_sync, *dims, *bbox_postprocess_pct
                        )
                    if region_mask:
                        if re.fullmatch(r"\d+:\d+", ratio):
                            w, h = map(int, ratio.split(":"))
                            if not w or not h or abs(dims[0] * h / (dims[1] * w) - 1) > 0.03:
                                raise ValueError("底图与生成画幅不匹配，请选择相同画幅后再修改。")
                        edit_source["region"] = await asyncio.to_thread(
                            measure_region, inpaint_orig_bytes_cached, region_mask
                        )
                    elif edit_source["mode"] in ("mask", "region"):
                        raise ValueError("无法验证指定的修改范围。")
                if base_provider_pairs:
                    base_img_entries_ordered = [
                        (base_provider_pairs[0][0], base_provider_pairs[0][1], None),
                        *((u, lbl, None) for u, lbl in explicit_ref_pairs),
                        *((u, lbl, None) for lbl, u in _eff_edge_img_entries),
                        *character_ref_entries_standard,
                    ]
                if not explicit_ratio and not edit_source:
                    prev_out_url_s = str(prev_output.get("url") or "").strip()
                    prev_out_ratio_s = str(prev_output.get("ratio") or "").strip().replace("：", ":")
                    same_as_prev_out = not prev_out_url_s or inpaint_base_raw_url == prev_out_url_s
                    inferred_inpaint_ratio: str | None = None
                    if same_as_prev_out and prev_out_ratio_s in _CANONICAL_IMAGE_RATIO_SET:
                        inferred_inpaint_ratio = prev_out_ratio_s
                    if inferred_inpaint_ratio is None:
                        inpaint_orig_bytes_cached = inpaint_orig_bytes_cached or await _load_media_bytes_for_processing(
                            inpaint_base_raw_url,
                            db=db,
                            node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                        )
                        await release_readonly_tx(db)
                        if inpaint_orig_bytes_cached:
                            orig_dims_pre = await asyncio.to_thread(
                                _probe_image_dimensions_sync,
                                inpaint_orig_bytes_cached,
                            )
                            if orig_dims_pre is not None:
                                inferred_inpaint_ratio = _closest_canonical_image_ratio(
                                    orig_dims_pre[0], orig_dims_pre[1]
                                )
                    if (
                        inferred_inpaint_ratio is None
                        and same_as_prev_out
                        and prev_output.get("width")
                        and prev_output.get("height")
                    ):
                        inferred_inpaint_ratio = _closest_canonical_image_ratio(
                            _safe_num(prev_output.get("width"), 0.0),
                            _safe_num(prev_output.get("height"), 0.0),
                        )
                    if inferred_inpaint_ratio is None and prev_out_ratio_s in _CANONICAL_IMAGE_RATIO_SET:
                        inferred_inpaint_ratio = prev_out_ratio_s
                    if inferred_inpaint_ratio:
                        ratio = inferred_inpaint_ratio

        merged_img_entries = _dedup_labeled_urls(base_img_entries_ordered)
        max_img_refs = _image_model_max_refs(
            f"{img_prov_name}:{model_id}" if img_prov_name else model_id,
            has_mask=bool(resolved_mask),
        )
        final_img_entries_list = merged_img_entries[:max_img_refs]
        ref_imgs = [u for u, _, _ in final_img_entries_list]
        if edit_source and (not ref_imgs or not inpaint_base_raw_url or ref_imgs[0] != base_provider_pairs[0][0]):
            raise ValueError("局部编辑的实际首张输入与指定底图不一致，未发送请求。")

        img_char_first_idx: dict[str, int] = {}
        img_token_map: dict[str, str] = {}
        seen_img_tok_low: set[str] = set()
        for idx_im, (_u, ntitles, cnames) in enumerate(final_img_entries_list, start=1):
            prompt_idx = idx_im if (not resolved_mask or idx_im == 1) else idx_im + 1
            for nt in ntitles:
                nt_low = nt.lower()
                if nt_low not in seen_img_tok_low:
                    seen_img_tok_low.add(nt_low)
                    img_token_map[nt] = f"图{prompt_idx}"
            for cn in cnames:
                cn_low = cn.lower()
                img_char_first_idx.setdefault(cn_low, prompt_idx)
                if cn_low not in seen_img_tok_low:
                    seen_img_tok_low.add(cn_low)
                    img_token_map[cn] = f"图{prompt_idx}"
        for idx_im, (_u, _ntitles, cnames) in enumerate(final_img_entries_list, start=1):
            prompt_idx = idx_im if (not resolved_mask or idx_im == 1) else idx_im + 1
            for cn in cnames:
                for al in char_aliases_by_name_low.get(cn.lower(), ()):
                    al_low = al.lower()
                    if al_low not in seen_img_tok_low:
                        seen_img_tok_low.add(al_low)
                        img_token_map[al] = f"图{prompt_idx}"

        preserve_img_tokens = [
            *slotted_ctx.upstream_node_titles,
            *(str(c.get("name") or "").strip() for c in all_cards if isinstance(c, dict)),
            *(al for c in all_cards if isinstance(c, dict) for al in _extract_card_clean_aliases(c)),
        ]
        prompt_for_img = prompt
        if (
            resolved_mask
            and len(final_img_entries_list) >= 2
            and "参考图2白色区域" not in prompt_for_img
            and not re.search(r"图\s*2[^，。,\n]{0,12}蒙版", prompt_for_img)
        ):
            inp_prot_items: list[str] = []

            def _mask_inp_span(m_sp: re.Match[str]) -> str:
                ph = f"__INP_PROT_{len(inp_prot_items)}__"
                inp_prot_items.append(m_sp.group(0))
                return ph

            prompt_for_img = _SPATIAL_TAG_SPAN_RE.sub(_mask_inp_span, prompt_for_img)
            prompt_for_img = re.sub(
                r"""https?://[^\s，。；！？：、（）【】《》"“”'‘’<>)\]]+""",
                _mask_inp_span,
                prompt_for_img,
            )
            if "@" in prompt_for_img:
                known_non_mod_tokens = sorted(
                    {
                        clean_tok
                        for raw_tok in (*img_token_map.keys(), *preserve_img_tokens)
                        for clean_tok in [(raw_tok or "").strip().lstrip("@").strip()]
                        if clean_tok
                        and not _CANONICAL_MODALITY_TOKEN_RE.match(clean_tok)
                        and not re.match(r"^(?:参考)?图片?\s*\d+$", clean_tok)
                    },
                    key=lambda s: (-len(s), s),
                )
                at_branches: list[str] = []
                if known_non_mod_tokens:
                    at_branches.append(
                        r"@(?:" + "|".join(re.escape(t) for t in known_non_mod_tokens) + r")(?![0-9a-zA-Z_])"
                    )
                at_branches.extend(
                    (
                        r"@(?:参考)?图片?\s*\d+(?![0-9a-zA-Z_])",
                        r"""@[^\s,，。；;！!？?：:、（）()\[\]【】"“”'‘’@]*?图片?\s*\d+(?![0-9a-zA-Z_])""",
                        r"""@[^\s,，。；;！!？?：:、（）()\[\]【】"“”'‘’@]+""",
                    )
                )
                at_scan_re = re.compile("|".join(at_branches), re.IGNORECASE)

                def _mask_non_mod_at(m_at: re.Match[str]) -> str:
                    tok_s = m_at.group(0)
                    if re.match(r"^@(?:参考)?图片?\s*\d+(?![0-9a-zA-Z_])$", tok_s):
                        return tok_s
                    return _mask_inp_span(m_at)

                prompt_for_img = at_scan_re.sub(_mask_non_mod_at, prompt_for_img)

            max_shift_k = len(final_img_entries_list)

            def _shift_inpaint_img_ref(m_ref: re.Match[str]) -> str:
                k_val = int(m_ref.group(2))
                if 2 <= k_val <= max_shift_k:
                    ref_prefix = m_ref.group(1) or ""
                    return f"{ref_prefix}图{k_val + 1}"
                return m_ref.group(0)

            prompt_for_img = re.sub(
                r"@?(参考)?@?图片?\s*(\d+)(?![0-9a-zA-Z_]|\.\d)",
                _shift_inpaint_img_ref,
                prompt_for_img,
            )
            for prot_idx in range(len(inp_prot_items) - 1, -1, -1):
                prompt_for_img = prompt_for_img.replace(f"__INP_PROT_{prot_idx}__", inp_prot_items[prot_idx])

        if img_token_map and "@" in prompt_for_img:
            img_prompt_body = _substitute_at_tokens_in_place(
                prompt_for_img,
                img_token_map,
                preserve_tokens=preserve_img_tokens,
                skip_spatial_tags=True,
            )
        else:
            img_prompt_body = prompt_for_img

        anchor_specs_img: list[tuple[str, str, str, str]] = []
        if matched_cards:
            prompt_low_for_anchor = (prompt or "").lower()
            for mc in matched_cards:
                cname = str(mc.get("name") or "").strip().lstrip("@").strip()
                cdesc = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("description") or "").strip()).strip()
                cneg = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("negative_prompt") or "").strip()).strip()
                if not cname or not (cdesc or cneg):
                    continue
                c_aliases = _extract_card_clean_aliases(mc)
                if c_aliases:
                    ordered_als = sorted(
                        c_aliases,
                        key=lambda a: 0 if a.lower() in prompt_low_for_anchor else 1,
                    )
                    alias_tag = f"（别名：{'/'.join(ordered_als[:6])}）"
                else:
                    alias_tag = ""
                c_img_idx = img_char_first_idx.get(cname.lower())
                head_img = f"角色设定锚点 · {cname}{alias_tag}"
                img_sfx = f"（见图{c_img_idx}）" if c_img_idx is not None else ""
                anchor_specs_img.append((head_img, cdesc, img_sfx, cneg))

        _img_studio_mode = (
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
        _img_transparent = bool(
            transparent_bg
            or _coerce_bool(params.get("transparent_bg"), False)
            or str(params.get("background") or "").strip().lower() == "transparent"
        )
        _img_is_cutout = bool(_coerce_bool(params.get("cutout"), False) or _img_studio_mode == "cutout")
        _img_has_annotated_ref = bool(str(params.get("annotated_ref_url") or "").strip())
        _img_skip_bible = bool(
            _coerce_bool(params.get("ignore_production_bible"), False)
            or edit_source
            or resolved_mask
            or bbox_constraint_block
            or point_tags
            or _img_transparent
            or _img_is_cutout
            or _img_has_annotated_ref
            or _img_studio_mode in _STUDIO_SKIP_BIBLE_MODES
            or re.search(r"<\s*(?:point|bbox)\b", img_prompt_body, re.IGNORECASE)
        )

        # Fallback dimension probe for unmasked studio edits lacking ratio/width/height metadata
        if (
            not explicit_ratio
            and not inferred_studio_src_ratio
            and _img_studio_mode != "outpaint"
            and not (edit_source or resolved_mask or isinstance(raw_bbox, dict) or point_tags)
            and (
                _img_transparent
                or _img_is_cutout
                or _img_has_annotated_ref
                or _img_studio_mode in _STUDIO_SKIP_BIBLE_MODES
            )
        ):
            probe_src_u = str(
                params.get("annotated_ref_url")
                or (raw_refs[0] if isinstance(raw_refs, list) and raw_refs else "")
                or params.get("reference_image_url")
                or params.get("image_url")
                or (slotted_ctx.raw_edge_image_urls[0] if slotted_ctx.raw_edge_image_urls else "")
                or prev_output.get("url")
                or ""
            ).strip()
            if probe_src_u:
                probe_bytes = await _load_media_bytes_for_processing(
                    probe_src_u,
                    db=db,
                    node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                )
                await release_readonly_tx(db)
                if probe_bytes:
                    probe_dims = await asyncio.to_thread(
                        _probe_image_dimensions_sync,
                        probe_bytes,
                    )
                    if probe_dims is not None:
                        probed_r = _closest_canonical_image_ratio(probe_dims[0], probe_dims[1])
                        if probed_r:
                            ratio = probed_r

        img_mandatory_tails: list[tuple[str, str]] = []
        if bbox_constraint_block:
            img_mandatory_tails.append(("\n\n", bbox_constraint_block))
        if point_tags and img_prov_name == "volcengine":
            missing_pts = [pt for pt in point_tags if pt not in img_prompt_body]
            if missing_pts:
                img_mandatory_tails.append(("\n", f"（定位点：{'、'.join(missing_pts)}）"))
        elif point_tags and edit_source:
            coords = [
                f"左起 {int(x) / 10:g}%，上起 {int(y) / 10:g}%"
                for tag in point_tags
                for x, y in re.findall(r"<point>(\d{1,3}) (\d{1,3})</point>", tag)
            ]
            if not coords:
                raise ValueError("无法识别局部修改点标，请重新标注。")
            img_mandatory_tails.append(("\n", f"参考图1定位点：{'、'.join(coords)}，请保留其余画面。"))
        if resolved_mask:
            if _img_studio_mode == "outpaint":
                inpaint_cn_instruction = (
                    "参考图1中央清晰区域为原画面，参考图2白色区域为需要向外自然延展补全的画幅区域，"
                    "黑色区域严格保持原图主体与细节不变，边缘透视、光影与画风无缝衔接。"
                )
            else:
                inpaint_cn_instruction = (
                    "参考图1为原画面，参考图2白色区域为唯一允许重绘修改的蒙版区域，"
                    "黑色区域严禁改动，保持原构图与光影一致"
                )
            if inpaint_cn_instruction not in img_prompt_body:
                img_mandatory_tails.append(("\n\n", inpaint_cn_instruction))

        img_bible_style = (
            str(production_bible.get("visual_style") or "").strip()
            if (production_bible and not _img_skip_bible)
            else ""
        )
        img_bible_neg = (
            str(production_bible.get("negative_constraints") or "").strip()
            if (production_bible and not _img_skip_bible)
            else ""
        )
        effective_prompt = _assemble_budgeted_media_prompt(
            body=img_prompt_body,
            max_chars=_image_vendor_prompt_max_chars(img_prov_name, model_id),
            upstream_context=(capped_upstream_text if (inject_upstream_text and capped_upstream_text) else ""),
            anchor_specs=anchor_specs_img,
            bible_style=img_bible_style,
            bible_neg=img_bible_neg,
            mandatory_tail_blocks=img_mandatory_tails,
        )

    _enforce_inline_payload_budget(
        [*ref_imgs, resolved_mask],
        limit_bytes=MAX_TOTAL_INLINE_BYTES_SEEDANCE,
    )
    img_size = str(params.get("size") or params.get("resolution") or "2K")
    layer_opts = (
        dict(params["layer_decomposition_options"])
        if isinstance(params.get("layer_decomposition_options"), dict)
        else None
    )
    raw_explicit_bg = str(params.get("background") or "").strip().lower()
    explicit_bg = raw_explicit_bg if raw_explicit_bg in ("auto", "opaque", "transparent") else ""
    is_sr50 = _is_seedream_5_0_model(model_id)
    is_sr55 = _is_seedream_5_5_model(model_id)
    if transparent_bg or explicit_bg == "transparent":
        effective_bg: Literal["auto", "transparent", "opaque"] = "transparent"
    elif explicit_bg in ("opaque", "auto"):
        effective_bg = (
            "opaque" if (is_sr50 and explicit_bg == "auto") else explicit_bg  # type: ignore[assignment]
        )
    else:
        if is_sr50:
            effective_bg = "opaque"
        elif is_sr55 and bool(ref_imgs):
            effective_bg = "opaque"
        else:
            effective_bg = "auto"

    raw_img_out_fmt = str(params.get("output_format") or "").strip().lower()
    if layer_decomp or effective_bg == "transparent":
        img_output_format: Literal["png", "jpeg"] = "png"
    elif raw_img_out_fmt in ("png", "jpeg"):
        img_output_format = raw_img_out_fmt  # type: ignore[assignment]
    elif raw_img_out_fmt == "jpg":
        img_output_format = "jpeg"
    else:
        img_output_format = "png"

    img_extra_params: dict[str, Any] = {}
    coerced_img_seed = _coerce_seed_int(params.get("seed"))
    if coerced_img_seed is not None:
        img_extra_params["seed"] = coerced_img_seed
    for allowed_key in (
        "optimize_prompt_options",
        "sequential_image_generation",
        "sequential_image_generation_options",
        "negative_prompt",
        "prompt_extend",
        "n",
        "image_count",
        "enable_sequential",
        "sequential_count",
    ):
        if params.get(allowed_key) is not None:
            img_extra_params[allowed_key] = params[allowed_key]
    raw_studio_act = (
        str(
            params.get("studio_action")
            or params.get("action")
            or params.get("studio_mode")
            or params.get("image_process_mode")
            or ""
        )
        .strip()
        .lower()
    )
    if raw_studio_act in ("inpaint", "outpaint", "relight", "upscale"):
        img_action = raw_studio_act
    elif layer_decomp:
        img_action = "layer_decomposition"
    elif resolved_mask or bbox_postprocess_pct is not None:
        img_action = "inpaint"
    elif transparent_bg or effective_bg == "transparent":
        img_action = "transparent_bg"
    elif ref_imgs:
        img_action = "image_edit"
    else:
        img_action = "image_gen"
    if edit_source and layer_decomp:
        raise ValueError("局部修改不支持图层拆分。")
    details = dict(
        category="image",
        provider=getattr(provider, "provider_name", None),
        model_id=model_id,
        action=img_action,
        input_summary=prompt or ("自动图层拆解" if layer_decomp else ""),
        input_payload={
            "prompt": effective_prompt,
            "refs": ref_imgs,
            "has_mask": bool(resolved_mask),
            **({"edit_source": edit_source} if edit_source else {}),
        },
        params={
            "size": img_size,
            "ratio": ratio,
            "output_format": img_output_format,
            "background": effective_bg,
            "watermark": watermark,
            "layer_decomposition": layer_decomp,
            **img_extra_params,
        },
    )
    request = ImageGenerationRequest(
        model_id=model_id,
        prompt=effective_prompt,
        reference_image_urls=ref_imgs,
        mask_image_url=resolved_mask,
        size=img_size,
        ratio=ratio,
        output_format=img_output_format,
        background=effective_bg,
        watermark=watermark,
        layer_decomposition=layer_decomp,
        layer_decomposition_options=layer_opts,
        params=img_extra_params,
    )
    return _ImagePlan(
        provider=provider,
        request=request,
        audit=details,
        bbox=bbox_postprocess_pct,
        base_url=inpaint_base_raw_url,
        original=inpaint_orig_bytes_cached,
        edit_source=edit_source,
        region_mask=region_mask,
        transparent_bg=transparent_bg,
        seed=coerced_img_seed,
    )


async def _prepare_layers(
    io: GenerationIO,
    inputs: GenerationInput,
    slotted_ctx: _SlottedUpstreamContext,
    explicit_refs: list[str],
    inline_budget: _InlinePayloadBudget | None,
) -> tuple[list[str], str]:
    db, node, storage = io.db, io.node, io.storage
    canvas_id, owner_user_id = node.canvas_id, inputs.owner_user_id
    prev_output, prompt = inputs.prev_output, inputs.prompt
    upstream_images = slotted_ctx.all_edge_images
    primary_layer_img: str | None = None
    if explicit_refs:
        primary_layer_img = explicit_refs[0]
    elif upstream_images:
        primary_layer_img = upstream_images[0]
    elif prev_output.get("url"):
        prev_layer_urls = await _resolve_ref_tokens_to_provider_urls(
            [str(prev_output["url"])],
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_ark_asset=False,
            allow_tos_uri=False,
            inline_budget=inline_budget,
        )
        primary_layer_img = prev_layer_urls[0] if prev_layer_urls else None

    if primary_layer_img:
        for imeta in slotted_ctx.upstream_image_meta:
            if imeta.get("url") == primary_layer_img:
                uw = _safe_num(imeta.get("width"), 0.0)
                uh = _safe_num(imeta.get("height"), 0.0)
                if uw > 0 and uh > 0:
                    upx = int(uw * uh)
                    if upx < 512 * 512 or upx > 6000 * 6000:
                        raise ValueError(
                            f"图层拆解输入图片像素总量（{int(uw)}×{int(uh)}={upx:,}）"
                            "超出允许范围 [512×512, 6000×6000]，请调整图片分辨率后重试"
                        )
                break

        if primary_layer_img.startswith("data:"):
            hdr_ld, _, b64_ld = primary_layer_img.partition(",")
            mime_ld = hdr_ld[5:].split(";", 1)[0].strip().lower() if hdr_ld.startswith("data:") else "image/png"
            try:
                raw_ld_bytes = await _b64decode_async(b64_ld)
            except Exception:
                raw_ld_bytes = b""
            if raw_ld_bytes:
                conv_b, conv_m, _ = await asyncio.to_thread(_prepare_layer_decomp_image_sync, raw_ld_bytes, mime_ld)
                primary_layer_img = f"data:{conv_m};base64," + await _b64encode_async(conv_b)
        elif primary_layer_img.startswith(("http://", "https://")):
            ld_ext = Path(primary_layer_img.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
            if ld_ext in _LAYER_DECOMP_UNSUPPORTED_IMAGE_EXTS:
                raw_ld_remote = await _load_media_bytes_for_processing(
                    primary_layer_img,
                    db=db,
                    node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                )
                if raw_ld_remote:
                    conv_b, conv_m, _ = await asyncio.to_thread(
                        _prepare_layer_decomp_image_sync,
                        raw_ld_remote,
                        f"image/{ld_ext.lstrip('.')}",
                    )
                    primary_layer_img = f"data:{conv_m};base64," + await _b64encode_async(conv_b)
    ref_imgs = [primary_layer_img] if primary_layer_img else []
    clean_lp = (prompt or "").strip()
    node_title_clean = (node.title or "").strip()
    is_auto_layer_prompt = (
        not clean_lp
        or clean_lp.lower() in _DEFAULT_AUTO_LAYER_PROMPTS
        or (
            bool(node_title_clean)
            and clean_lp == node_title_clean
            and ("拆层" in clean_lp or "图层拆解" in clean_lp or clean_lp.lower() in _DEFAULT_AUTO_LAYER_PROMPTS)
        )
        or clean_lp.endswith("· 图层拆解")
        or clean_lp.endswith("· 智能拆层")
    )
    effective_prompt = "" if is_auto_layer_prompt else clean_lp

    return ref_imgs, effective_prompt


async def _composite_inpaint(
    io: GenerationIO, inputs: GenerationInput, plan: _ImagePlan, res: MediaGenerationResult
) -> tuple[str | None, bytes | None, str]:
    db, node, storage = io.db, io.node, io.storage
    owner_user_id = inputs.owner_user_id
    resolved_mask = plan.request.mask_image_url
    effective_bg = plan.request.background
    transparent_bg = plan.transparent_bg
    bbox_postprocess_pct = plan.bbox
    inpaint_base_raw_url = plan.base_url
    inpaint_orig_bytes_cached = plan.original
    persist_url: str | None = res.media_url
    persist_bytes: bytes | None = res.media_bytes
    persist_mime: str = res.mime_type
    if (resolved_mask or bbox_postprocess_pct is not None) and inpaint_base_raw_url:
        orig_b = (
            inpaint_orig_bytes_cached
            if inpaint_orig_bytes_cached is not None
            else await _load_media_bytes_for_processing(
                inpaint_base_raw_url,
                db=db,
                node=node,
                storage=storage,
                requester_user_id=owner_user_id,
            )
        )
        gen_b = (
            res.media_bytes
            if res.media_bytes
            else await _load_media_bytes_for_processing(
                res.media_url,
                db=db,
                node=node,
                storage=storage,
                requester_user_id=owner_user_id,
            )
        )
        if plan.edit_source:
            from app.orchestration.image_evidence import apply_region

            if not (orig_b and gen_b and plan.region_mask):
                raise ValueError("局部合成缺少有效输入，未保存整图替代稿。")
            data, mime = await asyncio.to_thread(apply_region, orig_b, gen_b, plan.region_mask)
            return None, data, mime
        mask_b: bytes | None = None
        if resolved_mask:
            mask_b = await _load_media_bytes_for_processing(
                resolved_mask,
                db=db,
                node=node,
                storage=storage,
                requester_user_id=owner_user_id,
            )
        elif bbox_postprocess_pct is not None and gen_b:
            gen_dims = await asyncio.to_thread(_probe_image_dimensions_sync, gen_b)
            mw_pp, mh_pp = gen_dims if gen_dims is not None else (1024, 1024)
            bx0_p, by0_p, bx1_p, by1_p = bbox_postprocess_pct
            mask_b = await asyncio.to_thread(
                _synthesize_bbox_mask_bytes_sync,
                mw_pp,
                mh_pp,
                bx0_p,
                by0_p,
                bx1_p,
                by1_p,
            )
        if orig_b and gen_b and mask_b:
            comp = await asyncio.to_thread(
                _run_pillow_inpaint_composite,
                orig_b,
                gen_b,
                mask_b,
                transparent_bg=transparent_bg or effective_bg == "transparent",
            )
            if comp is not None:
                persist_url = None
                persist_bytes, persist_mime = comp

    return persist_url, persist_bytes, persist_mime


async def _record_revision(io: GenerationIO, plan: _ImagePlan, entry: dict, candidate: bytes | None) -> None:
    if not (plan.original and plan.edit_source):
        return
    from app.orchestration.image_evidence import compare_images

    evidence = {**plan.edit_source, "protected_outside": bool(plan.region_mask)}
    # Read only the freshly persisted object, never re-fetch a provider URL for comparison.
    with contextlib.suppress(Exception):
        if not candidate and (object_key := entry.get("object_key")):
            candidate = await io.storage.get_bytes(object_key, max_bytes=32 * 1024 * 1024)
        if candidate:
            evidence["difference"] = await asyncio.to_thread(compare_images, plan.original, candidate)
    entry["image_revision"] = evidence


async def _convert_image(
    io: GenerationIO,
    inputs: GenerationInput,
    plan: _ImagePlan,
    res: MediaGenerationResult,
    img_audit: AuditHandle,
) -> Candidate:
    pending_assets: list[Asset] = []
    model_id = plan.request.model_id
    db = io.db
    node = io.node
    storage = io.storage
    node_id = io.node.id
    owner_user_id = inputs.owner_user_id
    prompt = inputs.prompt
    next_ver = inputs.next_version
    watermark = inputs.watermark

    extra_layer_entries: list[dict[str, Any]] = []
    generated_provider_name = getattr(plan.provider, "provider_name", None)
    layer_decomp = plan.request.layer_decomposition
    ratio = plan.request.ratio
    img_size = plan.request.size
    transparent_bg = plan.transparent_bg
    coerced_img_seed = plan.seed
    img_meta = dict(res.metadata or {})
    img_usage = img_meta.get("usage") if isinstance(img_meta.get("usage"), dict) else None
    img_req_id = getattr(res, "vendor_request_id", None) or img_meta.get("request_id") or img_meta.get("id")
    img_vtid_pre = (
        getattr(res, "vendor_task_id", None)
        or img_meta.get("vendor_task_id")
        or img_meta.get("task_id")
        or img_meta.get("id")
    )
    sorted_layers_meta: list[dict[str, Any]] = []
    img_vtid = img_vtid_pre
    try:
        persist_url, persist_bytes, persist_mime = await _composite_inpaint(io, inputs, plan, res)
        if layer_decomp:
            from app.providers.volcengine.image import sort_seedream_layer_items

            raw_layers_meta = (
                img_meta.get("layers") if isinstance(img_meta.get("layers"), list) and img_meta.get("layers") else None
            )
            if raw_layers_meta:
                valid_layer_dicts = [
                    dict(item)
                    for item in raw_layers_meta
                    if isinstance(item, dict) and str(item.get("url") or "").strip()
                ]
                sorted_layers_meta = sort_seedream_layer_items(valid_layer_dicts)
                if sorted_layers_meta:
                    top_layer_url = str(sorted_layers_meta[0].get("url") or "").strip()
                    if top_layer_url and top_layer_url != (res.media_url or "").strip():
                        persist_url = top_layer_url
                        persist_bytes = None

        await release_readonly_tx(db)
        result_entry = await io.persist(
            db,
            node,
            storage,
            persist_url,
            persist_bytes,
            persist_mime,
            owner_user_id=owner_user_id,
            prompt=prompt,
            pending_assets=pending_assets,
        )
        await _record_revision(io, plan, result_entry, persist_bytes)
        result_entry["model_id"] = model_id
        result_entry["ratio"] = ratio
        result_entry["resolution"] = img_size
        result_entry["watermark"] = watermark
        if img_meta.get("seed") is not None:
            meta_img_seed = _coerce_seed_int(img_meta["seed"])
            result_entry["seed"] = meta_img_seed if meta_img_seed is not None else img_meta["seed"]
        elif coerced_img_seed is not None:
            result_entry["seed"] = coerced_img_seed
        img_vtid = (
            img_meta.get("vendor_task_id")
            or img_meta.get("task_id")
            or img_meta.get("id")
            or getattr(res, "vendor_task_id", None)
        )
        if img_vtid:
            result_entry["vendor_task_id"] = str(img_vtid)

        if layer_decomp:

            def _safe_layer_z(raw_z: Any, default_z: int) -> int:
                if raw_z is None or isinstance(raw_z, bool):
                    return default_z
                try:
                    return int(raw_z)
                except (TypeError, ValueError):
                    return default_z

            if not sorted_layers_meta:
                sorted_layers_meta.append({"url": result_entry.get("url") or res.media_url, "z_index": 0})
                for extra_idx, extra_u in enumerate(res.extra_media_urls, start=1):
                    if extra_u:
                        sorted_layers_meta.append({"url": extra_u, "z_index": extra_idx})

            layers_manifest: list[dict[str, Any]] = []
            if sorted_layers_meta:
                base_layer = sorted_layers_meta[0]
                base_z = _safe_layer_z(base_layer.get("z_index"), 0)
                if base_layer.get("z_index") is not None and not isinstance(base_layer.get("z_index"), bool):
                    result_entry["z_index"] = base_z
                if str(base_layer.get("name") or "").strip():
                    result_entry["layer_name"] = str(base_layer["name"]).strip()
                if str(base_layer.get("description") or "").strip():
                    result_entry["layer_description"] = str(base_layer["description"]).strip()
                if base_layer.get("bounding_box") is not None:
                    result_entry["bounding_box"] = base_layer["bounding_box"]
                if base_layer.get("text_recognition") is not None:
                    result_entry["text_recognition"] = base_layer["text_recognition"]
                layers_manifest.append(
                    {
                        "z_index": base_z,
                        "url": result_entry.get("url") or base_layer.get("url"),
                        "name": str(base_layer.get("name") or "").strip() or None,
                        "description": str(base_layer.get("description") or "").strip() or None,
                        "bounding_box": base_layer.get("bounding_box"),
                        "text_recognition": base_layer.get("text_recognition"),
                        "size": base_layer.get("size"),
                    }
                )

            layer_mime = res.mime_type if res.mime_type in ("image/png", "image/jpeg") else "image/png"
            layer_ext = ".jpg" if layer_mime == "image/jpeg" else ".png"

            spawned_layers = sorted_layers_meta[1 : 1 + MAX_SPAWNED_LAYER_NODES]
            overflow_layers = sorted_layers_meta[1 + MAX_SPAWNED_LAYER_NODES :]

            for l_idx, layer_item in enumerate(spawned_layers, start=1):
                extra_u = str(layer_item.get("url") or "").strip()
                l_z_index = _safe_layer_z(layer_item.get("z_index"), l_idx)
                l_name = str(layer_item.get("name") or "").strip()
                l_desc = str(layer_item.get("description") or "").strip()
                l_bbox = layer_item.get("bounding_box")
                l_ocr = layer_item.get("text_recognition")
                l_size = layer_item.get("size")
                persisted_layer_url = extra_u

                if extra_u:
                    extra_bytes = await _load_media_bytes_for_processing(
                        extra_u,
                        db=db,
                        node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    await release_readonly_tx(db)
                    extra_dims = await asyncio.to_thread(_probe_image_dimensions_sync, extra_bytes)
                    l_entry = await io.persist(
                        db,
                        node,
                        storage,
                        None if extra_bytes else extra_u,
                        extra_bytes,
                        layer_mime,
                        owner_user_id=owner_user_id,
                        prompt=f"{prompt} ({l_name or f'图层 #{l_idx}'})".strip(),
                        pending_assets=pending_assets,
                    )
                    l_entry["mime_type"] = layer_mime
                    l_entry["model_id"] = (
                        f"{generated_provider_name}:{model_id}"
                        if (generated_provider_name and ":" not in str(model_id))
                        else model_id
                    )
                    if generated_provider_name:
                        l_entry["generation_provider"] = str(generated_provider_name)
                    l_entry["ratio"] = ratio
                    l_entry["resolution"] = img_size
                    l_entry["watermark"] = watermark
                    l_entry["z_index"] = l_z_index
                    if l_name:
                        l_entry["layer_name"] = l_name
                    if l_desc:
                        l_entry["layer_description"] = l_desc
                    if l_bbox is not None:
                        l_entry["bounding_box"] = l_bbox
                    if l_ocr is not None:
                        l_entry["text_recognition"] = l_ocr
                    if extra_dims is not None:
                        l_entry["width"], l_entry["height"] = extra_dims
                    extra_layer_entries.append(l_entry)
                    persisted_layer_url = str(l_entry.get("url") or extra_u)

                layers_manifest.append(
                    {
                        "z_index": l_z_index,
                        "url": persisted_layer_url,
                        "name": l_name or None,
                        "description": l_desc or None,
                        "bounding_box": l_bbox,
                        "text_recognition": l_ocr,
                        "size": l_size,
                    }
                )

            if overflow_layers:
                # Mirror overflow layers (> MAX_SPAWNED_LAYER_NODES) concurrently via pure
                # storage I/O (no DB session touches) so `layers_manifest` URLs never expire
                # in 24h while preserving exact layer ordering.
                ov_sem = asyncio.Semaphore(6)
                ov_canvas_id = node.canvas_id
                ov_node_id = node.id
                ov_category = f"canvas/{ov_canvas_id}/layers"

                async def _mirror_overflow_layer(ov_idx: int, ov_item: dict[str, Any]) -> dict[str, Any] | None:
                    extra_u = str(ov_item.get("url") or "").strip()
                    l_z_index = _safe_layer_z(ov_item.get("z_index"), ov_idx)
                    l_name = str(ov_item.get("name") or "").strip()
                    l_desc = str(ov_item.get("description") or "").strip()
                    l_bbox = ov_item.get("bounding_box")
                    l_ocr = ov_item.get("text_recognition")
                    l_size = ov_item.get("size")
                    persisted_layer_url = ""

                    if extra_u:
                        async with ov_sem:
                            try:
                                if extra_u.startswith("data:"):
                                    ov_bytes, ov_mime = await decode_generated_data_uri(extra_u, layer_mime, "image")
                                    ov_ext = ".jpg" if ov_mime == "image/jpeg" else ".png"
                                    ov_key = storage.build_object_key(
                                        category=ov_category,
                                        filename=f"{ov_node_id}_layer_{ov_idx}{ov_ext}",
                                        content_type=ov_mime,
                                    )
                                    ov_stored = await upload_media_bytes(
                                        storage,
                                        ov_bytes,
                                        object_key=ov_key,
                                        content_type=ov_mime,
                                    )
                                    persisted_layer_url = ov_stored.public_url
                                elif is_internal_storage_url(extra_u, storage=storage):
                                    persisted_layer_url = extra_u
                                elif extra_u.startswith(("http://", "https://")):
                                    ov_stored = await storage.mirror_from_url(
                                        extra_u,
                                        category=ov_category,
                                        filename=f"{ov_node_id}_layer_{ov_idx}{layer_ext}",
                                        fallback_content_type=layer_mime,
                                    )
                                    persisted_layer_url = ov_stored.public_url
                            except Exception as ov_exc:
                                logger.warning(
                                    "Failed mirroring overflow layer #%d for node %s: %s",
                                    ov_idx,
                                    node_id,
                                    ov_exc,
                                )

                    # Keep the valid layers. A failed mirror must not put its source URL back into the manifest.
                    if not persisted_layer_url:
                        return None
                    return {
                        "z_index": l_z_index,
                        "url": persisted_layer_url,
                        "name": l_name or None,
                        "description": l_desc or None,
                        "bounding_box": l_bbox,
                        "text_recognition": l_ocr,
                        "size": l_size,
                    }

                overflow_manifest_entries = await asyncio.gather(
                    *(
                        _mirror_overflow_layer(ov_idx, ov_item)
                        for ov_idx, ov_item in enumerate(overflow_layers, start=MAX_SPAWNED_LAYER_NODES + 1)
                    )
                )
                layers_manifest.extend(entry for entry in overflow_manifest_entries if entry is not None)

            if layers_manifest:
                result_entry["layers_manifest"] = layers_manifest
        else:
            raw_extra_img_urls = [str(u).strip() for u in list(res.extra_media_urls or []) if str(u or "").strip()]
            if not raw_extra_img_urls and isinstance(img_meta.get("extra_image_urls"), list):
                raw_extra_img_urls = [str(u).strip() for u in img_meta["extra_image_urls"] if str(u or "").strip()]
            mirrored_extra_urls: list[str] = []
            for l_idx, extra_u in enumerate(raw_extra_img_urls[:8], start=1):
                extra_bytes = await _load_media_bytes_for_processing(
                    extra_u,
                    db=db,
                    node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                )
                await release_readonly_tx(db)
                extra_mime = res.mime_type
                if plan.edit_source and plan.region_mask:
                    from app.orchestration.image_evidence import apply_region

                    if not (plan.original and extra_bytes):
                        raise ValueError("附加图片缺少有效输入，未保存未保护的替代稿。")
                    extra_bytes, extra_mime = await asyncio.to_thread(
                        apply_region, plan.original, extra_bytes, plan.region_mask
                    )
                extra_dims = await asyncio.to_thread(_probe_image_dimensions_sync, extra_bytes)
                l_entry = await io.persist(
                    db,
                    node,
                    storage,
                    None if extra_bytes else extra_u,
                    extra_bytes,
                    extra_mime,
                    owner_user_id=owner_user_id,
                    prompt=f"{prompt} (分镜 #{l_idx})",
                    pending_assets=pending_assets,
                )
                await _record_revision(io, plan, l_entry, extra_bytes)
                l_entry["model_id"] = (
                    f"{generated_provider_name}:{model_id}"
                    if (generated_provider_name and ":" not in str(model_id))
                    else model_id
                )
                if generated_provider_name:
                    l_entry["generation_provider"] = str(generated_provider_name)
                l_entry["ratio"] = ratio
                l_entry["resolution"] = img_size
                l_entry["watermark"] = watermark
                if extra_dims is not None:
                    l_entry["width"], l_entry["height"] = extra_dims
                extra_layer_entries.append(l_entry)
                if l_entry.get("url"):
                    mirrored_extra_urls.append(str(l_entry["url"]))
            if mirrored_extra_urls:
                result_entry["extra_image_urls"] = mirrored_extra_urls
        extra_cnt_for_audit = len(
            list(getattr(res, "extra_media_urls", None) or [])
            or (img_meta["extra_image_urls"] if isinstance(img_meta.get("extra_image_urls"), list) else [])
        )
        img_media_cnt = (
            max(1, len(sorted_layers_meta)) if (layer_decomp and sorted_layers_meta) else (1 + extra_cnt_for_audit)
        )
        await img_audit.finish(
            status="success",
            usage=img_usage,
            vendor_task_id=str(img_vtid) if img_vtid else None,
            vendor_request_id=str(img_req_id) if img_req_id else None,
            media_count=img_media_cnt,
            output_summary=result_entry.get("url") or (prompt or "image")[:120],
            output_payload={
                "url": result_entry.get("url"),
                "thumbnail_url": result_entry.get("thumbnail_url"),
                "extra_count": len(extra_layer_entries),
            },
        )
    except BaseException as post_exc:
        is_cancel = isinstance(post_exc, (ExecutionCancelledError, asyncio.CancelledError))
        img_media_cnt_err = (
            max(1, len(sorted_layers_meta))
            if (layer_decomp and sorted_layers_meta)
            else (1 + len(list(getattr(res, "extra_media_urls", None) or [])))
        )
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await img_audit.finish(
                status="cancelled" if is_cancel else "failed",
                usage=img_usage,
                vendor_task_id=str(img_vtid or img_vtid_pre) if (img_vtid or img_vtid_pre) else None,
                vendor_request_id=str(img_req_id) if img_req_id else None,
                media_count=img_media_cnt_err,
                error=post_exc,
            )
        raise
    summary = f"图像 v{next_ver}: {(prompt or '自动图层拆解')[:80]}"

    return Candidate(
        entry=result_entry,
        summary=summary,
        provider_name=generated_provider_name,
        pending_assets=pending_assets,
        image=ImageOutput(extra_layer_entries, ratio, transparent_bg),
    )
