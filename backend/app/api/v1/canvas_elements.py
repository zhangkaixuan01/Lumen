"""Canvas Node, Edge, and Thread CRUD endpoints under `/canvases`."""

from __future__ import annotations

import contextlib
import copy
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.model_policy import clamp_video_params_for_model
from app.agents.ops.edge_rules import normalize_edge_slot
from app.api.deps import (
    can_manage_canvas,
    cancel_agent_run_in_tx,
    flush_pending_user_revocations,
    get_accessible_canvas,
    get_editable_canvas,
)
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.media_versions import activate_version, split_version_snapshot, unique_version
from app.core.model_catalog import normalize_node_model_spec
from app.core.security import get_current_user
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasDeletion, CanvasEdge, CanvasNode
from app.models.thread import Message, Thread
from app.models.user import User
from app.schemas.canvas import (
    BatchNodeDeleteRequest,
    BatchNodeDeleteResponse,
    BatchNodePatchRequest,
    BatchNodePatchResponse,
    ConnectionChanges,
    EdgeCreate,
    EdgeRead,
    EdgeUpdate,
    MessageRead,
    NodeCreate,
    NodeRead,
    NodeUpdate,
    RestoreNodesRequest,
    ThreadCreate,
    ThreadRead,
    ThreadUpdate,
)
from app.services.canvas_deletion import check_deletion, detach_deleted_frames
from app.services.canvas_edits import (
    archive_deletion,
    assert_expected_fields,
    check_frame_slots,
    commit_edit,
    restore_deletions,
)
from app.services.library_ops import (
    get_user_team_ids,
    is_asset_owner,
    is_team_asset_visible,
)
from app.services.run_cancellation import lock_active_runs
from app.services.task_cancellation import cancel_deleted_targets, lock_target_runs
from app.services.timeline_spec import (
    normalize_timeline_spec,
    resolve_timeline_anchors,
    spec_to_storage_dict,
    strip_timeline_snapshots,
)


async def _capture_origin(
    db: AsyncSession = Depends(get_db), x_canvas_origin: str | None = Header(default=None, max_length=80)
):
    db.info["canvas_origin"] = x_canvas_origin


router = APIRouter(prefix="/canvases", tags=["canvas-elements"], dependencies=[Depends(_capture_origin)])

_MAX_NODE_VERSIONS = 20


def _is_postgres(db: AsyncSession) -> bool:
    return db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"


def _group_nodes_filter(is_pg: bool) -> Any:
    """SQL predicate matching group nodes (`node_type == 'group'` OR `config.is_group == true`)."""
    if is_pg:
        return or_(
            CanvasNode.node_type == "group",
            CanvasNode.config.op("->>")("is_group") == "true",
        )
    is_grp_expr = func.json_extract(CanvasNode.config, "$.is_group")
    return or_(
        CanvasNode.node_type == "group",
        is_grp_expr == 1,
        is_grp_expr == "true",
    )


async def _safe_set_task_cancelled(task_id: str) -> None:
    if not task_id:
        return
    try:
        from app.core import redis as _redis_mod

        fn = getattr(_redis_mod, "set_task_cancelled", None)
        if fn is not None:
            await fn(task_id)
    except Exception:
        pass


