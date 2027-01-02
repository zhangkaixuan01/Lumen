"""Authorize, label and encode the upstream media consumed by a generation."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import AliasRegistry
from app.agents.character_cards import _is_video_url_or_same_as_video, normalize_ark_asset_id
from app.agents.ops.edge_rules import normalize_edge_slot
from app.agents.perception import (
    MAX_MEDIA_INLINE_BYTES,
    _extract_storage_object_key,
    _is_local_object_key_authorized,
    _is_local_storage_backed,
    _is_public_http_url,
    load_node_media,
)
from app.core import config as core_config
from app.core.database import release_readonly_tx
from app.models.canvas import CanvasEdge, CanvasNode
from app.orchestration.generation_rules import (
    _CANONICAL_IMAGE_RATIO_SET,
    _closest_canonical_image_ratio,
    _coerce_bool,
    _InlinePayloadBudget,
    _is_processed_thumbnail_url,
    _safe_num,
    sort_incoming_edges_deterministically,
)
from app.orchestration.input_references import _is_derived_provenance_edge
from app.orchestration.upstream_text import _has_valid_media_caption, context_line
from app.orchestration.video_pricing import VideoQuoteChangedError, reference_video_context
from app.providers.volcengine.audio import is_seed_audio_1_5_model
from app.storage import StorageProvider
from app.storage.auth import is_internal_storage_url, normalize_storage_object_key

logger = logging.getLogger(__name__)


async def _encode_url_for_cloud_provider(
    url: str,
    *,
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
    allow_base64: bool = True,
    allow_ark_asset: bool = False,
    allow_tos_uri: bool = False,
    max_inline_bytes: int | None = None,
    raise_on_too_large: bool = False,
    inline_budget: _InlinePayloadBudget | None = None,
) -> str | None:
    """Convert local `/static/storage/...` (including public-IP hosts) into `data:<mime>;base64,...`."""
    s = (url or "").strip()
    if not s:
        return None
    if s.startswith("asset://"):
        return s if allow_ark_asset else None
    if s.startswith("tos://"):
        if not allow_tos_uri:
            raise ValueError(
                "tos:// 私有桶链接仅支持 Seed Audio 1.5 的参考视频 (video_url) 与自定义字幕 (custom_subtitle)，"
                "Seedream / Seedance 及其他音频/图片槽位请使用公网 HTTP(S) 链接或本地上传"
            )
        own_bucket = str(getattr(storage, "bucket", "") or "").strip()
        if own_bucket and s.startswith(f"tos://{own_bucket}/"):
            tos_rel = normalize_storage_object_key(s[len(f"tos://{own_bucket}/") :])
            if not tos_rel or not await _is_local_object_key_authorized(
                tos_rel,
                node=node,
                db=db,
                requester_user_id=requester_user_id,
            ):
                await release_readonly_tx(db)
                return None
            await release_readonly_tx(db)
        return s
    if s.startswith(("speaker://", "file://")):
        return s
    if s.startswith("data:"):
        if not allow_base64:
            return None
        if inline_budget is not None:
            inline_budget.consume_data_uri(s)
        return s

    obj_key = _extract_storage_object_key({}, s, storage)
    is_local_backed = _is_local_storage_backed({}, s, storage)
    is_internal = is_local_backed or is_internal_storage_url(s, storage=storage) or bool(obj_key)
    preauth_keys: set[str] | None = None
    if is_internal:
        # 1. Strict cross-tenant ownership authorization on BOTH `allow_base64=True` and `False`.
        norm_key = normalize_storage_object_key(obj_key) if obj_key else None
        if not norm_key or not await _is_local_object_key_authorized(
            norm_key,
            node=node,
            db=db,
            requester_user_id=requester_user_id,
        ):
            await release_readonly_tx(db)
            return None
        await release_readonly_tx(db)
        preauth_keys = {norm_key}

        # 2. Choose delivery mode for the authorized internal object.
        if is_local_backed:
            if not allow_base64:
                return None
        else:
            is_private_bucket = bool(getattr(core_config.get_settings(), "storage_private_bucket", False))
            if not is_private_bucket and _is_public_http_url(s):
                return s
            if is_private_bucket:
                if allow_tos_uri and getattr(storage, "name", "") == "tos" and getattr(storage, "bucket", ""):
                    return f"tos://{storage.bucket}/{norm_key}"
                presign_fn = getattr(storage, "create_presigned_get", None)
                if callable(presign_fn):
                    try:
                        signed = await presign_fn(norm_key, expires_seconds=1800)
                    except Exception as presign_exc:
                        logger.warning(
                            "Failed to create presigned GET URL for %s: %s",
                            norm_key,
                            presign_exc,
                        )
                        signed = None
                    if isinstance(signed, str):
                        clean_signed = signed.strip()
                        if clean_signed and _is_public_http_url(clean_signed):
                            return clean_signed
                if not allow_base64:
                    return None
            else:
                if not allow_base64:
                    return None
    else:
        if _is_public_http_url(s):
            return s
        if not allow_base64:
            return None
        await release_readonly_tx(db)

    eff_max_bytes = max_inline_bytes if max_inline_bytes is not None else MAX_MEDIA_INLINE_BYTES
    media = await load_node_media(
        node,
        storage,
        target_url=s,
        max_inline_bytes=eff_max_bytes,
        db=None if preauth_keys is not None else db,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauth_keys,
    )
    if media and media.data:
        to_uri_async = getattr(media, "to_data_uri_async", None)
        data_uri = await to_uri_async() if callable(to_uri_async) else media.to_data_uri()
        if inline_budget is not None:
            inline_budget.consume_data_uri(data_uri)
        return data_uri
    if raise_on_too_large and media is not None and media.data is None and media.size > eff_max_bytes:
        limit_mb = max(1, eff_max_bytes // (1024 * 1024))
        actual_mb = round(media.size / (1024 * 1024), 1)
        is_img_too_big = (media.mime_type or "").startswith("image/")
        media_cn = "图片" if is_img_too_big else "视频" if (media.mime_type or "").startswith("video/") else "音频"
        raise ValueError(
            f"{media_cn}文件体积（{actual_mb} MB）超出内联上传上限（{limit_mb} MB），"
            f"请压缩{media_cn}文件，或请管理员配置对象存储后重新上传"
        )
    return None


async def _resolve_ref_tokens_with_labels(
    raw_items: list[Any],
    *,
    db: AsyncSession,
    canvas_id: str,
    context_node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
    allow_base64: bool = True,
    allow_ark_asset: bool = False,
    allow_tos_uri: bool | None = None,
    max_inline_bytes: int | None = None,
    raise_on_too_large: bool = False,
    disallowed_base64_error: str | None = None,
    inline_budget: _InlinePayloadBudget | None = None,
) -> list[tuple[str, str | None]]:
    """Resolve URLs, `data:` URIs, `asset://`, or node refs into `(cloud_url, matched_node_title)` pairs."""
    if not raw_items:
        return []
    eff_allow_tos = (
        allow_tos_uri
        if allow_tos_uri is not None
        else (
            context_node.node_type == "audio"
            and is_seed_audio_1_5_model(str((context_node.config or {}).get("model") or ""))
        )
    )
    canvas_nodes: list[CanvasNode] | None = None
    alias_reg: AliasRegistry | None = None
    resolved: list[tuple[str, str | None]] = []
    seen_urls: set[str] = set()
    for raw in raw_items:
        tok = str(raw or "").strip()
        if not tok:
            continue
        if tok.startswith("asset-"):
            norm_ark = normalize_ark_asset_id(tok)
            if norm_ark:
                if allow_ark_asset and norm_ark not in seen_urls:
                    seen_urls.add(norm_ark)
                    resolved.append((norm_ark, None))
                continue
        if tok.startswith(
            (
                "data:",
                "http://",
                "https://",
                "/static/",
                "tos://",
                "speaker://",
                "file://",
                "asset://",
            )
        ):
            enc = await _encode_url_for_cloud_provider(
                tok,
                db=db,
                node=context_node,
                storage=storage,
                requester_user_id=requester_user_id,
                allow_base64=allow_base64,
                allow_ark_asset=allow_ark_asset,
                allow_tos_uri=eff_allow_tos,
                max_inline_bytes=max_inline_bytes,
                raise_on_too_large=raise_on_too_large,
                inline_budget=inline_budget,
            )
            if enc:
                if enc not in seen_urls:
                    seen_urls.add(enc)
                    resolved.append((enc, None))
            elif not allow_base64 and disallowed_base64_error and not tok.startswith("asset://"):
                raise ValueError(disallowed_base64_error)
            continue
        if canvas_nodes is None:
            canvas_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == canvas_id)
                        .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                    )
                ).all()
            )
            alias_reg = AliasRegistry(canvas_nodes)
        clean_tok = tok.lstrip("@").strip("[]「」【】").strip()
        resolved_nid = alias_reg.resolve(clean_tok) if alias_reg is not None else None
        matched: CanvasNode | None = None
        if resolved_nid:
            matched = next((cn for cn in canvas_nodes if cn.id == resolved_nid), None)
        if matched is None:
            matched = next((cn for cn in canvas_nodes if cn.id == clean_tok), None)
        if matched is None and clean_tok:
            titled_nodes = sorted(
                [cn for cn in canvas_nodes if (cn.title or "").strip()],
                key=lambda cn: (
                    len((cn.title or "").strip()),
                    (cn.updated_at or cn.created_at or datetime.min.replace(tzinfo=UTC)),
                ),
                reverse=True,
            )
            matched = next(
                (
                    cn
                    for cn in titled_nodes
                    if (cn.title or "").strip() == clean_tok or (cn.title or "").strip().lower() == clean_tok.lower()
                ),
                None,
            )
            if matched is None:
                for cn in titled_nodes:
                    t_str = (cn.title or "").strip()
                    if re.search(rf"(?:^|@){re.escape(t_str)}(?![0-9a-zA-Z_])", tok):
                        matched = cn
                        break
        if matched is not None:
            m_url = str((matched.output or {}).get("url") or "").strip()
            if m_url:
                enc = await _encode_url_for_cloud_provider(
                    m_url,
                    db=db,
                    node=matched,
                    storage=storage,
                    requester_user_id=requester_user_id,
                    allow_base64=allow_base64,
                    allow_ark_asset=allow_ark_asset,
                    allow_tos_uri=eff_allow_tos,
                    max_inline_bytes=max_inline_bytes,
                    raise_on_too_large=raise_on_too_large,
                    inline_budget=inline_budget,
                )
                if enc:
                    if enc not in seen_urls:
                        seen_urls.add(enc)
                        resolved.append((enc, (matched.title or "").strip() or None))
                elif not allow_base64 and disallowed_base64_error and not m_url.startswith("asset://"):
                    raise ValueError(disallowed_base64_error)
    return resolved


async def _resolve_ref_tokens_to_provider_urls(
    raw_items: list[Any],
    *,
    db: AsyncSession,
    canvas_id: str,
    context_node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
    allow_base64: bool = True,
    allow_ark_asset: bool = False,
    allow_tos_uri: bool | None = None,
    max_inline_bytes: int | None = None,
    raise_on_too_large: bool = False,
    disallowed_base64_error: str | None = None,
    inline_budget: _InlinePayloadBudget | None = None,
) -> list[str]:
    """Resolve URLs, `data:` URIs, `asset://`, or node ID / `@title` / `[title]` refs into cloud-consumable URLs."""
    pairs = await _resolve_ref_tokens_with_labels(
        raw_items,
        db=db,
        canvas_id=canvas_id,
        context_node=context_node,
        storage=storage,
        requester_user_id=requester_user_id,
        allow_base64=allow_base64,
        allow_ark_asset=allow_ark_asset,
        allow_tos_uri=allow_tos_uri,
        max_inline_bytes=max_inline_bytes,
        raise_on_too_large=raise_on_too_large,
        disallowed_base64_error=disallowed_base64_error,
        inline_budget=inline_budget,
    )
    return [u for u, _ in pairs]


async def fetch_upstream_nodes(db: AsyncSession, canvas_id: str, target_node_id: str) -> list[CanvasNode]:
    """Return upstream CanvasNode records strictly belonging to `canvas_id` in canonical deterministic order."""
    edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(
                    CanvasEdge.canvas_id == canvas_id,
                    CanvasEdge.target_node_id == target_node_id,
                )
                .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
            )
        ).all()
    )
    edges = [e for e in edges if not _is_derived_provenance_edge(e)]
    if not edges:
        return []
    src_ids = list(dict.fromkeys(e.source_node_id for e in edges))
    rows = list(
        (
            await db.scalars(
                select(CanvasNode).where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(src_ids),
                )
            )
        ).all()
    )
    by_id = {n.id: n for n in rows}
    sorted_edges = sort_incoming_edges_deterministically(edges, by_id)
    ordered_src_ids = list(dict.fromkeys(e.source_node_id for e in sorted_edges))
    return [by_id[sid] for sid in ordered_src_ids if sid in by_id]


def _is_uploaded_media_node(nd: CanvasNode) -> bool:
    """Return True iff `nd` represents an uploaded or extracted-frame media asset rather than native AI generation."""
    out = dict(nd.output or {})
    cfg = dict(nd.config or {})
    cfg_params = dict(cfg.get("params") or {}) if isinstance(cfg.get("params"), dict) else {}
    active_ver = out.get("active_version")
    active_ver_entry: dict[str, Any] = {}
    if isinstance(out.get("versions"), list) and active_ver is not None:
        for v_it in out["versions"]:
            if isinstance(v_it, dict) and v_it.get("version") == active_ver:
                active_ver_entry = v_it
                break
    gen_prov = str(active_ver_entry.get("generation_provider") or out.get("generation_provider") or "").strip()
    vtid = str(active_ver_entry.get("vendor_task_id") or out.get("vendor_task_id") or "").strip()
    out_src = str(active_ver_entry.get("source") or out.get("source") or "").strip().lower()
    if out_src == "generated" or gen_prov or vtid:
        return False
    cfg_src = str(cfg.get("source") or cfg_params.get("source") or "").strip().lower()
    if (
        _coerce_bool(cfg_params.get("is_uploaded"), False)
        or _coerce_bool(cfg.get("is_uploaded"), False)
        or _coerce_bool(out.get("is_uploaded"), False)
        or _coerce_bool(active_ver_entry.get("is_uploaded"), False)
        or out_src in ("upload", "uploaded", "video_frame", "extracted_frame")
        or cfg_src in ("upload", "uploaded", "video_frame", "extracted_frame")
    ):
        return True
    raw_cfg_prompt = str(cfg.get("prompt") or "").strip()
    return bool(
        nd.status == "done"
        and str(out.get("url") or "").strip()
        and not str(active_ver_entry.get("model_id") or out.get("model_id") or "").strip()
        and raw_cfg_prompt.startswith(("本地上传", "上传素材", "粘贴上传", "Uploaded", "uploaded:"))
    )


@dataclass
class _SlottedUpstreamContext:
    upstream_text: str = ""
    upstream_media_captions: str = ""
    slot_first_frame: str | None = None
    slot_last_frame: str | None = None
    slotted_ref_images: list[str] = field(default_factory=list)
    unslotted_edge_images: list[str] = field(default_factory=list)
    manual_unslotted_edge_images: list[str] = field(default_factory=list)
    all_edge_images: list[str] = field(default_factory=list)
    raw_edge_image_urls: list[str] = field(default_factory=list)
    edge_image_entries: list[tuple[str, str]] = field(default_factory=list)
    edge_video_entries: list[tuple[str, str]] = field(default_factory=list)
    edge_audio_entries: list[tuple[str, str]] = field(default_factory=list)
    upstream_videos: list[str] = field(default_factory=list)
    raw_upstream_video_urls: list[str] = field(default_factory=list)
    dropped_local_video_urls: list[str] = field(default_factory=list)
    dropped_media_refs: list[tuple[str, str, str]] = field(default_factory=list)
    upstream_audios: list[str] = field(default_factory=list)
    upstream_node_titles: list[str] = field(default_factory=list)
    upstream_video_meta: list[dict[str, Any]] = field(default_factory=list)
    upstream_audio_meta: list[dict[str, Any]] = field(default_factory=list)
    upstream_image_meta: list[dict[str, Any]] = field(default_factory=list)
    upstream_video_nodes: list[CanvasNode] = field(default_factory=list)
    upstream_audio_nodes: list[CanvasNode] = field(default_factory=list)
    has_slot_audio_drive: bool = False
    has_slot_video_ref: bool = False
    max_audio_drive_duration_sec: float = 0.0


async def _collect_slotted_upstream_context(
    db: AsyncSession,
    canvas_id: str,
    target_node_id: str,
    *,
    storage: StorageProvider,
    requester_user_id: str | None = None,
    allow_video_base64: bool = True,
    allow_ark_asset: bool = False,
    allow_video_tos_uri: bool = False,
    audio_max_inline_bytes: int | None = None,
    raise_on_audio_too_large: bool = False,
    image_max_inline_bytes: int | None = None,
    raise_on_image_too_large: bool = False,
    inline_budget: _InlinePayloadBudget | None = None,
    skip_av_encoding: bool = False,
    expected_video_quote: dict[str, Any] | None = None,
) -> _SlottedUpstreamContext:
    """Gather upstream text, media captions, and slot-partitioned media refs in deterministic order."""
    ctx = _SlottedUpstreamContext()
    raw_edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(
                    CanvasEdge.canvas_id == canvas_id,
                    CanvasEdge.target_node_id == target_node_id,
                )
                .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
            )
        ).all()
    )
    raw_edges = [e for e in raw_edges if not _is_derived_provenance_edge(e)]
    if not raw_edges:
        if expected_video_quote:
            raise VideoQuoteChangedError("视频参考素材已发生变化，请核对后重试")
        return ctx

    src_ids = list(dict.fromkeys(e.source_node_id for e in raw_edges))
    rows = list(
        (
            await db.scalars(
                select(CanvasNode).where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(src_ids),
                )
            )
        ).all()
    )
    by_id = {n.id: n for n in rows}
    if expected_video_quote is not None:
        # Compare the rows that will actually be encoded, not a second SQL
        # probe that could race another source version switch.
        live = reference_video_context(
            (target_node_id, src.id, edge.edge_meta, (src.output or {}).get("duration"), src.node_type)
            for edge in raw_edges
            if (src := by_id.get(edge.source_node_id)) and src.node_type in ("video", "audio")
        )
        if live.get(target_node_id, {}) != expected_video_quote:
            raise VideoQuoteChangedError("视频参考素材已发生变化，请核对后重试")
    edges = sort_incoming_edges_deterministically(raw_edges, by_id)
    await release_readonly_tx(db)

    texts: list[str] = []
    media_captions: list[str] = []
    seen_text_nids: set[str] = set()
    encoded_main_cache: dict[str, str | None] = {}
    encoded_frame_cache: dict[str, str | None] = {}

    for e in edges:
        sn = by_id.get(e.source_node_id)
        if sn is None:
            continue
        out = dict(sn.output or {})
        norm_slot, _ = normalize_edge_slot((e.edge_meta or {}).get("slot"))
        raw_slot = norm_slot or ""
        sn_title = (sn.title or "").strip()
        if sn_title and sn_title not in ctx.upstream_node_titles:
            ctx.upstream_node_titles.append(sn_title)

        if sn.id not in seen_text_nids:
            seen_text_nids.add(sn.id)
            if line := context_line(sn):
                (texts if sn.node_type == "text" else media_captions).append(line)

        if sn.node_type == "video" and raw_slot in ("first_frame", "last_frame"):
            # Portrait 30-day trust fingerprint hygiene: NEVER fall back to TOS/OSS processed thumbnails
            # or raw video URLs (`.mp4`/`.mov`/same as video `url`)!
            raw_vid_u = str(out.get("url") or "").strip()
            cand_lf = str(out.get("last_frame_url") or "").strip()
            cand_thumb = str(out.get("thumbnail_url") or "").strip()
            if (
                cand_lf
                and not _is_processed_thumbnail_url(cand_lf)
                and not _is_video_url_or_same_as_video(cand_lf, raw_vid_u)
            ):
                lf_raw = cand_lf
            elif (
                cand_thumb
                and not _is_processed_thumbnail_url(cand_thumb)
                and not _is_video_url_or_same_as_video(cand_thumb, raw_vid_u)
            ):
                lf_raw = cand_thumb
            else:
                lf_raw = ""
            if lf_raw:
                if sn.id not in encoded_frame_cache:
                    encoded_frame_cache[sn.id] = await _encode_url_for_cloud_provider(
                        lf_raw,
                        db=db,
                        node=sn,
                        storage=storage,
                        requester_user_id=requester_user_id,
                        allow_ark_asset=False,
                        inline_budget=inline_budget,
                    )
                enc_lf = encoded_frame_cache[sn.id]
                if enc_lf:
                    if raw_slot == "first_frame" and ctx.slot_first_frame is None:
                        ctx.slot_first_frame = enc_lf
                    elif raw_slot == "last_frame" and ctx.slot_last_frame is None:
                        ctx.slot_last_frame = enc_lf
                    if enc_lf not in ctx.all_edge_images:
                        ctx.all_edge_images.append(enc_lf)
                    ctx.edge_image_entries.append((sn_title or "参考视频", enc_lf))
                    continue
                if not lf_raw.startswith("asset://"):
                    ctx.dropped_media_refs.append((sn_title or "参考视频尾帧", "image", lf_raw))
            else:
                if raw_vid_u or cand_lf or cand_thumb:
                    ctx.dropped_media_refs.append(
                        (
                            f"{sn_title or '参考视频'}（缺少原生未裁剪静态图片尾帧 last_frame_url，"
                            "不可将视频文件作为首尾帧 image_url；"
                            '请先使用 extract_video_frame 抽帧或改用 extend_video(mode="native")）',
                            "image",
                            cand_lf or cand_thumb or raw_vid_u,
                        )
                    )
            continue

        url = out.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        if sn.node_type == "video":
            if url not in ctx.raw_upstream_video_urls:
                ctx.raw_upstream_video_urls.append(url)
            if sn not in ctx.upstream_video_nodes:
                ctx.upstream_video_nodes.append(sn)
            if raw_slot == "video_ref":
                ctx.has_slot_video_ref = True
            if skip_av_encoding:
                continue
        elif sn.node_type == "audio":
            if sn not in ctx.upstream_audio_nodes:
                ctx.upstream_audio_nodes.append(sn)
            if skip_av_encoding:
                continue
        if sn.id not in encoded_main_cache:
            if sn.node_type == "video":
                encoded_main_cache[sn.id] = await _encode_url_for_cloud_provider(
                    url,
                    db=db,
                    node=sn,
                    storage=storage,
                    requester_user_id=requester_user_id,
                    allow_base64=allow_video_base64,
                    allow_ark_asset=allow_ark_asset,
                    allow_tos_uri=allow_video_tos_uri,
                    inline_budget=inline_budget,
                )
            elif sn.node_type == "audio":
                encoded_main_cache[sn.id] = await _encode_url_for_cloud_provider(
                    url,
                    db=db,
                    node=sn,
                    storage=storage,
                    requester_user_id=requester_user_id,
                    allow_ark_asset=allow_ark_asset,
                    allow_tos_uri=False,
                    max_inline_bytes=audio_max_inline_bytes,
                    raise_on_too_large=raise_on_audio_too_large,
                    inline_budget=inline_budget,
                )
            else:
                img_allow_asset = allow_ark_asset and raw_slot not in ("first_frame", "last_frame")
                encoded_main_cache[sn.id] = await _encode_url_for_cloud_provider(
                    url,
                    db=db,
                    node=sn,
                    storage=storage,
                    requester_user_id=requester_user_id,
                    allow_ark_asset=img_allow_asset,
                    allow_tos_uri=False,
                    max_inline_bytes=image_max_inline_bytes,
                    raise_on_too_large=raise_on_image_too_large,
                    inline_budget=inline_budget,
                )
        enc_url = encoded_main_cache[sn.id]
        if not enc_url:
            if sn.node_type == "video" and not allow_video_base64 and not url.startswith("asset://"):
                if url not in ctx.dropped_local_video_urls:
                    ctx.dropped_local_video_urls.append(url)
            elif sn.node_type in ("image", "video") and not url.startswith("asset://"):
                ctx.dropped_media_refs.append((sn_title or sn.node_type, sn.node_type, url))
            continue

        if sn.node_type == "image":
            if url not in ctx.raw_edge_image_urls:
                ctx.raw_edge_image_urls.append(url)
            if enc_url not in ctx.all_edge_images:
                ctx.all_edge_images.append(enc_url)
            ctx.edge_image_entries.append((sn_title or "参考图", enc_url))
            sn_params_meta = (
                dict((sn.config or {}).get("params") or {}) if isinstance((sn.config or {}).get("params"), dict) else {}
            )
            sn_is_uploaded = _is_uploaded_media_node(sn)
            out_r = str(out.get("ratio") or "").strip().replace("：", ":")
            if out_r in _CANONICAL_IMAGE_RATIO_SET:
                sn_eff_ratio: Any = out_r
            elif out.get("width") and out.get("height"):
                sn_eff_ratio = (
                    _closest_canonical_image_ratio(
                        _safe_num(out.get("width"), 0.0),
                        _safe_num(out.get("height"), 0.0),
                    )
                    or out_r
                    or str(sn_params_meta.get("ratio") or sn_params_meta.get("aspect_ratio") or "")
                    .strip()
                    .replace("：", ":")
                    or None
                )
            else:
                sn_eff_ratio = (
                    out_r
                    or str(sn_params_meta.get("ratio") or sn_params_meta.get("aspect_ratio") or "")
                    .strip()
                    .replace("：", ":")
                    or None
                )
            ctx.upstream_image_meta.append(
                {
                    "node_id": sn.id,
                    "title": sn_title or "参考图",
                    "url": enc_url,
                    "raw_url": url,
                    "width": out.get("width"),
                    "height": out.get("height"),
                    "ratio": sn_eff_ratio,
                    "is_uploaded": sn_is_uploaded,
                }
            )
            if raw_slot == "first_frame":
                if ctx.slot_first_frame is None and not enc_url.startswith("asset://"):
                    ctx.slot_first_frame = enc_url
            elif raw_slot == "last_frame":
                if ctx.slot_last_frame is None and not enc_url.startswith("asset://"):
                    ctx.slot_last_frame = enc_url
            elif raw_slot == "reference":
                if enc_url not in ctx.slotted_ref_images:
                    ctx.slotted_ref_images.append(enc_url)
            else:
                if enc_url not in ctx.unslotted_edge_images:
                    ctx.unslotted_edge_images.append(enc_url)
                if not bool((e.edge_meta or {}).get("auto_dependency")):
                    if enc_url not in ctx.manual_unslotted_edge_images:
                        ctx.manual_unslotted_edge_images.append(enc_url)
        elif sn.node_type == "video":
            if enc_url not in ctx.upstream_videos:
                ctx.upstream_videos.append(enc_url)
            ctx.edge_video_entries.append((sn_title or "参考视频", enc_url))
            ctx.upstream_video_meta.append(
                {
                    "node_id": sn.id,
                    "title": sn_title or "参考视频",
                    "url": enc_url,
                    "raw_url": url,
                    "width": out.get("width"),
                    "height": out.get("height"),
                    "resolution": out.get("resolution") or (sn.config or {}).get("params", {}).get("resolution"),
                    "duration": out.get("duration"),
                }
            )
            if raw_slot == "video_ref":
                ctx.has_slot_video_ref = True
        elif sn.node_type == "audio":
            if enc_url not in ctx.upstream_audios:
                ctx.upstream_audios.append(enc_url)
            ctx.edge_audio_entries.append((sn_title or "参考音频", enc_url))
            ctx.upstream_audio_meta.append(
                {
                    "node_id": sn.id,
                    "title": sn_title or "参考音频",
                    "url": enc_url,
                    "raw_url": url,
                    "duration": out.get("duration"),
                }
            )
            if raw_slot == "audio_drive":
                ctx.has_slot_audio_drive = True
                src_dur = _safe_num(out.get("duration"), 0.0)
                if src_dur > 3600.0:
                    src_dur = src_dur / 1000.0
                if src_dur > ctx.max_audio_drive_duration_sec:
                    ctx.max_audio_drive_duration_sec = src_dur

    ctx.upstream_text = "\n".join(texts)
    ctx.upstream_media_captions = "\n".join(media_captions)
    return ctx


async def collect_upstream_context(
    db: AsyncSession,
    canvas_id: str,
    target_node_id: str,
    *,
    storage: StorageProvider | None = None,
    requester_user_id: str | None = None,
) -> tuple[str, list[str], list[str], list[str]]:
    """Gather upstream connected node text summaries and cloud-ready image/video/audio URLs in deterministic order."""
    src_nodes = await fetch_upstream_nodes(db, canvas_id, target_node_id)
    if not src_nodes:
        return "", [], [], []

    texts: list[str] = []
    image_urls: list[str] = []
    video_urls: list[str] = []
    audio_urls: list[str] = []
    for sn in src_nodes:
        out = sn.output or {}
        if sn.node_type == "text" and out.get("text"):
            texts.append(f"[{sn.title or '文本'}]: {str(out['text'])[:600]}")
        elif _has_valid_media_caption(out):
            texts.append(f"[{sn.title or sn.node_type} 多模态解析]: {str(out['media_caption'])[:700]}")
        elif sn.summary:
            texts.append(f"[{sn.title or sn.node_type}]: {sn.summary}")
        url = out.get("url")
        if isinstance(url, str) and url:
            if storage is not None:
                enc_url = await _encode_url_for_cloud_provider(
                    url, db=db, node=sn, storage=storage, requester_user_id=requester_user_id
                )
            else:
                enc_url = (
                    url if (url.startswith("data:") or _is_public_http_url(url) or "/static/storage/" in url) else None
                )
            if enc_url:
                if sn.node_type == "image":
                    image_urls.append(enc_url)
                elif sn.node_type == "video":
                    video_urls.append(enc_url)
                elif sn.node_type == "audio":
                    audio_urls.append(enc_url)
    return (
        "\n".join(texts),
        image_urls,
        video_urls,
        audio_urls,
    )
