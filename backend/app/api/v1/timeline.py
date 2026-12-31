"""Timeline Studio REST endpoints (`/api/v1/canvases/{cid}/...`).

Covers:
- `POST /canvases/{cid}/timeline-render` (202 async ARQ job; 400 offline; 409 revision; 429 concurrency)
- `GET  /canvases/{cid}/render-jobs/{job_id}` & `POST .../cancel`
- `PUT  /canvases/{cid}/nodes/{nid}/timeline-draft` & `POST /canvases/{cid}/timeline-draft`
- `GET  /canvases/{cid}/nodes/{nid}/media-anchors`
- `GET  /canvases/{cid}/nodes/{nid}/timeline?version=N`
- `POST /canvases/{cid}/timeline-export-project` (`format="srt"` | `"bundle"`)
"""

from __future__ import annotations

import mimetypes
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import serialize_node_for_sse
from app.agents.ops.spatial import _estimate_node_dimensions, _find_non_overlapping_pos
from app.agents.perception import (
    _extract_storage_object_key,
    _is_local_object_key_authorized,
)
from app.api.deps import (
    get_accessible_canvas,
    get_editable_canvas,
    resolve_canvas_access,
)
from app.core.database import get_db, release_readonly_tx
from app.core.security import get_current_user
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.user import User
from app.services.canvas_edits import commit_edit
from app.services.image_studio import load_studio_media_to_path
from app.services.media_anchors import (
    get_cached_media_anchors,
    get_media_anchors_for_path,
)
from app.services.rough_cut import (
    ROUGH_CUT_MAX_BYTES,
    _extract_node_active_version,
    _extract_node_timeline_revision,
    _is_svg_output,
    _safe_finite_float,
    build_timeline_node_config,
)
from app.services.sfx_catalog import resolve_sfx, resolve_sfx_path
from app.services.subtitle_timing import validate_caption_body
from app.services.timeline_jobs import (
    create_and_enqueue_timeline_job,
    get_timeline_job_state,
    request_cancel_timeline_job,
)
from app.services.timeline_spec import (
    MAX_SFX_CLIPS,
    MAX_VIDEO_CLIPS,
    MAX_VOICE_CLIPS,
    SUPPORTED_CANVAS_RATIOS,
    MediaRefInfo,
    TimelineSpec,
    bump_revision,
    collect_timeline_media_refs,
    compute_timeline_layout,
    normalize_timeline_spec,
    resolve_timeline_anchors,
    serialize_cues_to_srt,
    spec_to_storage_dict,
    validate_media_refs,
)
from app.services.timeline_state import is_personal_timeline_job
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import (
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)

router = APIRouter(prefix="/canvases", tags=["timeline"])


class TimelineRenderRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    timeline_spec: dict[str, Any]
    expected_revision: int | None = None
    expected_title: str | None = Field(default=None, max_length=200)
    target_node_id: str | None = Field(default=None, max_length=128)
    save_mode: Literal["update_node", "new_node", "export_only"] = "new_node"
    quality: Literal["final", "proxy"] = "final"
    title: str | None = Field(default=None, max_length=200)


class TimelineDraftUpdateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    timeline_spec: dict[str, Any]
    expected_revision: int | None = None
    expected_title: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=200)


class TimelineDraftCreateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    operation_id: str | None = Field(default=None, min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    timeline_spec: dict[str, Any]
    title: str | None = Field(default=None, max_length=200)


class TimelineExportProjectRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    timeline_spec: dict[str, Any]
    format: Literal["srt", "bundle"] = "srt"
    title: str | None = Field(default=None, max_length=200)


def _parse_and_resolve_spec(raw_spec: dict[str, Any], *, exporting: bool = False, srt: bool = False) -> TimelineSpec:
    try:
        spec, _ = normalize_timeline_spec(raw_spec)
        spec, _ = resolve_timeline_anchors(spec)
        if spec.subtitle and (srt or (exporting and spec.subtitle.enabled)):
            for cue in spec.subtitle.cues:
                validate_caption_body(cue.text)
        return spec
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _title_conflict(
    payload: TimelineRenderRequest | TimelineDraftUpdateRequest, current: str, revision: int
) -> JSONResponse | None:
    desired = (payload.title or "").strip()
    if desired and desired != current.strip() and payload.expected_title != current.strip():
        return JSONResponse(
            status_code=409,
            content={
                "detail": "标题已被修改，请同步最新标题后重试",
                "current_revision": revision,
                "current_title": current,
            },
        )
    return None


def _revision_conflict_response(current_revision: int, expected_revision: int) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "detail": f"时间轴已被他人或 Agent 更新（当前版本 r{current_revision}，请求基于 r{expected_revision}）",
            "current_revision": current_revision,
        },
    )