def _coerce_int_version(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return int(s)
    return None


def _version_entry_key(v: dict[str, Any]) -> str | None:
    vid = v.get("id")
    if vid is not None and str(vid).strip():
        return f"id:{str(vid).strip()}"
    ver = _coerce_int_version(v.get("version"))
    if ver is not None:
        return f"ver:{ver}"
    raw_ver = v.get("version")
    if raw_ver is not None and not isinstance(raw_ver, bool):
        return f"ver:{raw_ver}"
    asset_id = v.get("asset_id")
    if asset_id is not None and str(asset_id).strip():
        return f"ast:{str(asset_id).strip()}"
    created_at = v.get("created_at")
    if created_at is not None and str(created_at).strip():
        return f"ts:{str(created_at).strip()}"
    return None


def _normalize_validated_timeline_spec_dict(node_type: str, raw_ts: Any) -> dict[str, Any]:
    if node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持 timeline_spec 配置")
    if not isinstance(raw_ts, dict):
        raise HTTPException(status_code=400, detail="时间轴数据格式无效：需要 JSON 对象")
    try:
        norm_spec, _ = normalize_timeline_spec(raw_ts)
        norm_spec, _ = resolve_timeline_anchors(norm_spec)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return spec_to_storage_dict(norm_spec)


def _sanitize_unmatched_version_entry(v: dict[str, Any]) -> dict[str, Any]:
    out = dict(v)
    out.pop("rendered_revision", None)
    if not isinstance(out.get("timeline_spec"), dict):
        out.pop("has_timeline_spec", None)
        if "timeline_spec" in out:
            out.pop("timeline_spec", None)
    else:
        out.pop("has_timeline_spec", None)
    return out


def _preserve_version_timeline_snapshot(
    existing_ev: dict[str, Any],
    merged_or_incoming: dict[str, Any],
) -> dict[str, Any]:
    """Preserve server-only `timeline_spec` dict when incoming version lacks it (e.g. stripped client echo)."""
    out = dict(merged_or_incoming)
    out.pop("rendered_revision", None)
    existing_snap = existing_ev.get("timeline_spec")
    if isinstance(existing_snap, dict) and not isinstance(out.get("timeline_spec"), dict):
        out["timeline_spec"] = existing_snap
    out.pop("has_timeline_spec", None)
    if "timeline_spec" in out and not isinstance(out.get("timeline_spec"), dict):
        out.pop("timeline_spec", None)
    return out


def _node_read_stripped(node: CanvasNode) -> NodeRead:
    nr = NodeRead.model_validate(node)
    if isinstance(nr.output, dict):
        nr.output = strip_timeline_snapshots(nr.output)
    return nr


def _merge_node_output(existing_output: dict[str, Any] | None, incoming_output: dict[str, Any]) -> dict[str, Any]:
    """Merge node `output` while preserving historical versions unless `_replace_versions=True`."""
    cur = dict(existing_output or {})
    patch = dict(incoming_output)
    replace_versions = bool(patch.pop("_replace_versions", False))
    for meta_key in ("versions_trimmed", "versions_count", "versions_max_version"):
        cur.pop(meta_key, None)
        patch.pop(meta_key, None)

    cur_active_ver = _coerce_int_version(cur.get("active_version"))
    remapped_versions: dict[int, int] = {}

    if "versions" in patch and isinstance(patch["versions"], list):
        incoming_versions = [dict(v) for v in patch["versions"] if isinstance(v, dict)]
        existing_versions = [dict(v) for v in list(cur.get("versions") or []) if isinstance(v, dict)]
        if replace_versions:
            ex_by_key: dict[str, dict[str, Any]] = {}
            ex_by_ver: dict[int, dict[str, Any]] = {}
            for ev in existing_versions:
                ek = _version_entry_key(ev)
                if ek is not None:
                    ex_by_key[ek] = ev
                ev_v = _coerce_int_version(ev.get("version"))
                if ev_v is not None:
                    ex_by_ver[ev_v] = ev
            restored_incoming: list[dict[str, Any]] = []
            for iv in incoming_versions:
                ik = _version_entry_key(iv)
                iv_v = _coerce_int_version(iv.get("version"))
                matched_ev = (
                    ex_by_key.get(ik)
                    if (ik is not None and ik in ex_by_key)
                    else (ex_by_ver.get(iv_v) if iv_v is not None else None)
                )
                if matched_ev is not None:
                    iv = _preserve_version_timeline_snapshot(matched_ev, iv)
                else:
                    iv = _sanitize_unmatched_version_entry(iv)
                restored_incoming.append(iv)
            patch["versions"] = restored_incoming[-_MAX_NODE_VERSIONS:]
        else:
            merged_versions: list[dict[str, Any]] = list(existing_versions)
            index_by_key: dict[str, int] = {}
            index_by_ver: dict[int, int] = {}
            max_existing_ver = 0
            for idx, ev in enumerate(merged_versions):
                k = _version_entry_key(ev)
                if k is not None:
                    index_by_key[k] = idx
                ev_ver = _coerce_int_version(ev.get("version"))
                if ev_ver is not None:
                    index_by_ver[ev_ver] = idx
                    if ev_ver > max_existing_ver:
                        max_existing_ver = ev_ver
            if max_existing_ver < len(merged_versions):
                max_existing_ver = len(merged_versions)

            for iv in incoming_versions:
                k = _version_entry_key(iv)
                iv_ver = _coerce_int_version(iv.get("version"))
                matched_by_id = bool(k is not None and k.startswith("id:") and k in index_by_key)
                pos: int | None = None
                if k is not None and k in index_by_key:
                    pos = index_by_key[k]
                elif iv_ver is not None and iv_ver in index_by_ver:
                    pos = index_by_ver[iv_ver]

                if pos is not None:
                    ev = merged_versions[pos]
                    iv_ts = str(iv.get("created_at") or "").strip()
                    ev_ts = str(ev.get("created_at") or "").strip()
                    iv_id = str(iv.get("id") or "").strip()
                    ev_id = str(ev.get("id") or "").strip()
                    is_version_collision = (not matched_by_id) and (
                        (bool(iv_id) and bool(ev_id) and iv_id != ev_id)
                        or (bool(iv_ts) and bool(ev_ts) and iv_ts != ev_ts)
                        or any(
                            bool(str(iv.get(f) or "").strip())
                            and bool(str(ev.get(f) or "").strip())
                            and str(iv.get(f) or "").strip() != str(ev.get(f) or "").strip()
                            for f in ("url", "asset_id", "text")
                        )
                    )
                    if is_version_collision:
                        iv = _sanitize_unmatched_version_entry(iv)
                        new_ver = max_existing_ver + 1
                        max_existing_ver = new_ver
                        iv["version"] = new_ver
                        if iv_ver is not None:
                            remapped_versions[iv_ver] = new_ver
                        new_pos = len(merged_versions)
                        merged_versions.append(iv)
                        new_k = _version_entry_key(iv)
                        if new_k is not None:
                            index_by_key[new_k] = new_pos
                        index_by_ver[new_ver] = new_pos
                    else:
                        merged_ev = _preserve_version_timeline_snapshot(ev, {**ev, **iv})
                        merged_versions[pos] = merged_ev
                        merged_k = _version_entry_key(merged_ev)
                        if merged_k is not None:
                            index_by_key[merged_k] = pos
                        merged_ver = _coerce_int_version(merged_ev.get("version"))
                        if merged_ver is not None:
                            index_by_ver[merged_ver] = pos
                            if merged_ver > max_existing_ver:
                                max_existing_ver = merged_ver
                elif k is not None:
                    iv = _sanitize_unmatched_version_entry(iv)
                    new_pos = len(merged_versions)
                    index_by_key[k] = new_pos
                    if iv_ver is not None:
                        index_by_ver[iv_ver] = new_pos
                        if iv_ver > max_existing_ver:
                            max_existing_ver = iv_ver
                    merged_versions.append(iv)
                else:
                    iv = _sanitize_unmatched_version_entry(iv)
                    if iv not in merged_versions:
                        merged_versions.append(iv)

            patch["versions"] = merged_versions[-_MAX_NODE_VERSIONS:]

    if remapped_versions:
        old_av = _coerce_int_version(patch.get("active_version"))
        if old_av is not None and old_av in remapped_versions:
            patch["active_version"] = remapped_versions[old_av]

    merged = {**cur, **patch}
    next_active_ver = _coerce_int_version(merged.get("active_version"))
    if "active_version" in patch and next_active_ver is not None:
        final_versions = [v for v in list(merged.get("versions") or []) if isinstance(v, dict)]
        matched = next(
            (v for v in reversed(final_versions) if _coerce_int_version(v.get("version")) == next_active_ver),
            None,
        )
        if matched is not None:
            matched_id = str(matched.get("id") or "").strip()
            if matched_id:
                merged["active_version_id"] = matched_id
            else:
                merged.pop("active_version_id", None)
        elif next_active_ver != cur_active_ver or bool(remapped_versions) or patch.get("active_version_id") is None:
            merged.pop("active_version_id", None)
    elif "active_version_id" in patch and patch.get("active_version_id") is None:
        merged.pop("active_version_id", None)

    return merged


_NULLABLE_NODE_PATCH_FIELDS = frozenset({"width", "height"})


def _save_active_text(output: dict[str, Any], fallback_version: int | None) -> None:
    versions = output.get("versions")
    if not isinstance(versions, list) or not versions:
        return
    active = _coerce_int_version(output.get("active_version"))
    key = str(output.get("active_version_id") or "").strip()
    if active is None and not key:
        active = fallback_version
    for index in range(len(versions) - 1, -1, -1):
        item = versions[index]
        if not isinstance(item, dict):
            continue
        if active is not None and _coerce_int_version(item.get("version")) != active:
            continue
        if key and active is None and str(item.get("id") or "").strip() != key:
            continue
        # Copy only the edited entry. Older clients can leave an obsolete ID
        # paired with the correct active number, just as in slim bootstraps.
        new_versions = list(versions)
        new_versions[index] = {**item, "text": output["text"]}
        output["versions"] = new_versions
        if item.get("id"):
            output["active_version_id"] = item["id"]
        else:
            output.pop("active_version_id", None)
        return
    raise HTTPException(409, "正文版本已变更，请同步后重试")


def _validate_initial_upload_undo(node: CanvasNode, previous: Any, updates: dict[str, Any]) -> None:
    """Only a matching, single imported version may be cleared by history."""
    output = node.output or {}
    versions = output.get("versions")
    if (
        not isinstance(previous, dict)
        or updates.get("output") != {}
        or updates.get("status") != "idle"
        or (node.config or {}).get("locked")
        or node.status not in {"idle", "done", "failed"}
        or output.get("active_version") != 1
        or not isinstance(versions, list)
        or len(versions) != 1
        or not isinstance(versions[0], dict)
        or versions[0].get("source") != "upload"
        or versions[0].get("version") != 1
    ):
        raise HTTPException(409, "无法撤销首次导入，请同步最新内容后重试")
    # A rapid undo may still hold the optimistic view. Ignore only display
    # counters and the fields projected by activate_version on first import.
    reviewed = dict(previous)
    for key in ("versions_trimmed", "versions_count", "versions_max_version"):
        reviewed.pop(key, None)
    if reviewed.get("active_version_id") is None:
        reviewed.pop("active_version_id", None)
    if "prompt" in versions[0]:
        reviewed.setdefault("prompt", versions[0]["prompt"])
    if reviewed.get("is_draft") is False and "is_draft" not in versions[0]:
        reviewed.pop("is_draft")
    if reviewed != output:
        raise HTTPException(409, "导入内容已变化，请同步最新内容后重试")


def _apply_node_patch_updates(node: CanvasNode, updates: dict[str, Any]) -> bool:
    """Apply node patch fields safely, skipping `None` on non-nullable columns."""
    changed = False
    expected = dict(updates.pop("expected", None) or {})
    undo_upload = "initial_upload" in expected
    if undo_upload:
        _validate_initial_upload_undo(node, expected.pop("initial_upload"), updates)
    assert_expected_fields(node, expected)
    locked = bool((node.config or {}).get("locked"))
    expected_revision = updates.pop("expected_revision", None)
    explicit_timeline_spec_in_cfg = False
    if "config" in updates:
        raw_cfg = updates.pop("config")
        if raw_cfg is not None:
            cfg_patch = dict(raw_cfg)
            explicit_timeline_spec_in_cfg = "timeline_spec" in cfg_patch
            if cfg_patch.get("timeline_spec") is not None:
                cfg_patch["timeline_spec"] = _normalize_validated_timeline_spec_dict(
                    node.node_type,
                    cfg_patch["timeline_spec"],
                )
            if explicit_timeline_spec_in_cfg:
                current = (node.config or {}).get("timeline_spec")
                incoming = cfg_patch.get("timeline_spec")
                if (
                    current
                    and current != incoming
                    and (
                        not incoming
                        or expected_revision != current.get("revision")
                        or incoming.get("revision", 0) <= current.get("revision", 0)
                    )
                ):
                    raise HTTPException(409, "时间轴已更新，请重新打开最新草稿")
            merged_cfg = {**dict(node.config or {}), **cfg_patch}
            if node.node_type != "group" and not bool(merged_cfg.get("is_group")):
                if "model" in cfg_patch:
                    merged_cfg.pop("model_source", None)
                    raw_patch_m = cfg_patch.get("model")
                    if raw_patch_m is None or not str(raw_patch_m).strip():
                        merged_cfg["model"] = None
                    else:
                        norm_m, m_err = normalize_node_model_spec(node.node_type, raw_patch_m)
                        if m_err is not None:
                            raise HTTPException(status_code=400, detail=m_err)
                        merged_cfg["model"] = norm_m
                if (
                    node.node_type == "video"
                    and merged_cfg.get("model")
                    and isinstance(merged_cfg.get("params"), dict)
                    and ("model" in cfg_patch or "params" in cfg_patch)
                ):
                    clamped_params = dict(merged_cfg["params"])
                    clamp_video_params_for_model(str(merged_cfg["model"]), clamped_params)
                    merged_cfg["params"] = clamped_params
            node.config = merged_cfg
            flag_modified(node, "config")
            changed = True
    if "output" in updates:
        raw_out = updates.pop("output")
        if raw_out is not None:
            prev_out = dict(node.output or {})
            prev_active_ver = _coerce_int_version(prev_out.get("active_version"))
            prev_active_vid = str(prev_out.get("active_version_id") or "").strip() or None

            # A selection must name one existing version. Never fall back to the
            # previous active number if a stale ID has disappeared from history.
            if raw_out and raw_out.keys() <= {"active_version", "active_version_id"}:
                selected_id = str(raw_out.get("active_version_id") or "").strip()
                selected_num = _coerce_int_version(raw_out.get("active_version"))
                if selected_id or selected_num is not None:
                    candidates = [
                        v
                        for v in prev_out.get("versions") or []
                        if isinstance(v, dict)
                        and (not selected_id or str(v.get("id") or "").strip() == selected_id)
                        and (selected_num is None or _coerce_int_version(v.get("version")) == selected_num)
                    ]
                    if len(candidates) != 1:
                        raise HTTPException(409, "目标版本已不可用，请同步后重试")
                    number = _coerce_int_version(candidates[0].get("version"))
                    if number is None or unique_version(prev_out, number) is not candidates[0]:
                        raise HTTPException(409, "目标版本信息冲突，请同步后重试")
                    raw_out = dict(raw_out)
                    raw_out["active_version"] = number
            merged_out = {} if undo_upload else _merge_node_output(node.output, raw_out)
            next_active_ver = _coerce_int_version(merged_out.get("active_version"))
            next_active_vid = str(merged_out.get("active_version_id") or "").strip() or None
            switched_active = ("active_version" in raw_out or "active_version_id" in raw_out) and (
                (next_active_ver is not None and next_active_ver != prev_active_ver)
                or (next_active_vid is not None and next_active_vid != prev_active_vid)
            )
            if switched_active and locked:
                raise HTTPException(409, "节点已锁定，请先解锁再切换版本")
            if switched_active:
                final_versions = [v for v in list(merged_out.get("versions") or []) if isinstance(v, dict)]
                matched_ver: dict[str, Any] | None = None
                if next_active_vid and "active_version" not in raw_out:
                    matched_ver = next(
                        (v for v in reversed(final_versions) if str(v.get("id") or "").strip() == next_active_vid),
                        None,
                    )
                if matched_ver is None and next_active_ver is not None:
                    matched_ver = next(
                        (
                            v
                            for v in reversed(final_versions)
                            if _coerce_int_version(v.get("version")) == next_active_ver
                        ),
                        None,
                    )
                if matched_ver is None and next_active_vid:
                    matched_ver = next(
                        (v for v in reversed(final_versions) if str(v.get("id") or "").strip() == next_active_vid),
                        None,
                    )
                if matched_ver is None and "versions" not in raw_out:
                    raise HTTPException(409, "目标版本已不可用，请同步后重试")
                if matched_ver is not None:
                    if next_active_ver is None or "active_version" not in raw_out:
                        mv_num = _coerce_int_version(matched_ver.get("version"))
                        if mv_num is not None:
                            merged_out["active_version"] = mv_num
                    # Check caches against the actual previous media, even
                    # when a full upload patch already overwrote the URL.
                    merged_out["url"] = prev_out.get("url")
                    number = _coerce_int_version(matched_ver.get("version"))
                    new_config = activate_version(merged_out, matched_ver, number, node.config or {})
                    if new_config != (node.config or {}):
                        node.config = new_config
                    if number is not None:
                        node.version = number
                    snap = matched_ver.get("timeline_spec")
                    if (not explicit_timeline_spec_in_cfg) and isinstance(snap, dict):
                        cur_cfg = dict(node.config or {})
                        cur_ts = cur_cfg.get("timeline_spec")
                        cur_rev = (
                            int(cur_ts.get("revision") or 0)
                            if isinstance(cur_ts, dict)
                            and isinstance(cur_ts.get("revision"), int)
                            and not isinstance(cur_ts.get("revision"), bool)
                            else 0
                        )
                        snap_rev = (
                            int(snap.get("revision") or 0)
                            if isinstance(snap.get("revision"), int) and not isinstance(snap.get("revision"), bool)
                            else 0
                        )
                        restored_spec = copy.deepcopy(snap)
                        restored_spec["revision"] = max(cur_rev, snap_rev) + 1
                        cur_cfg["timeline_spec"] = restored_spec
                        node.config = cur_cfg
                        flag_modified(node, "config")

            if node.node_type == "text" and "text" in raw_out and not switched_active:
                _save_active_text(merged_out, node.version)
            node.output = merged_out
            flag_modified(node, "output")
            changed = True

    for field_name, value in updates.items():
        if value is None and field_name not in _NULLABLE_NODE_PATCH_FIELDS:
            continue
        setattr(node, field_name, value)
        changed = True
    return changed


@router.post("/{canvas_id}/threads", response_model=ThreadRead, status_code=status.HTTP_201_CREATED)
async def create_canvas_thread(
    canvas_id: str,
    payload: ThreadCreate | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ThreadRead:
    """Create a new general conversation thread inside the active canvas."""
    canvas = await get_editable_canvas(db, canvas_id, current_user.id)

    custom_title = (payload.title or "").strip() if payload else ""
    if custom_title:
        resolved_title = custom_title
    else:
        existing_titles = set(
            (
                await db.scalars(select(Thread.title).where(Thread.canvas_id == canvas_id, Thread.role == "general"))
            ).all()
        )
        if "新对话" not in existing_titles:
            resolved_title = "新对话"
        else:
            idx = 2
            while f"新对话 {idx}" in existing_titles:
                idx += 1
            resolved_title = f"新对话 {idx}"

    new_thread = Thread(
        canvas_id=canvas_id,
        role="general",
        title=resolved_title,
    )
    db.add(new_thread)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(new_thread)
    return ThreadRead.model_validate(new_thread)


@router.patch("/{canvas_id}/threads/{thread_id}", response_model=ThreadRead)
async def update_canvas_thread(
    canvas_id: str,
    thread_id: str,
    payload: ThreadUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ThreadRead:
    """Rename a conversation thread inside a canvas."""
    canvas = await get_editable_canvas(db, canvas_id, current_user.id)

    thread = await db.get(Thread, thread_id)
    if thread is None or thread.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="会话不存在")

    clean_title = payload.title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="会话名称不能为空")

    thread.title = clean_title
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(thread)
    return ThreadRead.model_validate(thread)


@router.delete("/{canvas_id}/threads/{thread_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_canvas_thread(
    canvas_id: str,
    thread_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a non-reception conversation thread inside a canvas."""
    import app.api.v1.canvases as _canvases_api

    canvas = await get_editable_canvas(db, canvas_id, current_user.id)

    thread = await db.get(Thread, thread_id)
    if thread is None or thread.canvas_id != canvas_id:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if thread.role == "reception_desk":
        raise HTTPException(status_code=400, detail="默认主对话不可删除")

    active_runs = await lock_active_runs(db, [canvas_id], thread_id=thread_id)
    if active_runs:
        has_foreign_run = any(
            ((ar.state or {}).get("run_config") or {}).get("requester_user_id") not in (None, "", current_user.id)
            for ar in active_runs
        )
        if has_foreign_run and not await can_manage_canvas(db, canvas, current_user.id):
            raise HTTPException(
                status_code=409,
                detail="当前对话有其他协作者的任务正在执行中，无法删除",
            )
    cancel_events: list[CanvasEvent] = []
    for ar in active_runs:
        cancel_events.extend(
            await cancel_agent_run_in_tx(
                db,
                ar,
                reason="thread_deleted",
                actor_user_id=current_user.id,
            )
        )

    await db.delete(thread)
    c_settings = dict(canvas.settings or {})
    t_summaries = c_settings.get("thread_summaries")
    if isinstance(t_summaries, dict) and thread_id in t_summaries:
        t_summaries_copy = dict(t_summaries)
        t_summaries_copy.pop(thread_id, None)
        c_settings["thread_summaries"] = t_summaries_copy
        canvas.settings = c_settings
        flag_modified(canvas, "settings")
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await flush_pending_user_revocations(db)

    for ev in cancel_events:
        try:
            await _canvases_api.publish_canvas_event(canvas_id, ev)
        except Exception:
            pass
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{canvas_id}/threads/{thread_id}/messages")
async def list_thread_messages(
    canvas_id: str,
    thread_id: str,
    before_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Cursor-paginated messages for a thread, returned in ascending `(created_at, id)` order."""
    await get_accessible_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    thread = await db.get(Thread, thread_id)
    if thread is None or thread.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="会话不存在")

    stmt = select(Message).where(Message.thread_id == thread_id)
    if before_id:
        anchor = await db.get(Message, before_id)
        if anchor is None or anchor.thread_id != thread_id:
            return {"messages": [], "has_more": False, "oldest_id": None}
        stmt = stmt.where(
            or_(
                Message.created_at < anchor.created_at,
                and_(Message.created_at == anchor.created_at, Message.id < anchor.id),
            )
        )

    rows = list((await db.scalars(stmt.order_by(Message.created_at.desc(), Message.id.desc()).limit(limit + 1))).all())
    has_more = len(rows) > limit
    if has_more:
        rows = rows[:limit]
    rows.reverse()
    oldest_id = rows[0].id if rows else None
    return {
        "messages": [MessageRead.model_validate(m) for m in rows],
        "has_more": has_more,
        "oldest_id": oldest_id,
    }


@router.post("/{canvas_id}/nodes", response_model=NodeRead, status_code=status.HTTP_201_CREATED)
async def create_node(
    canvas_id: str,
    payload: NodeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NodeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )

    node_id = payload.id or generate_id("nod")
    existing = await db.get(CanvasNode, node_id)
    if existing is not None:
        node_id = generate_id("nod")

    clean_cfg = dict(payload.config or {})
    if payload.node_type != "group" and not bool(clean_cfg.get("is_group")):
        if "model" in clean_cfg:
            raw_create_model = clean_cfg.get("model")
            if raw_create_model is None or not str(raw_create_model).strip():
                clean_cfg.pop("model", None)
            else:
                norm_m, m_err = normalize_node_model_spec(payload.node_type, raw_create_model)
                if m_err is not None:
                    raise HTTPException(status_code=400, detail=m_err)
                if norm_m is None:
                    clean_cfg.pop("model", None)
                else:
                    clean_cfg["model"] = norm_m
        if payload.node_type == "video" and clean_cfg.get("model") and isinstance(clean_cfg.get("params"), dict):
            clamped_create_params = dict(clean_cfg["params"])
            clamp_video_params_for_model(str(clean_cfg["model"]), clamped_create_params)
            clean_cfg["params"] = clamped_create_params
    if clean_cfg.get("timeline_spec") is not None:
        clean_cfg["timeline_spec"] = _normalize_validated_timeline_spec_dict(
            payload.node_type,
            clean_cfg["timeline_spec"],
        )
    clean_out = dict(payload.output or {})
    if split := payload.timeline_split:
        # Version lists sent to the browser omit timeline snapshots. Resolve
        # this one under the canvas lock, independently of the current draft.
        parent = await db.scalar(
            select(CanvasNode)
            .where(CanvasNode.id == split.node_id, CanvasNode.canvas_id == canvas_id, CanvasNode.node_type == "video")
            .with_for_update()
        )
        chosen = unique_version(parent.output, split.version) if parent else None
        spec = chosen.get("timeline_spec") if chosen else None
        if (
            payload.node_type != "video"
            or not chosen
            or not isinstance(spec, dict)
            or not spec
            or (chosen.get("id") or None) != split.version_id
            or not chosen.get("url")
            or chosen["url"] != clean_out.get("url")
            or chosen.get("object_key") != clean_out.get("object_key")
            or spec.get("revision") != split.rendered_revision
        ):
            raise HTTPException(409, "原成片版本或工程已变化，请重新选择")
        validated = _normalize_validated_timeline_spec_dict(payload.node_type, spec)
        clean_out, clean_cfg = split_version_snapshot(
            split.node_id, {**chosen, "timeline_spec": validated}, split.version, clean_cfg
        )
    if isinstance(clean_out.get("versions"), list):
        clean_out["versions"] = [
            _sanitize_unmatched_version_entry(v) if isinstance(v, dict) else v for v in clean_out["versions"]
        ]

    cfg_params = clean_cfg.get("params") if isinstance(clean_cfg.get("params"), dict) else {}
    is_uploaded_node = (
        bool(clean_cfg.get("is_uploaded"))
        or str(clean_cfg.get("source") or "").strip().lower() == "upload"
        or bool(cfg_params.get("is_uploaded"))
        or str(cfg_params.get("source") or "").strip().lower() == "upload"
        or str(clean_out.get("source") or "").strip().lower() == "upload"
    )
    if is_uploaded_node:
        clean_out["source"] = "upload"
        clean_out.pop("generation_provider", None)
        if isinstance(clean_out.get("versions"), list):
            for v_entry in clean_out["versions"]:
                if isinstance(v_entry, dict):
                    v_entry.setdefault("source", "upload")
                    v_entry.pop("generation_provider", None)

    raw_asset_id = str(clean_out.get("asset_id") or "").strip()
    backfill_keys = (
        ("width", "height", "duration", "resolution", "fps")
        if payload.node_type == "video"
        else ("duration",)
        if payload.node_type == "audio"
        else ("width", "height")
        if payload.node_type == "image"
        else ()
    )
    if raw_asset_id and backfill_keys and any(clean_out.get(k) is None for k in backfill_keys):
        src_asset = await db.get(Asset, raw_asset_id)
        if src_asset is not None and src_asset.media_type == payload.node_type:
            ast_meta = dict(src_asset.meta or {})
            same_canvas = bool(src_asset.canvas_id and src_asset.canvas_id == canvas_id)
            authorized = same_canvas
            if not authorized:
                accessible_tids = await get_user_team_ids(db, current_user.id)
                authorized = await is_asset_owner(
                    db,
                    src_asset,
                    ast_meta,
                    current_user.id,
                    accessible_team_ids=accessible_tids,
                ) or await is_team_asset_visible(
                    db,
                    src_asset,
                    ast_meta,
                    accessible_tids=accessible_tids,
                )
            if authorized:
                for bk in backfill_keys:
                    if clean_out.get(bk) is None and ast_meta.get(bk) is not None:
                        clean_out[bk] = ast_meta[bk]
                if payload.node_type == "video" and not clean_out.get("thumbnail_url") and src_asset.thumbnail_url:
                    clean_out["thumbnail_url"] = src_asset.thumbnail_url
                if isinstance(clean_out.get("versions"), list):
                    for v_entry in clean_out["versions"]:
                        if isinstance(v_entry, dict) and str(v_entry.get("asset_id") or "").strip() in (
                            "",
                            raw_asset_id,
                        ):
                            for bk in backfill_keys:
                                if v_entry.get(bk) is None and clean_out.get(bk) is not None:
                                    v_entry[bk] = clean_out[bk]

    node = CanvasNode(
        id=node_id,
        canvas_id=canvas_id,
        node_type=payload.node_type,
        title=payload.title,
        status=payload.status,
        execution_mode=payload.execution_mode,
        position_x=payload.position_x,
        position_y=payload.position_y,
        width=payload.width,
        height=payload.height,
        config=clean_cfg,
        output=clean_out,
        summary=payload.summary,
    )
    canvas.updated_at = datetime.now(UTC)
    db.add(node)
    return await _commit_node(db, canvas_id, node)


@router.patch("/{canvas_id}/nodes/batch", response_model=BatchNodePatchResponse)
async def batch_update_nodes(
    canvas_id: str,
    payload: BatchNodePatchRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BatchNodePatchResponse:
    """Ordinary batches and guarded layouts each commit in a single transaction."""

    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )
    req_ids = list(dict.fromkeys(item.id for item in payload.nodes if item.id))
    if not req_ids:
        return BatchNodePatchResponse(updated=[])

    expected = payload.layout_expected or {}
    # Stationary members and unchanged frames are read dependencies, never patch targets.
    lookup_ids = sorted(set(req_ids) | expected.keys())
    existing_rows = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(lookup_ids),
                )
                .order_by(CanvasNode.id)
                .with_for_update()
            )
        ).all()
    )
    by_id = {nd.id: nd for nd in existing_rows}

    if expected:
        from app.core.redis import is_nodes_locked_batch

        protected = set(req_ids)
        for nid, fields in expected.items():
            if nid not in by_id:
                raise HTTPException(409, "布局对象已被删除，请同步最新画布")
            assert_expected_fields(by_id[nid], fields)
            # A frame may stay put even though its members move. Its lock protects
            # them as well. Unrelated stationary cards remain valid obstacles.
            config = by_id[nid].config or {}
            if config.get("is_group") and not protected.isdisjoint(config.get("member_node_ids") or []):
                protected.add(nid)
        if any(
            (by_id[nid].config or {}).get("locked") or by_id[nid].status in ("queued", "planning", "generating")
            for nid in protected
        ) or await is_nodes_locked_batch(sorted(protected), default_on_error=True):
            raise HTTPException(409, "布局对象已锁定或正在执行，请重新整理")

    updated_nodes: list[CanvasNode] = []
    seen_updated: set[str] = set()
    now_utc = datetime.now(UTC)
    for item in payload.nodes:
        node = by_id.get(item.id)
        if node is None:
            if item.expected is not None or item.expected_revision is not None:
                raise HTTPException(409, "节点已被删除，请同步最新画布")
            continue
        updates = item.model_dump(exclude_unset=True)
        updates.pop("id", None)
        if updates and _apply_node_patch_updates(node, updates):
            node.updated_at = now_utc
            if node.id not in seen_updated:
                seen_updated.add(node.id)
                updated_nodes.append(node)

    if updated_nodes:
        canvas.updated_at = now_utc
        response = BatchNodePatchResponse(updated=[_node_read_stripped(n) for n in updated_nodes])
        await commit_edit(db, canvas_id, nodes=updated_nodes)
        return response
    return BatchNodePatchResponse(updated=[])


