"""Canvas public link sharing, read-only preview, and deep cloning endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.agents.character_cards import (
    is_ark_asset_uri,
    is_personal_voice_clone_storage_url,
    is_private_voice_clone_id,
    scrub_cross_user_character_cards,
    scrub_cross_user_output,
    scrub_cross_user_params,
    scrub_cross_user_private_bindings,
    strip_dangling_voice_clone_model_spec,
)
from app.api.deps import (
    can_manage_canvas,
    get_accessible_canvas,
    has_canvas_access,
    user_display_name,
)
from app.core.database import get_db, release_readonly_tx
from app.core.security import get_current_user
from app.core.user_credentials import read_user_credentials
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.thread import Thread
from app.models.user import User
from app.models.voice_clone import UserVoiceClone
from app.schemas.canvas import CanvasRead, EdgeRead, NodeRead, ThreadRead
from app.services.canvas_clone import (
    copy_canvas_media,
    public_team_asset_keys,
    remap_derived_links,
    remap_media_sources,
)
from app.services.canvas_lock import begin_sqlite_canvas_write
from app.services.canvas_projection import shared_config, shared_edge, shared_output, shared_settings, shared_viewport
from app.services.timeline_spec import remap_timeline_node_ids, strip_timeline_snapshots
from app.storage import StoredObject, get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
)
from app.storage.base import cleanup_orphan_storage_keys

router = APIRouter(prefix="/canvases", tags=["canvas-shares"])

_DERIVED_MEDIA = {
    "dubbed_video_url": "video",
    "first_frame_url": "image",
    "subtitle_srt_url": "text",
    "subtitle_source_srt_url": "text",
}


def _scrub_private_style_preset_ids(pb: Any) -> Any:
    """Strip user/team private `stl_*` style/format preset IDs on public share or cross-user clone."""
    if not isinstance(pb, dict):
        return pb
    cleaned = dict(pb)
    for key in ("preset_style_id", "preset_format_id"):
        val = cleaned.get(key)
        if isinstance(val, str) and val.strip().lower().startswith("stl_"):
            cleaned.pop(key, None)
    return cleaned


@router.post("/{canvas_id}/share")
async def enable_canvas_share_link(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Enable public read-only sharing & cloning link for a canvas."""
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, for_update=True)
    if not await can_manage_canvas(db, canvas, current_user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅画布创建者可管理公开分享")

    c_settings = dict(canvas.settings or {})
    c_settings["shared_public"] = True
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    await db.commit()
    return {"canvas_id": canvas.id, "shared_public": True}


@router.delete("/{canvas_id}/share")
async def disable_canvas_share_link(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Disable public read-only sharing & cloning link for a canvas."""
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id, for_update=True)
    if not await can_manage_canvas(db, canvas, current_user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅画布创建者可管理公开分享")

    c_settings = dict(canvas.settings or {})
    c_settings["shared_public"] = False
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    await db.commit()
    return {"canvas_id": canvas.id, "shared_public": False}


@router.get("/{canvas_id}/shared", response_model=CanvasRead)
async def get_shared_canvas_readonly(
    canvas_id: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> CanvasRead:
    """Public read-only view for link recipients before or after login."""
    response.headers["Cache-Control"] = "no-store"
    stmt = select(Canvas).where(Canvas.id == canvas_id).options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
    canvas = await db.scalar(stmt)
    if canvas is None or not bool((canvas.settings or {}).get("shared_public")):
        raise HTTPException(
            status_code=404, detail="分享画布不存在或未开启公开分享", headers={"Cache-Control": "no-store"}
        )

    out = CanvasRead.model_validate(canvas)
    visible = {nd.id: nd.id for nd in out.nodes}
    for nd in out.nodes:
        if isinstance(nd.output, dict):
            nd.output = strip_timeline_snapshots(nd.output)
            remap_media_sources(nd.output, visible)
        scrub_cross_user_private_bindings(nd, strip_personal_voice_clone_urls=True)
        nd.config = shared_config(nd.config)
        nd.output = shared_output(nd.output)
    for edge in out.edges:
        edge.edge_meta = shared_edge(edge.edge_meta)
    out.viewport = shared_viewport(out.viewport)
    out.owner_id = canvas.user_id
    if canvas.user_id:
        owner = await db.get(User, canvas.user_id)
        out.owner_name = user_display_name(owner)
    out.can_edit = False
    out.access_role = "viewer"
    out.pending_request_id = None
    out.threads = []
    # Strip private conversation summaries, memories, internal comments & user-bound asset/clone IDs
    safe_settings = shared_settings(out.settings)
    if isinstance(safe_settings.get("character_cards"), list):
        safe_settings["character_cards"] = scrub_cross_user_character_cards(
            safe_settings["character_cards"],
            strip_personal_voice_clone_urls=True,
        )
    if isinstance(safe_settings.get("production_bible"), dict):
        safe_settings["production_bible"] = _scrub_private_style_preset_ids(safe_settings["production_bible"])
    out.settings = safe_settings
    return out


@router.post("/{canvas_id}/clone", response_model=CanvasRead, status_code=status.HTTP_201_CREATED)
async def clone_canvas_to_personal(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    require_public: Annotated[bool, Header(alias="X-Lumen-Require-Public")] = False,
) -> CanvasRead:
    """Deep-clone a shared/team/owned canvas into the current user's personal space."""
    stmt = select(Canvas).where(Canvas.id == canvas_id).options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
    src = await db.scalar(stmt)
    if src is None:
        raise HTTPException(status_code=404, detail="源画布不存在")

    is_shared = bool((src.settings or {}).get("shared_public"))
    # Reject a closed public link before copying potentially large media.
    if require_public and not is_shared:
        raise HTTPException(status_code=404, detail="公开分享不可用")
    if not is_shared and not await has_canvas_access(db, src, current_user.id):
        raise HTTPException(status_code=403, detail="无权克隆该画布")

    cloned_settings = dict(src.settings or {})
    cloned_settings["shared_public"] = False
    cloned_settings.pop("thread_summaries", None)
    if src.user_id != current_user.id:
        cloned_settings = shared_settings(cloned_settings)

    # Pre-allocate target canvas ID upfront so Pass 2 storage copies require ZERO open DB tx!
    new_canvas_id = generate_id("cvs")
    storage = get_storage_provider()

    src_id = src.id
    src_title = src.title
    src_description = src.description
    src_cover_url = src.cover_url
    src_viewport = dict(src.viewport or {})
    src_user_id = src.user_id
    src_space_type = src.space_type
    src_team_id = src.team_id
    src_nodes = list(src.nodes)
    src_edges = list(src.edges)

    is_cross_user_clone = src_user_id != current_user.id
    if is_cross_user_clone and isinstance(cloned_settings.get("production_bible"), dict):
        cloned_settings["production_bible"] = _scrub_private_style_preset_ids(cloned_settings["production_bible"])

    _PARAM_URL_KEYS = (
        "first_frame_url",
        "last_frame_url",
        "reference_image_url",
        "reference_audio_url",
        "voice_reference_audio_url",
        "reference_video_url",
        "annotated_ref_url",
        "crop_url",
        "mask_url",
    )
    _CROSS_USER_EPHEMERAL_URL_KEYS = frozenset({"annotated_ref_url", "crop_url", "mask_url"})
    _PARAM_URL_LIST_KEYS = (
        "reference_images",
        "reference_image_urls",
        "reference_videos",
        "reference_video_urls",
        "reference_audios",
        "reference_audio_urls",
    )

    def _is_internal_storage_ref(
        raw_url: str | None,
        *,
        object_key: str | None = None,
    ) -> bool:
        url_str = str(raw_url or "").strip()
        raw_ok = str(object_key or "").strip()
        if url_str and is_internal_storage_url(url_str, storage=storage):
            return True
        if raw_ok and (
            is_internal_storage_url(raw_ok, storage=storage)
            or not raw_ok.lower().startswith(("http://", "https://", "data:"))
        ):
            return True
        return False

    def _resolve_internal_src_key(
        raw_url: str | None,
        *,
        object_key: str | None = None,
    ) -> str | None:
        url_str = str(raw_url or "").strip()
        raw_ok = str(object_key or "").strip()
        url_is_internal = is_internal_storage_url(url_str, storage=storage)
        ok_is_internal = bool(
            raw_ok
            and (
                is_internal_storage_url(raw_ok, storage=storage)
                or not raw_ok.lower().startswith(("http://", "https://"))
            )
        )
        if not url_is_internal and not ok_is_internal:
            return None
        url_key = extract_storage_object_key(url_str, storage=storage) if url_is_internal else None
        ok_key = extract_storage_object_key("", object_key=raw_ok, storage=storage) if ok_is_internal else None
        if (url_is_internal and url_key is None) or (ok_is_internal and ok_key is None):
            return None
        if url_key is not None and ok_key is not None and url_key != ok_key:
            return None
        return url_key or ok_key

    def _extract_internal_storage_key(
        raw_u: str | None,
        *,
        object_key: str | None = None,
    ) -> str | None:
        return _resolve_internal_src_key(raw_u, object_key=object_key)

    def _should_strip_uncloned_internal_ref(
        raw_u: str | None,
        *,
        object_key: str | None = None,
    ) -> bool:
        if not _is_internal_storage_ref(raw_u, object_key=object_key):
            return False
        if is_cross_user_clone:
            return True
        if src_space_type == "team":
            k = _extract_internal_storage_key(raw_u, object_key=object_key)
            return not bool(k and k.lower().startswith(f"users/{current_user.id.lower()}/"))
        return False

    # Collect all deduplicated candidate internal media copy specs: src_key -> (media_type, mime_hint, title)
    candidate_media: dict[str, tuple[str, str | None, str]] = {}

    def _register_candidate(
        raw_url: str | None,
        *,
        object_key: str | None = None,
        media_type: str = "image",
        mime_hint: str | None = None,
        title: str = "",
    ) -> None:
        sk = _resolve_internal_src_key(raw_url, object_key=object_key)
        if sk and sk not in candidate_media:
            candidate_media[sk] = (media_type, mime_hint, title)

    def _register_derivatives(output: dict[str, Any], title: str) -> None:
        for field, kind in _DERIVED_MEDIA.items():
            if output.get(field):
                _register_candidate(str(output[field]), media_type=kind, title=title or kind)
        if isinstance(output.get("layers_manifest"), list):
            for layer in output["layers_manifest"]:
                if isinstance(layer, dict) and isinstance(layer.get("url"), str):
                    _register_candidate(layer["url"], media_type="image", title=title or "图层")

    if src_cover_url:
        _register_candidate(src_cover_url, media_type="image", title=f"{src_title} 封面")

    if isinstance(cloned_settings.get("character_cards"), list):
        for card in cloned_settings["character_cards"]:
            if not isinstance(card, dict):
                continue
            card_title = str(card.get("name") or "角色参考图")
            raw_card_avatar = str(card.get("avatar_url") or "").strip()
            if raw_card_avatar:
                _register_candidate(
                    raw_card_avatar,
                    media_type="image",
                    title=f"{card_title} 头像",
                )
            raw_card_vref = str(card.get("voice_reference_audio_url") or "").strip()
            if raw_card_vref:
                _register_candidate(
                    raw_card_vref,
                    media_type="audio",
                    title=f"{card_title} 参考音色",
                )
            if isinstance(card.get("reference_image_urls"), list):
                for ref_u in card["reference_image_urls"]:
                    if isinstance(ref_u, str) and ref_u.strip():
                        _register_candidate(
                            ref_u,
                            media_type="image",
                            title=card_title,
                        )

    for sn in src_nodes:
        cfg = sn.config if isinstance(sn.config, dict) else {}
        if isinstance(cfg.get("playlist_clips"), list):
            for clip in cfg["playlist_clips"]:
                if not isinstance(clip, dict):
                    continue
                orig_clip_url = str(clip.get("url") or "").strip()
                orig_clip_thumb = str(clip.get("thumbnail_url") or "").strip()
                if orig_clip_url:
                    _register_candidate(
                        orig_clip_url,
                        media_type="video",
                        title=str(clip.get("title") or sn.title or "片段"),
                    )
                if orig_clip_thumb and orig_clip_thumb != orig_clip_url:
                    _register_candidate(
                        orig_clip_thumb,
                        media_type="image",
                        title=f"{sn.title} 缩略图",
                    )

        if isinstance(cfg.get("params"), dict):
            for pkey in _PARAM_URL_KEYS:
                if is_cross_user_clone and pkey in _CROSS_USER_EPHEMERAL_URL_KEYS:
                    continue
                pval = cfg["params"].get(pkey)
                if isinstance(pval, str) and pval.strip():
                    p_mtype = "audio" if "audio" in pkey else ("video" if "video" in pkey else "image")
                    _register_candidate(pval, media_type=p_mtype, title=sn.title or pkey)
            for plkey in _PARAM_URL_LIST_KEYS:
                plval = cfg["params"].get(plkey)
                if isinstance(plval, list):
                    pl_mtype = "audio" if "audio" in plkey else ("video" if "video" in plkey else "image")
                    for item_u in plval:
                        if isinstance(item_u, str) and item_u.strip():
                            _register_candidate(item_u, media_type=pl_mtype, title=sn.title or plkey)

        out_src = sn.output if isinstance(sn.output, dict) else {}
        _register_derivatives(out_src, sn.title)
        raw_out_url = str(out_src.get("url") or "").strip()
        raw_out_key = str(out_src.get("object_key") or "").strip() or None
        raw_out_mime = str(out_src.get("mime_type") or "").strip() or None
        if raw_out_url or raw_out_key:
            _register_candidate(
                raw_out_url,
                object_key=raw_out_key,
                media_type=sn.node_type,
                mime_hint=raw_out_mime,
                title=sn.title or sn.node_type,
            )
        raw_thumb_url = str(out_src.get("thumbnail_url") or "").strip()
        if raw_thumb_url and raw_thumb_url != raw_out_url:
            _register_candidate(
                raw_thumb_url,
                media_type="image",
                title=f"{sn.title or sn.node_type} 缩略图",
            )
        raw_lf_url = str(out_src.get("last_frame_url") or "").strip()
        if raw_lf_url and raw_lf_url != raw_out_url:
            _register_candidate(
                raw_lf_url,
                media_type="image",
                title=f"{sn.title or sn.node_type} 尾帧",
            )
        if isinstance(out_src.get("extra_image_urls"), list):
            for ex_u in out_src["extra_image_urls"]:
                if isinstance(ex_u, str) and ex_u.strip():
                    _register_candidate(ex_u, media_type="image", title=sn.title or "组图")
        if isinstance(out_src.get("versions"), list):
            for ver in out_src["versions"]:
                if not isinstance(ver, dict):
                    continue
                _register_derivatives(ver, sn.title)
                v_url = str(ver.get("url") or "").strip()
                v_key = str(ver.get("object_key") or "").strip() or None
                v_mime = str(ver.get("mime_type") or raw_out_mime or "").strip() or None
                if v_url or v_key:
                    _register_candidate(
                        v_url,
                        object_key=v_key,
                        media_type=sn.node_type,
                        mime_hint=v_mime,
                        title=sn.title or sn.node_type,
                    )
                v_thumb = str(ver.get("thumbnail_url") or "").strip()
                if v_thumb and v_thumb != v_url:
                    _register_candidate(
                        v_thumb,
                        media_type="image",
                        title=f"{sn.title or sn.node_type} 缩略图",
                    )
                v_lf = str(ver.get("last_frame_url") or "").strip()
                if v_lf and v_lf != v_url:
                    _register_candidate(
                        v_lf,
                        media_type="image",
                        title=f"{sn.title or sn.node_type} 尾帧",
                    )
                if isinstance(ver.get("extra_image_urls"), list):
                    for vex_u in ver["extra_image_urls"]:
                        if isinstance(vex_u, str) and vex_u.strip():
                            _register_candidate(vex_u, media_type="image", title=sn.title or "组图")

    # ── Pass 1 (Read / Authorize): authorize every unique source key before releasing DB tx ──
    # Fast paths are the same grants as the public-share fallback. Never
    # impersonate a team editor or bypass private voice restrictions.
    public_team_assets = (
        await public_team_asset_keys(db, src_id, src_team_id, list(candidate_media))
        if is_shared and src_space_type == "team"
        else set()
    )

    async def _can_clone_storage_key(src_key: str) -> bool:
        if is_cross_user_clone and is_personal_voice_clone_storage_url(src_key):
            return False
        if is_shared:
            key_lower = src_key.lower()
            if key_lower.startswith(f"canvas/{src_id.lower()}/"):
                return True
            if src_space_type == "personal" and src_user_id and key_lower.startswith(f"users/{src_user_id.lower()}/"):
                return True
            if key_lower in public_team_assets:
                return True
        return await is_storage_object_key_authorized(
            src_key,
            db=db,
            requester_user_id=current_user.id,
            canvas_id=src_id,
            allow_unauthenticated_same_canvas=False,
        )

    authorized = {key: spec for key, spec in candidate_media.items() if await _can_clone_storage_key(key)}

    is_same_owner_team_clone = bool(src_space_type == "team" and not is_cross_user_clone)
    owned_vcl_ids: set[str] = set()
    owned_vendor_voice_ids: set[str] = set()
    own_icl_slot = ""
    if is_same_owner_team_clone:
        own_icl_slot = str(read_user_credentials(current_user).get("volcengine_icl_speaker_id") or "").strip()
        vcl_rows = (
            await db.scalars(
                select(UserVoiceClone).where(
                    UserVoiceClone.user_id == current_user.id,
                    UserVoiceClone.status.in_(["ready", "enrolling"]),
                )
            )
        ).all()
        for vr in vcl_rows:
            if vr.id:
                owned_vcl_ids.add(str(vr.id).strip())
            v_vid = str(vr.vendor_voice_id or "").strip()
            if v_vid:
                owned_vendor_voice_ids.add(v_vid)
    allowed_private_voice_ids: set[str] = owned_vendor_voice_ids | ({own_icl_slot} if own_icl_slot else set())

    def _is_unowned_private_voice_token(raw_tok: Any) -> bool:
        tok = str(raw_tok or "").strip()
        if not tok or not is_private_voice_clone_id(tok):
            return False
        if tok.lower().startswith("vcl_"):
            return tok not in owned_vcl_ids
        return tok not in allowed_private_voice_ids

    def _scrub_same_owner_team_output_dict(d: dict[str, Any]) -> dict[str, Any]:
        out_d = dict(d)
        for priv_ok in ("ark_asset_id", "vendor_task_id", "draft_task_id"):
            out_d.pop(priv_ok, None)
        if is_ark_asset_uri(out_d.get("url")):
            out_d["url"] = ""
        for uk in ("thumbnail_url", "last_frame_url"):
            if is_ark_asset_uri(out_d.get(uk)):
                out_d.pop(uk, None)
        if isinstance(out_d.get("extra_image_urls"), list):
            out_d["extra_image_urls"] = [u for u in out_d["extra_image_urls"] if not is_ark_asset_uri(u)]
        raw_ovcl = str(out_d.get("voice_clone_id") or "").strip()
        if raw_ovcl and raw_ovcl not in owned_vcl_ids:
            out_d.pop("voice_clone_id", None)
        for vk in ("speaker_id", "voice_id"):
            if vk in out_d and _is_unowned_private_voice_token(out_d.get(vk)):
                out_d.pop(vk, None)
        return out_d

    # Release idle read-only DB transaction BEFORE any multi-file storage I/O (P1-11).
    await release_readonly_tx(db)

    # ── Pass 2 (Tx-Free Storage Copy) + Pass 3 (Short Atomic Write Tx) ──
    uploaded_dst_keys: list[str] = []
    # src_key -> (StoredObject, pre_allocated_asset_id, normalized_media_type, title)
    cloned_media_map: dict[str, tuple[StoredObject, str, str, str]] = {}

    def _lookup_cloned(
        raw_url: str | None,
        *,
        object_key: str | None = None,
    ) -> tuple[StoredObject, str] | None:
        sk = _resolve_internal_src_key(raw_url, object_key=object_key)
        if sk is None or sk not in cloned_media_map:
            return None
        stored_obj, asset_id, _mtype, _mtitle = cloned_media_map[sk]
        return stored_obj, asset_id

    try:
        # Pass 2: strictly tx-free storage copies
        cloned_media_map = await copy_canvas_media(storage, new_canvas_id, authorized, uploaded_dst_keys)

        # Build cloned Canvas, settings, Nodes & Edges in memory using Pass 2 results
        new_cover_url = src_cover_url
        if new_cover_url:
            cloned_cover = _lookup_cloned(new_cover_url)
            if cloned_cover is not None:
                new_cover_url = cloned_cover[0].public_url
            elif _should_strip_uncloned_internal_ref(new_cover_url) or (
                is_same_owner_team_clone and is_ark_asset_uri(new_cover_url)
            ):
                new_cover_url = None

        id_map: dict[str, str] = {}
        for sn in src_nodes:
            prefix = "nod_grp" if (sn.config or {}).get("is_group") else "nod"
            id_map[sn.id] = generate_id(prefix)

        edge_map = {
            edge.id: generate_id("edg")
            for edge in src_edges
            if edge.source_node_id in id_map and edge.target_node_id in id_map
        }
        if isinstance(cloned_settings.get("comments"), list):
            comments = []
            for item in cloned_settings["comments"]:
                if isinstance(item, dict):
                    comment = dict(item)
                    ref = str(comment.pop("node_id", "") or "")
                    if ref in id_map:
                        comment["node_id"] = id_map[ref]
                    comments.append(comment)
            cloned_settings["comments"] = comments

        def _remap_derivatives(output: dict[str, Any], *, version: bool = False) -> None:
            remap_derived_links(output, id_map, edge_map, include_sources=not version)
            if isinstance(output.get("layers_manifest"), list):
                layers = []
                for layer in output["layers_manifest"]:
                    if not isinstance(layer, dict):
                        continue
                    url = str(layer.get("url") or "").strip()
                    if url and (media := _lookup_cloned(url)):
                        layers.append({**layer, "url": media[0].public_url})
                    elif not url or not (_should_strip_uncloned_internal_ref(url) or is_ark_asset_uri(url)):
                        layers.append(dict(layer))
                output["layers_manifest"] = layers
            for field in _DERIVED_MEDIA:
                url = str(output.get(field) or "").strip()
                if not url:
                    continue
                media = _lookup_cloned(url)
                if media:
                    output[field] = media[0].public_url
                elif _should_strip_uncloned_internal_ref(url) or is_ark_asset_uri(url):
                    output.pop(field, None)

        if isinstance(cloned_settings.get("character_cards"), list):
            source_cards = (
                scrub_cross_user_character_cards(
                    cloned_settings["character_cards"],
                    strip_personal_voice_clone_urls=True,
                )
                if is_cross_user_clone
                else cloned_settings["character_cards"]
            )
            remapped_cards = []
            for card in source_cards:
                if not isinstance(card, dict):
                    remapped_cards.append(card)
                    continue
                card_copy = dict(card)
                if is_same_owner_team_clone:
                    for priv_ck in ("ark_asset_id", "vendor_task_id", "draft_task_id"):
                        card_copy.pop(priv_ck, None)
                    raw_cvcl = str(card_copy.get("voice_clone_id") or "").strip()
                    if raw_cvcl and raw_cvcl not in owned_vcl_ids:
                        card_copy.pop("voice_clone_id", None)
                    for cvk in ("speaker_id", "voice_id"):
                        if cvk in card_copy and _is_unowned_private_voice_token(card_copy.get(cvk)):
                            card_copy.pop(cvk, None)
                    if is_ark_asset_uri(card_copy.get("voice_reference_audio_url")):
                        card_copy.pop("voice_reference_audio_url", None)
                if isinstance(card_copy.get("source_node_ids"), list):
                    remapped_sids: list[str] = []
                    for raw_sid in card_copy["source_node_ids"]:
                        sid_str = str(raw_sid or "").strip()
                        if sid_str and sid_str in id_map:
                            remapped_sids.append(id_map[sid_str])
                    card_copy["source_node_ids"] = remapped_sids
                if isinstance(card_copy.get("reference_image_urls"), list):
                    new_ref_urls: list[str] = []
                    for ref_u in card_copy["reference_image_urls"]:
                        if isinstance(ref_u, str) and ref_u.strip():
                            if is_same_owner_team_clone and is_ark_asset_uri(ref_u):
                                continue
                            cl_ref = _lookup_cloned(ref_u)
                            if cl_ref is not None:
                                new_ref_urls.append(cl_ref[0].public_url)
                            elif not _should_strip_uncloned_internal_ref(ref_u):
                                new_ref_urls.append(ref_u)
                    card_copy["reference_image_urls"] = new_ref_urls
                raw_av = str(card_copy.get("avatar_url") or "").strip()
                if raw_av:
                    if is_same_owner_team_clone and is_ark_asset_uri(raw_av):
                        refs_av = card_copy.get("reference_image_urls")
                        card_copy["avatar_url"] = refs_av[0] if isinstance(refs_av, list) and refs_av else None
                    else:
                        cl_av = _lookup_cloned(raw_av)
                        if cl_av is not None:
                            card_copy["avatar_url"] = cl_av[0].public_url
                        elif _should_strip_uncloned_internal_ref(raw_av):
                            refs_av = card_copy.get("reference_image_urls")
                            card_copy["avatar_url"] = refs_av[0] if isinstance(refs_av, list) and refs_av else None
                raw_vref = str(card_copy.get("voice_reference_audio_url") or "").strip()
                if raw_vref:
                    cl_vref = _lookup_cloned(raw_vref)
                    if cl_vref is not None:
                        card_copy["voice_reference_audio_url"] = cl_vref[0].public_url
                    elif _should_strip_uncloned_internal_ref(raw_vref):
                        card_copy.pop("voice_reference_audio_url", None)
                strip_dangling_voice_clone_model_spec(card_copy)
                remapped_cards.append(card_copy)
            cloned_settings["character_cards"] = remapped_cards

        new_nodes: list[CanvasNode] = []
        for sn in src_nodes:
            cfg = dict(sn.config or {})
            if is_cross_user_clone or is_same_owner_team_clone:
                cfg.pop("ark_asset_id", None)
            if isinstance(cfg.get("member_node_ids"), list):
                cfg["member_node_ids"] = [id_map[str(x)] for x in cfg["member_node_ids"] if str(x) in id_map]
            if isinstance(cfg.get("stacked_node_ids"), list):
                cfg["stacked_node_ids"] = [id_map[str(x)] for x in cfg["stacked_node_ids"] if str(x) in id_map]
            if isinstance(cfg.get("playlist_clips"), list):
                remapped_clips = []
                for clip in cfg["playlist_clips"]:
                    if isinstance(clip, dict):
                        c_copy = dict(clip)
                        raw_clip_snid = str(c_copy.get("source_node_id") or "").strip()
                        if raw_clip_snid in id_map:
                            c_copy["source_node_id"] = id_map[raw_clip_snid]
                        else:
                            c_copy.pop("source_node_id", None)
                        orig_clip_url = str(clip.get("url") or "").strip()
                        orig_clip_thumb = str(clip.get("thumbnail_url") or "").strip()
                        if orig_clip_url:
                            cl_clip = _lookup_cloned(orig_clip_url)
                            if cl_clip is not None:
                                c_copy["url"] = cl_clip[0].public_url
                                if orig_clip_thumb == orig_clip_url:
                                    c_copy["thumbnail_url"] = cl_clip[0].thumbnail_url or cl_clip[0].public_url
                            elif _should_strip_uncloned_internal_ref(orig_clip_url) or (
                                is_same_owner_team_clone and is_ark_asset_uri(orig_clip_url)
                            ):
                                c_copy["url"] = ""
                                if orig_clip_thumb == orig_clip_url:
                                    c_copy["thumbnail_url"] = ""
                        if orig_clip_thumb and orig_clip_thumb != orig_clip_url:
                            cl_cthumb = _lookup_cloned(orig_clip_thumb)
                            if cl_cthumb is not None:
                                c_copy["thumbnail_url"] = cl_cthumb[0].public_url
                            elif _should_strip_uncloned_internal_ref(orig_clip_thumb) or (
                                is_same_owner_team_clone and is_ark_asset_uri(orig_clip_thumb)
                            ):
                                c_copy["thumbnail_url"] = ""
                        remapped_clips.append(c_copy)
                cfg["playlist_clips"] = remapped_clips

            if isinstance(cfg.get("params"), dict):
                params_copy = (
                    scrub_cross_user_params(
                        cfg["params"],
                        strip_personal_voice_clone_urls=True,
                    )
                    if is_cross_user_clone
                    else dict(cfg["params"])
                )
                if is_same_owner_team_clone:
                    for priv_pk in ("ark_asset_id", "vendor_task_id", "draft_task_id"):
                        params_copy.pop(priv_pk, None)
                    if isinstance(params_copy.get("character_refs"), list):
                        params_copy["character_refs"] = [
                            cr for cr in params_copy["character_refs"] if not is_ark_asset_uri(cr)
                        ]
                    raw_pvcl = str(params_copy.get("voice_clone_id") or "").strip()
                    if raw_pvcl and raw_pvcl not in owned_vcl_ids:
                        params_copy.pop("voice_clone_id", None)
                    if "speaker_id" in params_copy and _is_unowned_private_voice_token(params_copy.get("speaker_id")):
                        params_copy.pop("speaker_id", None)
                    if "voice_id" in params_copy and _is_unowned_private_voice_token(params_copy.get("voice_id")):
                        params_copy["voice_id"] = "auto"
                    for alt_vk in ("voice_type", "speaker", "voice"):
                        if alt_vk in params_copy and _is_unowned_private_voice_token(params_copy.get(alt_vk)):
                            params_copy.pop(alt_vk, None)
                    for ark_sk in ("first_frame", "last_frame"):
                        if ark_sk in params_copy and is_ark_asset_uri(params_copy.get(ark_sk)):
                            params_copy.pop(ark_sk, None)
                for pkey in _PARAM_URL_KEYS:
                    pval = params_copy.get(pkey)
                    if isinstance(pval, str) and pval.strip():
                        if is_same_owner_team_clone and is_ark_asset_uri(pval):
                            params_copy.pop(pkey, None)
                            continue
                        cl_p = _lookup_cloned(pval)
                        if cl_p is not None:
                            params_copy[pkey] = cl_p[0].public_url
                        elif _should_strip_uncloned_internal_ref(pval):
                            params_copy.pop(pkey, None)
                for plkey in _PARAM_URL_LIST_KEYS:
                    plval = params_copy.get(plkey)
                    if isinstance(plval, list):
                        new_pl_items: list[Any] = []
                        for item_u in plval:
                            if is_same_owner_team_clone and is_ark_asset_uri(item_u):
                                continue
                            if isinstance(item_u, str) and item_u.strip():
                                cl_item = _lookup_cloned(item_u)
                                if cl_item is not None:
                                    new_pl_items.append(cl_item[0].public_url)
                                elif not _should_strip_uncloned_internal_ref(item_u):
                                    new_pl_items.append(item_u)
                            elif not isinstance(item_u, str):
                                new_pl_items.append(item_u)
                        params_copy[plkey] = new_pl_items
                cfg["params"] = params_copy

            if isinstance(cfg.get("timeline_spec"), dict):
                cfg["timeline_spec"] = remap_timeline_node_ids(cfg["timeline_spec"], id_map)

            out_copy = (
                scrub_cross_user_output(sn.output if isinstance(sn.output, dict) else {})
                if is_cross_user_clone
                else (
                    _scrub_same_owner_team_output_dict(sn.output if isinstance(sn.output, dict) else {})
                    if is_same_owner_team_clone
                    else dict(sn.output or {})
                )
            )
            _remap_derivatives(out_copy)
            raw_out_url = str(out_copy.get("url") or "").strip()
            raw_out_key = str(out_copy.get("object_key") or "").strip() or None
            if raw_out_url or raw_out_key:
                cl_main = _lookup_cloned(raw_out_url, object_key=raw_out_key)
                if cl_main is not None:
                    stored_main, asset_main_id = cl_main
                    out_copy["url"] = stored_main.public_url
                    out_copy["object_key"] = stored_main.object_key
                    out_copy["storage_provider"] = stored_main.provider
                    if "asset_id" in out_copy:
                        out_copy["asset_id"] = asset_main_id
                    if not out_copy.get("thumbnail_url") or out_copy.get("thumbnail_url") == raw_out_url:
                        out_copy["thumbnail_url"] = stored_main.thumbnail_url or stored_main.public_url
                elif _should_strip_uncloned_internal_ref(raw_out_url, object_key=raw_out_key):
                    out_copy["url"] = ""
                    out_copy.pop("object_key", None)
                    out_copy.pop("asset_id", None)
                    if out_copy.get("thumbnail_url") == raw_out_url:
                        out_copy.pop("thumbnail_url", None)
                    if out_copy.get("last_frame_url") == raw_out_url:
                        out_copy.pop("last_frame_url", None)
            raw_thumb_url = str(out_copy.get("thumbnail_url") or "").strip()
            if raw_thumb_url and raw_thumb_url != out_copy.get("url"):
                cl_thumb = _lookup_cloned(raw_thumb_url)
                if cl_thumb is not None:
                    out_copy["thumbnail_url"] = cl_thumb[0].public_url
                elif _should_strip_uncloned_internal_ref(raw_thumb_url):
                    out_copy.pop("thumbnail_url", None)
            raw_lf_out = str(out_copy.get("last_frame_url") or "").strip()
            if raw_lf_out and raw_lf_out != out_copy.get("url"):
                cl_lf = _lookup_cloned(raw_lf_out)
                if cl_lf is not None:
                    out_copy["last_frame_url"] = cl_lf[0].public_url
                elif _should_strip_uncloned_internal_ref(raw_lf_out):
                    out_copy.pop("last_frame_url", None)
            if isinstance(out_copy.get("extra_image_urls"), list):
                new_ex_urls: list[str] = []
                for ex_u in out_copy["extra_image_urls"]:
                    if isinstance(ex_u, str) and ex_u.strip():
                        cl_ex = _lookup_cloned(ex_u)
                        if cl_ex is not None:
                            new_ex_urls.append(cl_ex[0].public_url)
                        elif not _should_strip_uncloned_internal_ref(ex_u):
                            new_ex_urls.append(ex_u)
                out_copy["extra_image_urls"] = new_ex_urls

            if isinstance(out_copy.get("versions"), list):
                new_versions = []
                for ver in out_copy["versions"]:
                    if not isinstance(ver, dict):
                        new_versions.append(ver)
                        continue
                    v_copy = _scrub_same_owner_team_output_dict(ver) if is_same_owner_team_clone else dict(ver)
                    _remap_derivatives(v_copy, version=True)
                    v_url = str(v_copy.get("url") or "").strip()
                    v_key = str(v_copy.get("object_key") or "").strip() or None
                    if v_url or v_key:
                        cl_v = _lookup_cloned(v_url, object_key=v_key)
                        if cl_v is not None:
                            v_stored, v_asset_id = cl_v
                            v_copy["url"] = v_stored.public_url
                            v_copy["object_key"] = v_stored.object_key
                            v_copy["storage_provider"] = v_stored.provider
                            if "asset_id" in v_copy:
                                v_copy["asset_id"] = v_asset_id
                            if not v_copy.get("thumbnail_url") or v_copy.get("thumbnail_url") == v_url:
                                v_copy["thumbnail_url"] = v_stored.thumbnail_url or v_stored.public_url
                        elif _should_strip_uncloned_internal_ref(v_url, object_key=v_key):
                            v_copy["url"] = ""
                            v_copy.pop("object_key", None)
                            v_copy.pop("asset_id", None)
                            if v_copy.get("thumbnail_url") == v_url:
                                v_copy.pop("thumbnail_url", None)
                            if v_copy.get("last_frame_url") == v_url:
                                v_copy.pop("last_frame_url", None)
                    v_thumb = str(v_copy.get("thumbnail_url") or "").strip()
                    if v_thumb and v_thumb != v_copy.get("url"):
                        cl_vt = _lookup_cloned(v_thumb)
                        if cl_vt is not None:
                            v_copy["thumbnail_url"] = cl_vt[0].public_url
                        elif _should_strip_uncloned_internal_ref(v_thumb):
                            v_copy.pop("thumbnail_url", None)
                    v_lf_out = str(v_copy.get("last_frame_url") or "").strip()
                    if v_lf_out and v_lf_out != v_copy.get("url"):
                        cl_vlf = _lookup_cloned(v_lf_out)
                        if cl_vlf is not None:
                            v_copy["last_frame_url"] = cl_vlf[0].public_url
                        elif _should_strip_uncloned_internal_ref(v_lf_out):
                            v_copy.pop("last_frame_url", None)
                    if isinstance(v_copy.get("extra_image_urls"), list):
                        new_vex_urls: list[str] = []
                        for vex_u in v_copy["extra_image_urls"]:
                            if isinstance(vex_u, str) and vex_u.strip():
                                cl_vex = _lookup_cloned(vex_u)
                                if cl_vex is not None:
                                    new_vex_urls.append(cl_vex[0].public_url)
                                elif not _should_strip_uncloned_internal_ref(vex_u):
                                    new_vex_urls.append(vex_u)
                        v_copy["extra_image_urls"] = new_vex_urls
                    if isinstance(v_copy.get("timeline_spec"), dict):
                        v_copy["timeline_spec"] = remap_timeline_node_ids(v_copy["timeline_spec"], id_map)
                    new_versions.append(v_copy)
                out_copy["versions"] = new_versions

            has_valid_done_out = bool(
                str(out_copy.get("url") or "").strip()
                or str(out_copy.get("text") or "").strip()
                or bool((cfg or {}).get("is_group"))
            )
            nn = CanvasNode(
                id=id_map[sn.id],
                canvas_id=new_canvas_id,
                node_type=sn.node_type,
                title=sn.title,
                status="done" if (sn.status == "done" and has_valid_done_out) else "idle",
                execution_mode=sn.execution_mode,
                position_x=sn.position_x,
                position_y=sn.position_y,
                width=sn.width,
                height=sn.height,
                config=shared_config(cfg) if is_cross_user_clone else cfg,
                output=shared_output(out_copy, clone=True) if is_cross_user_clone else out_copy,
                summary=sn.summary,
                version=sn.version,
            )
            new_nodes.append(nn)

        new_edges: list[CanvasEdge] = []
        for se in src_edges:
            if se.source_node_id in id_map and se.target_node_id in id_map:
                ne = CanvasEdge(
                    id=edge_map[se.id],
                    canvas_id=new_canvas_id,
                    source_node_id=id_map[se.source_node_id],
                    target_node_id=id_map[se.target_node_id],
                    source_handle=se.source_handle,
                    target_handle=se.target_handle,
                    edge_meta=shared_edge(se.edge_meta) if is_cross_user_clone else dict(se.edge_meta or {}),
                )
                new_edges.append(ne)

        # Serialize with changes to the source only after storage I/O. Check the
        # original access path again, including membership for a private copy.
        await begin_sqlite_canvas_write(db, src_id)
        live = await db.scalar(
            select(Canvas).where(Canvas.id == src_id).with_for_update().execution_options(populate_existing=True)
        )
        if live is None:
            raise HTTPException(status_code=404, detail="源画布不存在")
        if not (is_shared and (live.settings or {}).get("shared_public")):
            if require_public:
                raise HTTPException(status_code=404, detail="公开分享不可用")
            if not await has_canvas_access(db, live, current_user.id):
                raise HTTPException(status_code=403, detail="无权克隆该画布")

        # Pass 3: Short Atomic Write Tx inserting Canvas -> Thread/Assets/Nodes -> Edges
        new_canvas = Canvas(
            id=new_canvas_id,
            user_id=current_user.id,
            title=f"{src_title[:195]} (副本)",
            description=src_description,
            space_type="personal",
            folder_id=None,
            cover_url=new_cover_url,
            viewport=shared_viewport(src_viewport) if is_cross_user_clone else src_viewport,
            settings=cloned_settings,
        )
        db.add(new_canvas)
        await db.flush()

        reception = Thread(canvas_id=new_canvas_id, role="reception_desk", title="主对话")
        db.add(reception)

        for stored_obj, asset_id, mtype, mtitle in cloned_media_map.values():
            db.add(
                Asset(
                    id=asset_id,
                    canvas_id=new_canvas_id,
                    media_type=mtype,
                    storage_provider=stored_obj.provider,
                    object_key=stored_obj.object_key,
                    public_url=stored_obj.public_url,
                    thumbnail_url=stored_obj.thumbnail_url,
                    mime_type=stored_obj.content_type,
                    file_size=stored_obj.size,
                    meta={
                        "user_id": current_user.id,
                        "title": mtitle,
                        "space_type": "personal",
                        "saved": False,
                    },
                )
            )
        for nn in new_nodes:
            db.add(nn)
        await db.flush()
        for ne in new_edges:
            db.add(ne)

        await db.commit()
    except BaseException:
        try:
            await db.rollback()
        except BaseException:
            pass
        if uploaded_dst_keys:
            await cleanup_orphan_storage_keys(storage, uploaded_dst_keys)
        raise

    cloned_node_reads = [NodeRead.model_validate(n) for n in new_nodes]
    for nr in cloned_node_reads:
        if isinstance(nr.output, dict):
            nr.output = strip_timeline_snapshots(nr.output)

    return CanvasRead(
        id=new_canvas.id,
        title=new_canvas.title,
        description=new_canvas.description,
        space_type="personal",
        folder_id=None,
        cover_url=new_canvas.cover_url,
        viewport=new_canvas.viewport,
        settings=new_canvas.settings or {},
        owner_id=current_user.id,
        owner_name=user_display_name(current_user),
        can_edit=True,
        access_role="owner",
        pending_request_id=None,
        nodes=cloned_node_reads,
        edges=[EdgeRead.model_validate(e) for e in new_edges],
        threads=[ThreadRead.model_validate(reception)],
        created_at=new_canvas.created_at,
        updated_at=new_canvas.updated_at,
    )