async def _validate_and_preauthorize_timeline_media(
    *,
    db: AsyncSession,
    canvas_id: str,
    requester_user_id: str,
    spec: TimelineSpec,
    storage: StorageProvider,
    reject_offline: bool = True,
) -> tuple[dict[str, dict[str, Any]], str, tuple[float, float] | None, TimelineSpec]:
    """Validate referenced nodes & builtin SFX on `canvas_id` and pre-authorize internal storage keys (BE-P0-1).

    Returns `(authorized_media_manifest, first_video_thumb_url, fallback_pos, reconciled_spec)`.
    """
    mrefs = collect_timeline_media_refs(spec)
    node_ids = list(dict.fromkeys(r.node_id for r in mrefs if r.node_id))
    rows: list[CanvasNode] = []
    if node_ids:
        rows = list(
            (
                await db.scalars(
                    select(CanvasNode).where(
                        CanvasNode.canvas_id == canvas_id,
                        CanvasNode.id.in_(node_ids),
                    )
                )
            ).all()
        )
    by_id = {n.id: n for n in rows}

    refs_for_validation: dict[str, MediaRefInfo] = {}
    for nd in rows:
        nout = dict(nd.output or {})
        nurl = str(nout.get("url") or "").strip()
        has_media = bool(nurl) and not (nd.node_type in ("video", "image") and _is_svg_output(nout))
        refs_for_validation[nd.id] = MediaRefInfo(
            node_id=nd.id,
            node_type=nd.node_type,
            active_version=_extract_node_active_version(nout),
            duration_sec=(None if nd.node_type == "image" else (_safe_finite_float(nout.get("duration"), 0.0) or None)),
            has_media=has_media,
            title=nd.title or "",
        )

    for r in mrefs:
        if r.sfx_id and r.node_id is None:
            entry = resolve_sfx(r.sfx_id)
            spath = resolve_sfx_path(r.sfx_id)
            refs_for_validation[r.sfx_id] = MediaRefInfo(
                node_id=r.sfx_id,
                node_type="audio",
                active_version=None,
                duration_sec=entry.duration_sec if entry is not None else None,
                has_media=bool(spath is not None and spath.is_file()),
                title=entry.title if entry is not None else r.sfx_id,
            )

    report = validate_media_refs(spec, refs_for_validation)
    if reject_offline and report.offline:
        offline_str = "、".join(report.offline)
        raise HTTPException(status_code=400, detail=f"以下片段素材离线：{offline_str}")

    offline_labels = set(report.offline)
    online_node_keys: set[str] = set()
    for vc in spec.video_clips:
        if vc.clip_id not in offline_labels and vc.node_id:
            online_node_keys.add(vc.node_id)
    for voc in spec.voice_clips:
        if voc.clip_id not in offline_labels and voc.node_id:
            online_node_keys.add(voc.node_id)
    for sc in spec.sfx_clips:
        if sc.source_type == "canvas_node" and sc.clip_id not in offline_labels and sc.node_id:
            online_node_keys.add(sc.node_id)
    if (
        spec.bgm is not None
        and spec.bgm.source_type == "canvas_node"
        and "bgm" not in offline_labels
        and spec.bgm.node_id
    ):
        online_node_keys.add(spec.bgm.node_id)

    authorized_media: dict[str, dict[str, Any]] = {}
    checked_keys: dict[str, bool] = {}
    for r in mrefs:
        if not r.node_id:
            continue
        nd = by_id.get(r.node_id)
        if nd is None:
            continue
        expected_node_types = ("video", "image") if r.role == "video" else ("audio",)
        if nd.node_type not in expected_node_types or r.key not in online_node_keys:
            continue
        nout = dict(nd.output or {})
        nurl = str(nout.get("url") or "").strip()
        if not nurl or (nd.node_type in ("video", "image") and _is_svg_output(nout)):
            continue

        obj_key = _extract_storage_object_key(nout, nurl, storage)
        norm_key = normalize_storage_object_key(obj_key) if obj_key else None
        is_internal = bool(norm_key) or (
            not nurl.startswith("data:") and is_internal_storage_url(nurl, storage=storage)
        )
        auth_ok = False
        if is_internal:
            if not norm_key:
                raise HTTPException(
                    status_code=403,
                    detail=f"节点「{nd.title or nd.id}」的内部存储路径无效",
                )
            if norm_key not in checked_keys:
                ok_local = await _is_local_object_key_authorized(
                    norm_key,
                    node=nd,
                    db=db,
                    requester_user_id=requester_user_id,
                )
                if not ok_local:
                    ok_local = await is_storage_object_key_authorized(
                        norm_key,
                        db=db,
                        requester_user_id=requester_user_id,
                        canvas_id=canvas_id,
                    )
                checked_keys[norm_key] = ok_local
            auth_ok = checked_keys[norm_key]
            if not auth_ok:
                raise HTTPException(
                    status_code=403,
                    detail=f"无权访问节点「{nd.title or nd.id}」的媒体存储对象",
                )

        ow = _safe_finite_float(nout.get("width"), 0.0)
        oh = _safe_finite_float(nout.get("height"), 0.0)
        authorized_media[nd.id] = {
            "url": nurl,
            "object_key": norm_key,
            "authorized_internal": auth_ok,
            "node_type": nd.node_type,
            "mime_type": str(nout.get("mime_type") or ""),
            "width": int(round(ow)) if ow > 0 else None,
            "height": int(round(oh)) if oh > 0 else None,
            "duration_sec": (
                None if nd.node_type == "image" else (_safe_finite_float(nout.get("duration"), 0.0) or None)
            ),
            "title": nd.title or nd.id,
        }

    ordered_vnodes = [by_id[vc.node_id] for vc in spec.video_clips if vc.node_id in by_id]
    first_thumb = ""
    fallback_pos: tuple[float, float] | None = None
    if ordered_vnodes:
        first_out = ordered_vnodes[0].output or {}
        first_thumb = str(
            first_out.get("thumbnail_url")
            or (first_out.get("url") if ordered_vnodes[0].node_type == "image" else "")
            or ""
        )
        pos_x = max(float(v.position_x) + float(v.width or 336.0) for v in ordered_vnodes) + 120.0
        pos_y = sum(float(v.position_y) for v in ordered_vnodes) / len(ordered_vnodes)
        fallback_pos = (pos_x, pos_y)

    reconciled_clips = []
    clips_changed = False
    for vc in spec.video_clips:
        nd = by_id.get(vc.node_id)
        if nd is not None and nd.node_type in ("image", "video") and vc.media_type != nd.node_type:
            reconciled_clips.append(vc.model_copy(update={"media_type": nd.node_type}, deep=True))
            clips_changed = True
        else:
            reconciled_clips.append(vc)
    if clips_changed:
        try:
            reconciled_spec = spec.model_copy(update={"video_clips": reconciled_clips}, deep=True)
            reconciled_spec, _ = normalize_timeline_spec(reconciled_spec)
            reconciled_spec, _ = resolve_timeline_anchors(reconciled_spec)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        reconciled_spec = spec

    return authorized_media, first_thumb, fallback_pos, reconciled_spec