@router.post("/{canvas_id}/nodes/batch-delete", response_model=BatchNodeDeleteResponse)
async def batch_delete_nodes(
    canvas_id: str,
    payload: BatchNodeDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BatchNodeDeleteResponse:
    """Delete the graph and cancel active generation in one transaction."""

    req_ids = list(dict.fromkeys(nid.strip() for nid in payload.node_ids if nid and nid.strip()))
    is_pg = _is_postgres(db)
    if is_pg:
        await get_editable_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
        runs = await lock_target_runs(db, canvas_id, req_ids)
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )
    if not req_ids:
        return BatchNodeDeleteResponse(deleted_ids=[], skipped_locked_ids=[])
    if not is_pg:
        # SQLite needs the canvas write transaction before reading run state.
        runs = await lock_target_runs(db, canvas_id, req_ids)
    if payload.operation_id and await db.get(CanvasDeletion, payload.operation_id) is not None:
        raise HTTPException(409, "删除操作已处理，请同步最新画布")

    target_nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(req_ids),
                )
                .order_by(CanvasNode.id)
                .with_for_update()
            )
        ).all()
    )
    if payload.expected and len(target_nodes) != len(req_ids):
        raise HTTPException(409, "所选节点已变化，请重新确认")
    if not target_nodes:
        return BatchNodeDeleteResponse(deleted_ids=[], skipped_locked_ids=[])

    skipped_locked_ids: list[str] = []
    del_ids: list[str] = []
    for nd in target_nodes:
        if not payload.force and bool((nd.config or {}).get("locked")):
            skipped_locked_ids.append(nd.id)
        else:
            del_ids.append(nd.id)

    if payload.expected and skipped_locked_ids:
        raise HTTPException(409, "节点已锁定，请重新确认")
    if not del_ids:
        raise HTTPException(status_code=409, detail="节点已锁定，请先解锁后再删除")

    del_id_set = set(del_ids)
    linked_edges = list(
        (
            await db.scalars(
                select(CanvasEdge).where(
                    CanvasEdge.canvas_id == canvas_id,
                    or_(
                        CanvasEdge.source_node_id.in_(del_ids),
                        CanvasEdge.target_node_id.in_(del_ids),
                    ),
                )
            )
        ).all()
    )
    group_nodes = (
        await db.scalars(
            select(CanvasNode).where(
                CanvasNode.canvas_id == canvas_id,
                CanvasNode.id.notin_(del_ids),
                _group_nodes_filter(is_pg),
            )
        )
    ).all()
    if payload.expected:
        await check_deletion(db, canvas, payload.expected, target_nodes, group_nodes, linked_edges)
    deleted = [nd for nd in target_nodes if nd.id in del_id_set]
    changed_frames, frame_urls = await detach_deleted_frames(db, canvas_id, deleted, linked_edges)

    del_edge_ids = [edge.id for edge in linked_edges]
    if del_edge_ids:
        await db.execute(
            delete(CanvasEdge).where(
                CanvasEdge.canvas_id == canvas_id,
                CanvasEdge.id.in_(del_edge_ids),
            )
        )

    # Incident edges belong to graph undo. After they have been removed,
    # cancel dependent work and prune any remaining task-owned automatic links.
    cancelled_task_ids, task_events, wake_runs = await cancel_deleted_targets(db, canvas_id, del_ids, runs)

    original_groups = {}
    for g in group_nodes:
        gcfg = dict(g.config or {})
        mids = gcfg.get("member_node_ids")
        if isinstance(mids, list) and any(isinstance(m, str) and m in del_id_set for m in mids):
            original_groups[g.id] = mids
            gcfg["member_node_ids"] = [m for m in mids if not isinstance(m, str) or m not in del_id_set]
            g.config = gcfg
            flag_modified(g, "config")

    archive_deletion(
        db,
        payload.operation_id,
        canvas_id,
        current_user.id,
        deleted,
        linked_edges,
        original_groups,
        frame_urls,
    )
    await db.execute(
        delete(CanvasNode).where(
            CanvasNode.canvas_id == canvas_id,
            CanvasNode.id.in_(del_ids),
        )
    )
    canvas.updated_at = datetime.now(UTC)
    changed_groups = [g for g in group_nodes if g.id in original_groups]
    await commit_edit(
        db,
        canvas_id,
        nodes=[*changed_frames, *changed_groups],
        removed_nodes=del_ids,
        removed_edges=del_edge_ids,
        task_events=task_events,
    )

    for tid in cancelled_task_ids:
        await _safe_set_task_cancelled(tid)
    if wake_runs:
        from app.orchestration.task_executor import _try_wake_run_if_ready

        for run_id in wake_runs:
            # Worker recovery also handles a failed wake after commit.
            with contextlib.suppress(Exception):
                await _try_wake_run_if_ready(run_id)

    return BatchNodeDeleteResponse(
        deleted_ids=del_ids,
        skipped_locked_ids=skipped_locked_ids,
    )