@router.post("/{canvas_id}/timeline-render", status_code=202)
async def enqueue_canvas_timeline_render(
    canvas_id: str,
    payload: TimelineRenderRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Validate media integrity & revision, pre-authorize storage keys, and enqueue ARQ render job."""
    needs_edit = payload.quality != "proxy" and payload.save_mode != "export_only"
    if needs_edit:
        await get_editable_canvas(db, canvas_id, current_user.id)
    else:
        await get_accessible_canvas(db, canvas_id, current_user.id)

    spec = _parse_and_resolve_spec(payload.timeline_spec, exporting=True)

    target_nid = (payload.target_node_id or "").strip() or None
    if payload.quality != "proxy" and payload.save_mode == "update_node" and not target_nid:
        raise HTTPException(status_code=400, detail="update_node 模式需要提供 target_node_id")

    base_revision: int | None = None
    existing_title = ""
    if target_nid is not None:
        target_node = await db.get(CanvasNode, target_nid)
        if target_node is None or target_node.canvas_id != canvas_id:
            raise HTTPException(status_code=404, detail="目标成片节点不存在")
        if target_node.node_type != "video":
            raise HTTPException(status_code=400, detail="目标节点不是视频节点")
        cur_rev = _extract_node_timeline_revision(target_node.config) or 0
        expected = payload.expected_revision
        if expected is None and needs_edit and payload.save_mode == "update_node":
            expected = spec.revision
        if expected is not None and expected != cur_rev:
            return _revision_conflict_response(cur_rev, expected)
        base_revision = cur_rev
        existing_title = target_node.title or ""
        if (
            needs_edit
            and payload.save_mode == "update_node"
            and (conflict := _title_conflict(payload, existing_title, cur_rev))
        ):
            return conflict

    store = get_storage_provider()
    authorized_media, first_thumb, fallback_pos, spec = await _validate_and_preauthorize_timeline_media(
        db=db,
        canvas_id=canvas_id,
        requester_user_id=current_user.id,
        spec=spec,
        storage=store,
        reject_offline=True,
    )

    await release_readonly_tx(db)

    raw_explicit_title = (payload.title or "").strip()[:200]
    clean_title = raw_explicit_title or existing_title or "分镜精剪成片"
    worker_payload: dict[str, Any] = {
        "timeline_spec": spec_to_storage_dict(spec),
        "authorized_media": authorized_media,
        "target_node_id": target_nid,
        "base_revision": base_revision,
        "title": clean_title,
        "explicit_title": bool(raw_explicit_title),
        "expected_title": existing_title,
        "thumbnail_url_hint": first_thumb,
        "fallback_pos": list(fallback_pos) if fallback_pos is not None else None,
    }
    eff_save_mode: Literal["update_node", "new_node", "export_only"] = (
        "export_only" if payload.quality == "proxy" else payload.save_mode
    )
    try:
        state = await create_and_enqueue_timeline_job(
            canvas_id=canvas_id,
            user_id=current_user.id,
            kind="render",
            quality=payload.quality,
            save_mode=eff_save_mode,
            worker_payload=worker_payload,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=429,
            detail="您已有正在执行的同档位时间轴渲染任务，请等待完成或取消后再提交",
        ) from exc

    return JSONResponse(
        status_code=202,
        content={"job_id": state["job_id"], "status": "queued"},
    )


@router.get("/{canvas_id}/render-jobs/{job_id}")
async def get_canvas_timeline_render_job(
    canvas_id: str,
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await get_accessible_canvas(db, canvas_id, current_user.id)
    await release_readonly_tx(db)
    state = await get_timeline_job_state(job_id)
    if state is None or state.get("canvas_id") != canvas_id:
        raise HTTPException(status_code=404, detail="渲染任务不存在或已过期")
    if is_personal_timeline_job(state) and state.get("user_id") != current_user.id:
        raise HTTPException(status_code=403, detail="无权查看他人的个人导出或预览任务")
    return state


@router.post("/{canvas_id}/render-jobs/{job_id}/cancel")
async def cancel_canvas_timeline_render_job(
    canvas_id: str,
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    state = await get_timeline_job_state(job_id)
    if state is None or state.get("canvas_id") != canvas_id:
        raise HTTPException(status_code=404, detail="渲染任务不存在或已过期")

    is_job_owner = state.get("user_id") == current_user.id
    if not is_job_owner:
        if is_personal_timeline_job(state):
            raise HTTPException(status_code=403, detail="无权取消他人的个人导出或预览任务")
        can_edit, _ = await resolve_canvas_access(db, canvas, current_user.id)
        if not can_edit:
            raise HTTPException(status_code=403, detail="无权取消他人的渲染任务")

    await release_readonly_tx(db)
    await request_cancel_timeline_job(job_id)
    return {"ok": True}


@router.put("/{canvas_id}/nodes/{node_id}/timeline-draft")
async def save_node_timeline_draft(
    canvas_id: str,
    node_id: str,
    payload: TimelineDraftUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    spec = _parse_and_resolve_spec(payload.timeline_spec)
    # Manual edits and deletes also acquire the canvas before the node.
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, for_update=True)
    node = await db.scalar(
        select(CanvasNode)
        .where(
            CanvasNode.id == node_id,
            CanvasNode.canvas_id == canvas_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if node is None:
        raise HTTPException(status_code=404, detail="目标节点不存在")
    if node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持保存时间轴草稿")

    cur_cfg = dict(node.config or {})
    cur_rev = _extract_node_timeline_revision(cur_cfg) or 0
    expected = payload.expected_revision if payload.expected_revision is not None else spec.revision
    if expected != cur_rev:
        await release_readonly_tx(db)
        return _revision_conflict_response(cur_rev, expected)

    if conflict := _title_conflict(payload, node.title or "", cur_rev):
        return conflict
    new_rev = cur_rev + 1
    saved_spec = spec.model_copy(update={"revision": new_rev}, deep=True)
    cur_cfg["timeline_spec"] = spec_to_storage_dict(saved_spec)
    node.config = cur_cfg
    flag_modified(node, "config")
    if payload.title is not None and payload.title.strip():
        node.title = payload.title.strip()[:200]
    now_utc = datetime.now(UTC)
    node.updated_at = now_utc
    canvas.updated_at = now_utc
    await commit_edit(db, canvas_id, nodes=[node])
    serialized = serialize_node_for_sse(node)
    return {"node": serialized, "revision": new_rev}


@router.post("/{canvas_id}/timeline-draft")
async def create_canvas_timeline_draft_node(
    canvas_id: str,
    payload: TimelineDraftCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, for_update=True)
    spec = _parse_and_resolve_spec(payload.timeline_spec)
    saved_spec = (
        bump_revision(spec)
        if int(spec.revision) == 0
        else spec.model_copy(update={"revision": max(1, int(spec.revision))}, deep=True)
    )

    clean_title = (payload.title or "").strip()[:200] or "分镜成片草稿"
    # The canvas row is locked above. Resolve a lost creation response under the
    # same lock, without duplicating the node, its edges or collaboration events.
    if payload.operation_id:
        operation = f"lumen/draft/{canvas_id}/{current_user.id}/{payload.operation_id}"
        new_nid = "nod_" + uuid.uuid5(uuid.NAMESPACE_URL, operation).hex
        existing = await db.get(CanvasNode, new_nid)
        if existing is not None:
            if existing.canvas_id != canvas_id or existing.node_type != "video":
                raise HTTPException(400, "草稿标识不可用")
            cfg = existing.config or {}
            if existing.title != clean_title or cfg.get("timeline_spec") != spec_to_storage_dict(saved_spec):
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "草稿已创建，当前内容有变化，请核对后再保存",
                        "draft_node_id": existing.id,
                        "current_title": existing.title,
                        "current_revision": _extract_node_timeline_revision(cfg) or 0,
                    },
                )
            return {"node": serialize_node_for_sse(existing), "revision": int(saved_spec.revision)}
    else:
        new_nid = generate_id("nod")

    candidate_src_ids: list[str] = []
    video_src_ids: list[str] = []
    for vc in saved_spec.video_clips:
        if vc.node_id and vc.node_id not in video_src_ids:
            video_src_ids.append(vc.node_id)
        if vc.node_id and vc.node_id not in candidate_src_ids:
            candidate_src_ids.append(vc.node_id)
    for mref in collect_timeline_media_refs(saved_spec):
        if mref.node_id and mref.node_id not in candidate_src_ids:
            candidate_src_ids.append(mref.node_id)
    if (
        saved_spec.subtitle is not None
        and saved_spec.subtitle.source_node_id
        and saved_spec.subtitle.source_node_id not in candidate_src_ids
    ):
        candidate_src_ids.append(saved_spec.subtitle.source_node_id)

    live_by_id: dict[str, CanvasNode] = {}
    if candidate_src_ids:
        rows = list(
            (
                await db.scalars(
                    select(CanvasNode).where(
                        CanvasNode.canvas_id == canvas_id,
                        CanvasNode.id.in_(candidate_src_ids),
                    )
                )
            ).all()
        )
        live_by_id = {n.id: n for n in rows}

    live_videos = [live_by_id[vid] for vid in video_src_ids if vid in live_by_id]
    if live_videos:
        pos_x = max(float(v.position_x) + float(v.width or 336.0) for v in live_videos) + 120.0
        pos_y = sum(float(v.position_y) for v in live_videos) / len(live_videos)
    else:
        pos_x, pos_y = 420.0, 220.0

    layout = compute_timeline_layout(saved_spec)
    eff_ratio = saved_spec.canvas_ratio if saved_spec.canvas_ratio in SUPPORTED_CANVAS_RATIOS else "16:9"
    card_w, card_h = _estimate_node_dimensions("video", {"ratio": eff_ratio})
    existing = list(
        await db.scalars(
            select(CanvasNode)
            .where(CanvasNode.canvas_id == canvas_id)
            .options(
                load_only(
                    CanvasNode.id,
                    CanvasNode.node_type,
                    CanvasNode.position_x,
                    CanvasNode.position_y,
                    CanvasNode.width,
                    CanvasNode.height,
                    CanvasNode.config,
                )
            )
        )
    )
    pos_x, pos_y = _find_non_overlapping_pos(pos_x, pos_y, existing, w=card_w, h=card_h, prefer_axis="column")
    prompt_desc = f"时间轴成片工程草稿（共 {len(saved_spec.video_clips)} 镜）"

    node = CanvasNode(
        id=new_nid,
        canvas_id=canvas_id,
        node_type="video",
        title=clean_title,
        status="idle",
        execution_mode="manual",
        position_x=pos_x,
        position_y=pos_y,
        width=card_w,
        height=card_h,
        config=build_timeline_node_config(
            saved_spec,
            ratio=eff_ratio,
            resolution=saved_spec.resolution,
            duration_sec=layout.total_duration_sec,
            prompt_desc=prompt_desc,
        ),
        output={},
        summary=f"成片草稿 ({len(saved_spec.video_clips)} 镜 · {round(layout.total_duration_sec, 1)}s)",
        version=1,
    )
    db.add(node)

    created_edges: list[CanvasEdge] = []
    for src_id in candidate_src_ids:
        if src_id not in live_by_id or src_id == new_nid:
            continue
        edge = CanvasEdge(
            id=generate_id("edg"),
            canvas_id=canvas_id,
            source_node_id=src_id,
            target_node_id=new_nid,
        )
        db.add(edge)
        created_edges.append(edge)

    canvas.updated_at = datetime.now(UTC)
    await commit_edit(db, canvas_id, nodes=[node], edges=created_edges)
    serialized = serialize_node_for_sse(node)
    return {"node": serialized, "revision": int(saved_spec.revision)}


@router.get("/{canvas_id}/nodes/{node_id}/media-anchors")
async def get_canvas_node_media_anchors(
    canvas_id: str,
    node_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await get_accessible_canvas(db, canvas_id, current_user.id)
    node = await db.get(CanvasNode, node_id)
    if node is None or node.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="节点不存在")
    if node.node_type not in ("video", "audio"):
        raise HTTPException(status_code=400, detail="仅视频或音频节点支持提取波形与时间锚点")

    nout = dict(node.output or {})
    nurl = str(nout.get("url") or "").strip()
    if not nurl or (node.node_type == "video" and _is_svg_output(nout)):
        raise HTTPException(status_code=400, detail="该节点尚未生成可用媒体文件")

    store = get_storage_provider()
    obj_key = _extract_storage_object_key(nout, nurl, store)
    norm_key = normalize_storage_object_key(obj_key) if obj_key else None
    is_internal = bool(norm_key) or (not nurl.startswith("data:") and is_internal_storage_url(nurl, storage=store))
    auth_internal = False
    if is_internal:
        if not norm_key:
            raise HTTPException(status_code=403, detail="无权访问该节点的媒体文件")
        ok_auth = await _is_local_object_key_authorized(
            norm_key,
            node=node,
            db=db,
            requester_user_id=current_user.id,
        )
        if not ok_auth:
            ok_auth = await is_storage_object_key_authorized(
                norm_key,
                db=db,
                requester_user_id=current_user.id,
                canvas_id=canvas_id,
            )
        if not ok_auth:
            raise HTTPException(status_code=403, detail="无权访问该节点的媒体文件")
        auth_internal = True

    kind: Literal["audio", "video"] = "video" if node.node_type == "video" else "audio"
    cache_key_src = norm_key or nurl

    await release_readonly_tx(db)

    cached = await get_cached_media_anchors(kind=kind, cache_key_src=cache_key_src)
    if cached is not None:
        return cached

    default_ext = ".mp4" if kind == "video" else ".mp3"
    mime_hint = str(nout.get("mime_type") or "").strip()
    if mime_hint:
        default_ext = mimetypes.guess_extension(mime_hint) or default_ext

    with tempfile.TemporaryDirectory(prefix="lumen_node_anchors_") as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        try:
            media_p = await load_studio_media_to_path(
                nurl,
                tmpdir,
                filename_prefix="src_media",
                default_ext=default_ext,
                storage=store,
                object_key=norm_key,
                max_bytes=ROUGH_CUT_MAX_BYTES,
                authorized_internal=auth_internal,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail="无法加载该节点的媒体文件") from exc

        if not media_p.is_file():
            raise HTTPException(status_code=400, detail="无法加载该节点的媒体文件")

        try:
            return await get_media_anchors_for_path(
                media_p,
                kind=kind,
                cache_key_src=cache_key_src,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _alignment_sources(db: AsyncSession, canvas_id: str, ids: list[str]) -> dict[str, Any]:
    """Read just the current file identities for one alignment, never the source histories."""
    rows = await db.execute(
        select(CanvasNode.id, CanvasNode.node_type, CanvasNode.output).where(
            CanvasNode.canvas_id == canvas_id,
            CanvasNode.id.in_(set(ids)),
            CanvasNode.node_type.in_(("video", "image", "audio")),
        )
    )
    fields = ("active_version", "active_version_id", "asset_id", "object_key", "url", "mime_type", "duration")
    return {
        row.id: {"node_type": row.node_type, "output": {k: row.output[k] for k in fields if k in row.output}}
        for row in rows
        if isinstance(row.output, dict)
    }


@router.get("/{canvas_id}/nodes/{node_id}/timeline")
async def get_canvas_node_timeline_snapshot(
    canvas_id: str,
    node_id: str,
    version: int | None = Query(default=None, ge=1),
    source_id: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Query(
        default=None, max_length=MAX_VIDEO_CLIPS + MAX_VOICE_CLIPS + MAX_SFX_CLIPS + 1
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if source_id:
        if version is not None:
            raise HTTPException(status_code=400, detail="对齐素材时只能核对当前工程")
        await get_editable_canvas(db, canvas_id, current_user.id)
    else:
        await get_accessible_canvas(db, canvas_id, current_user.id)
    node = await db.get(CanvasNode, node_id)
    if node is None or node.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="节点不存在")

    nout = dict(node.output or {})
    ncfg = dict(node.config or {})
    active_ver = _extract_node_active_version(nout)
    versions = [v for v in list(nout.get("versions") or []) if isinstance(v, dict)]

    if version is None:
        cfg_spec = ncfg.get("timeline_spec")
        if not isinstance(cfg_spec, dict) and active_ver is not None:
            matched = next(
                (
                    v
                    for v in reversed(versions)
                    if isinstance(v.get("version"), int)
                    and not isinstance(v.get("version"), bool)
                    and v.get("version") == active_ver
                ),
                None,
            )
            if matched is not None:
                cfg_spec = matched.get("timeline_spec")
        if not isinstance(cfg_spec, dict):
            raise HTTPException(status_code=404, detail="该节点尚未包含时间轴工程数据")
        snapshot = {"title": node.title, "timeline_spec": cfg_spec, "version": active_ver}
        if source_id:
            snapshot["alignment_sources"] = await _alignment_sources(db, canvas_id, source_id)
        return snapshot

    matched_ver = next(
        (
            v
            for v in reversed(versions)
            if (
                (
                    isinstance(v.get("version"), int)
                    and not isinstance(v.get("version"), bool)
                    and v.get("version") == version
                )
                or (
                    isinstance(v.get("version"), str)
                    and v["version"].strip().isdigit()
                    and int(v["version"].strip()) == version
                )
            )
        ),
        None,
    )
    if matched_ver is None:
        raise HTTPException(status_code=404, detail=f"未找到版本 v{version}")

    snap = matched_ver.get("timeline_spec")
    if isinstance(snap, dict):
        return {"timeline_spec": snap, "version": version}
    if active_ver == version and isinstance(ncfg.get("timeline_spec"), dict):
        return {"timeline_spec": ncfg["timeline_spec"], "version": version}
    raise HTTPException(status_code=404, detail=f"版本 v{version} 不包含时间轴快照")


@router.post("/{canvas_id}/timeline-export-project")
async def export_canvas_timeline_project(
    canvas_id: str,
    payload: TimelineExportProjectRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await get_accessible_canvas(db, canvas_id, current_user.id)
    # Both bundle and standalone exports include the SRT, even when preview subtitles are hidden.
    spec = _parse_and_resolve_spec(payload.timeline_spec, exporting=True, srt=True)

    if payload.format == "srt":
        await release_readonly_tx(db)
        cues = spec.subtitle.cues if (spec.subtitle is not None and spec.subtitle.cues) else []
        srt_text = serialize_cues_to_srt(cues)
        return Response(
            content=srt_text.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="subtitles.srt"',
            },
        )

    store = get_storage_provider()
    # FCPXML supports `<gap>` placeholders for offline video clips, so allow offline refs (`reject_offline=False`)
    # while still strictly pre-authorizing every existing canvas node's internal storage key!
    authorized_media, _, _, spec = await _validate_and_preauthorize_timeline_media(
        db=db,
        canvas_id=canvas_id,
        requester_user_id=current_user.id,
        spec=spec,
        storage=store,
        reject_offline=False,
    )
    await release_readonly_tx(db)

    clean_title = (payload.title or "").strip()[:200] or "Lumen 成片工程"
    try:
        state = await create_and_enqueue_timeline_job(
            canvas_id=canvas_id,
            user_id=current_user.id,
            kind="bundle",
            quality="final",
            save_mode="export_only",
            worker_payload={
                "timeline_spec": spec_to_storage_dict(spec),
                "authorized_media": authorized_media,
                "title": clean_title,
            },
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=429,
            detail="您已有正在执行的工程包导出任务，请等待完成或取消后再提交",
        ) from exc

    return JSONResponse(
        status_code=202,
        content={"job_id": state["job_id"], "status": "queued"},
    )