@router.get("/{canvas_id}/nodes/{node_id}/versions")
async def get_node_versions(
    canvas_id: str,
    node_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return full version history for a canvas node (supports trimmed `/bootstrap` lazy load)."""
    await get_accessible_canvas(db, canvas_id, current_user.id, not_found_detail="Canvas not found")
    node = await db.get(CanvasNode, node_id)
    if node is None or node.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Node not found")
    out = strip_timeline_snapshots(dict(node.output or {}))
    versions = [v for v in list(out.get("versions") or []) if isinstance(v, dict)]
    return {
        "node_id": node.id,
        "versions": versions,
        "active_version_id": out.get("active_version_id"),
        "active_version": out.get("active_version"),
        "total": len(versions),
    }


@router.patch("/{canvas_id}/nodes/{node_id}", response_model=NodeRead)
async def update_node(
    canvas_id: str,
    node_id: str,
    payload: NodeUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NodeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )

    node = await db.get(CanvasNode, node_id, with_for_update=True)
    if node is None or node.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Node not found")

    updates = payload.model_dump(exclude_unset=True)
    if _apply_node_patch_updates(node, updates):
        canvas.updated_at = datetime.now(UTC)
        return await _commit_node(db, canvas_id, node)
    return _node_read_stripped(node)


@router.delete("/{canvas_id}/nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_node(
    canvas_id: str,
    node_id: str,
    force: bool = Query(default=False),
    operation_id: str | None = Query(default=None, min_length=8, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await batch_delete_nodes(
        canvas_id, BatchNodeDeleteRequest(node_ids=[node_id], force=force, operation_id=operation_id), current_user, db
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{canvas_id}/nodes/restore")
async def restore_nodes(
    canvas_id: str,
    payload: RestoreNodesRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    canvas = await get_editable_canvas(db, canvas_id, current_user.id, for_update=True)
    return await restore_deletions(db, canvas, current_user.id, payload.operation_ids)


def _assert_edge_expected(edge: CanvasEdge, expected: dict[str, Any] | None) -> None:
    for key, old in (expected or {}).items():
        if key == "edge_meta" and isinstance(old, dict):
            if all((edge.edge_meta or {}).get(k) == v for k, v in old.items()):
                continue
        elif (
            key in {"source_node_id", "target_node_id", "source_handle", "target_handle"} and getattr(edge, key) == old
        ):
            continue
        raise HTTPException(409, "连线已被其他编辑修改，请同步后重试")


async def _commit_node(db: AsyncSession, canvas_id: str, node: CanvasNode) -> NodeRead:
    # Publication may yield long enough for a subsequent edit to replace or
    # delete this row. Return the result of this request, captured under lock.
    await db.flush()
    result = _node_read_stripped(node)
    await commit_edit(db, canvas_id, nodes=[node])
    return result


async def _commit_connection(
    db: AsyncSession, canvas_id: str, edge: CanvasEdge, payload: ConnectionChanges, old_target: str | None = None
) -> EdgeRead:
    """Commit a reconnect, frame swap and related target settings as a single edit."""
    nodes = []
    edges = [edge]
    for change in sorted(payload.node_changes, key=lambda c: c.id):
        if change.id not in {edge.target_node_id, old_target} or change.config.keys() - {"model", "params"}:
            raise HTTPException(400, "无效的连线节点设置")
        node = await db.get(CanvasNode, change.id, with_for_update=True)
        if not node or node.canvas_id != canvas_id:
            raise HTTPException(409, "目标节点已变更")
        if not change.config.keys() <= change.expected.keys():
            raise HTTPException(400, "缺少原始节点设置")
        _apply_node_patch_updates(node, {"config": change.config, "expected": {"config": change.expected}})
        nodes.append(node)
    for item in sorted(payload.slot_changes, key=lambda c: c.id):
        other = await db.get(CanvasEdge, item.id, with_for_update=True)
        if (
            not other
            or other.canvas_id != canvas_id
            or other.id == edge.id
            or other.target_node_id != edge.target_node_id
            or (other.edge_meta or {}).get("slot") != item.expected_slot
        ):
            raise HTTPException(409, "关联连线已变更，请同步后重试")
        _assert_edge_expected(other, item.expected)
        slot, error = normalize_edge_slot(item.slot)
        if error or not slot:
            raise HTTPException(400, "无效的连线槽位")
        other.edge_meta = {**(other.edge_meta or {}), "slot": slot}
        edges.append(other)
    await check_frame_slots(db, canvas_id, edges)
    await db.flush()
    result = EdgeRead.model_validate(edge)
    await commit_edit(db, canvas_id, nodes=nodes, edges=edges)
    return result


@router.post("/{canvas_id}/edges", response_model=EdgeRead, status_code=status.HTTP_201_CREATED)
async def create_edge(
    canvas_id: str,
    payload: EdgeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EdgeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )

    # Verify BOTH endpoint nodes exist and belong to `canvas_id` (prevents cross-tenant node exfiltration!)
    src_node = await db.get(CanvasNode, payload.source_node_id)
    dst_node = await db.get(CanvasNode, payload.target_node_id)
    if src_node is None or dst_node is None or src_node.canvas_id != canvas_id or dst_node.canvas_id != canvas_id:
        raise HTTPException(status_code=400, detail="连线源节点或目标节点不存在于当前画布")
    if src_node.id == dst_node.id:
        raise HTTPException(status_code=400, detail="禁止节点自环连线")

    edge_id = payload.id or generate_id("edg")
    if await db.get(CanvasEdge, edge_id) is not None:
        edge_id = generate_id("edg")

    edge_meta_in = dict(payload.edge_meta or {})
    if "slot" in edge_meta_in:
        raw_slot = edge_meta_in.get("slot")
        if raw_slot is None or str(raw_slot).strip() == "":
            edge_meta_in.pop("slot", None)
        else:
            norm_slot, slot_err = normalize_edge_slot(raw_slot)
            if slot_err is not None or norm_slot is None:
                raise HTTPException(status_code=400, detail=slot_err or f"不支持的连线槽位类型: {raw_slot}")
            edge_meta_in["slot"] = norm_slot

    edge = CanvasEdge(
        id=edge_id,
        canvas_id=canvas_id,
        source_node_id=payload.source_node_id,
        target_node_id=payload.target_node_id,
        source_handle=payload.source_handle,
        target_handle=payload.target_handle,
        edge_meta=edge_meta_in,
    )
    canvas.updated_at = datetime.now(UTC)
    db.add(edge)
    return await _commit_connection(db, canvas_id, edge, payload)


@router.patch("/{canvas_id}/edges/{edge_id}", response_model=EdgeRead)
async def update_edge(
    canvas_id: str,
    edge_id: str,
    payload: EdgeUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EdgeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )
    edge = await db.get(CanvasEdge, edge_id, with_for_update=True)
    if edge is None or edge.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Edge not found")

    old_target = edge.target_node_id
    updates = payload.model_dump(exclude_unset=True, exclude={"node_changes", "slot_changes"})
    _assert_edge_expected(edge, updates.pop("expected", None))
    if {"source_node_id", "target_node_id"} & updates.keys():
        endpoints = {
            updates.get("source_node_id", edge.source_node_id),
            updates.get("target_node_id", edge.target_node_id),
        }
        if (
            len(endpoints) != 2
            or None in endpoints
            or len(
                (
                    await db.scalars(
                        select(CanvasNode.id).where(CanvasNode.canvas_id == canvas_id, CanvasNode.id.in_(endpoints))
                    )
                ).all()
            )
            != 2
        ):
            raise HTTPException(400, "请选择当前画布的两个不同节点")
    if "edge_meta" in updates:
        raw_meta = updates.pop("edge_meta")
        if raw_meta is not None:
            merged_meta = {**dict(edge.edge_meta or {}), **dict(raw_meta)}
            if "slot" in merged_meta:
                raw_slot = merged_meta.get("slot")
                if raw_slot is None or str(raw_slot).strip() == "":
                    merged_meta.pop("slot", None)
                else:
                    norm_slot, slot_err = normalize_edge_slot(raw_slot)
                    if slot_err is not None or norm_slot is None:
                        raise HTTPException(status_code=400, detail=slot_err or f"不支持的连线槽位类型: {raw_slot}")
                    merged_meta["slot"] = norm_slot
            edge.edge_meta = merged_meta
            flag_modified(edge, "edge_meta")

    for field_name, value in updates.items():
        setattr(edge, field_name, value)
    canvas.updated_at = datetime.now(UTC)
    return await _commit_connection(db, canvas_id, edge, payload, old_target)


@router.delete("/{canvas_id}/edges/{edge_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_edge(
    canvas_id: str,
    edge_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, for_update=True, not_found_detail="Canvas not found"
    )

    edge = await db.get(CanvasEdge, edge_id, with_for_update=True)
    if edge is not None and edge.canvas_id == canvas_id:
        await db.delete(edge)
        canvas.updated_at = datetime.now(UTC)
        await commit_edit(db, canvas_id, removed_edges=[edge_id])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
