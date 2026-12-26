"""Shared node provenance, audio intent and title rules."""

from __future__ import annotations

import difflib
import heapq
import math
import mimetypes
import re
from collections import defaultdict, deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.deps import AgentDeps
from app.agents.ops.spatial import (
    DEFAULT_NODE_H,
    DEFAULT_NODE_W,
    GAP_X,
    _boxes_overlap_tuples,
    _compute_semantic_position,
    _find_containing_group,
    _find_non_overlapping_pos,
    get_node_dimensions,
)
from app.core.canvas_values import _safe_float
from app.core.model_params import is_enabled_param as _coerce_param_bool
from app.models.canvas import Canvas, CanvasEdge, CanvasNode

_DAG_COL_GAP_X = max(GAP_X, 96.0)
_NODE_HEADER_CLEARANCE_H = 36.0


def _is_spec_upload_sourced(
    node_type: str,
    status: str,
    cfg: dict[str, Any],
    out: dict[str, Any],
    *,
    version: int | None = 1,
) -> bool:
    """Return True if a node or Stage A virtual spec represents a user-uploaded external asset."""
    params = dict(cfg.get("params") or {})
    vers_list = list(out.get("versions") or [])
    active_ver_entry: dict[str, Any] = {}
    if vers_list:
        act_v_num = out.get("active_version") or version
        for v_it in vers_list:
            if isinstance(v_it, dict) and v_it.get("version") == act_v_num:
                active_ver_entry = v_it
                break
        if not active_ver_entry and isinstance(vers_list[-1], dict):
            active_ver_entry = vers_list[-1]

    gen_provider_v = (
        str(active_ver_entry.get("generation_provider") or out.get("generation_provider") or "").strip().lower()
    )
    vendor_task_id_v = str(active_ver_entry.get("vendor_task_id") or out.get("vendor_task_id") or "").strip()
    out_source_v = str(active_ver_entry.get("source") or out.get("source") or "").strip().lower()
    if out_source_v == "generated" or gen_provider_v or vendor_task_id_v:
        return False

    cfg_source_v = str(cfg.get("source") or params.get("source") or "").strip().lower()
    explicit_upload = bool(
        out_source_v == "upload"
        or cfg_source_v == "upload"
        or bool(out.get("is_uploaded"))
        or bool(active_ver_entry.get("is_uploaded"))
        or bool(cfg.get("is_uploaded"))
        or bool(params.get("is_uploaded"))
    )
    if explicit_upload:
        return True

    raw_cfg_prompt = str(cfg.get("prompt") or "").strip()
    return bool(
        str(node_type or "").strip().lower() in ("image", "video", "audio")
        and str(status or "").strip().lower() == "done"
        and str(out.get("url") or "").strip()
        and not str(active_ver_entry.get("model_id") or out.get("model_id") or "").strip()
        and raw_cfg_prompt.startswith(("本地上传", "上传素材", "Uploaded", "uploaded:"))
    )


def _is_node_upload_sourced(nd: CanvasNode) -> bool:
    """Return True if `nd` represents a user-uploaded external asset (not model-generated)."""
    return _is_spec_upload_sourced(
        str(nd.node_type or ""),
        str(nd.status or ""),
        dict(nd.config or {}),
        dict(nd.output or {}),
        version=int(nd.version or 1),
    )


def _has_non_scratch_media_or_asset(out: dict[str, Any]) -> bool:
    """Return True if `out` carries an imported `asset_id` or a non-empty media URL."""
    if str(out.get("asset_id") or "").strip() or str(out.get("url") or "").strip():
        return True
    for v_it in list(out.get("versions") or []):
        if isinstance(v_it, dict) and (str(v_it.get("asset_id") or "").strip() or str(v_it.get("url") or "").strip()):
            return True
    return False


def _collect_character_card_source_node_ids(
    canvas: Canvas | None,
    folder_cards: list[dict[str, Any]] | None = None,
) -> set[str]:
    """Return every node ID referenced by canvas- or folder-scoped Character Cards."""
    ref_ids: set[str] = set()
    all_cards: list[Any] = []
    if canvas is not None:
        all_cards.extend(list((canvas.settings or {}).get("character_cards") or []))
    if folder_cards:
        all_cards.extend(folder_cards)
    for card in all_cards:
        if not isinstance(card, dict):
            continue
        for sid in list(card.get("source_node_ids") or []):
            s_val = str(sid or "").strip()
            if s_val:
                ref_ids.add(s_val)
    return ref_ids


def _parse_extract_audio_time_range(
    raw_op: dict[str, Any],
) -> tuple[float, float | None, str | None]:
    """Strictly validate `start_sec`/`end_sec` for `extract_audio` so invalid values never silently extract all."""
    raw_start = raw_op.get("start_sec")
    start_f = 0.0
    if raw_start is not None:
        if isinstance(raw_start, bool):
            return 0.0, None, "extract_audio 参数 start_sec 必须是有效非负数字"
        try:
            start_f = float(raw_start)
        except (TypeError, ValueError):
            return 0.0, None, "extract_audio 参数 start_sec 必须是有效非负数字"
        if not math.isfinite(start_f) or start_f < 0.0:
            return 0.0, None, "extract_audio 参数 start_sec 必须大于等于 0"

    raw_end = raw_op.get("end_sec")
    if raw_end is None:
        return start_f, None, None
    if isinstance(raw_end, bool):
        return start_f, None, "extract_audio 参数 end_sec 必须是有效数字"
    try:
        end_f = float(raw_end)
    except (TypeError, ValueError):
        return start_f, None, "extract_audio 参数 end_sec 必须是有效数字"
    if not math.isfinite(end_f) or end_f <= 0.0:
        return start_f, None, "extract_audio 参数 end_sec 必须大于 0"
    if end_f <= start_f:
        return (
            start_f,
            None,
            f"extract_audio 参数 end_sec ({end_f:g}s) 必须大于 start_sec ({start_f:g}s)",
        )
    return start_f, end_f, None


def _stamp_upload_provenance(
    cfg: dict[str, Any],
    out: dict[str, Any],
    ver_entries: list[dict[str, Any]] | None = None,
    *,
    clear_model: bool = False,
) -> None:
    """Inherit external upload provenance onto a derived/clipped node so it never masquerades as native."""
    out["source"] = "upload"
    out.pop("generation_provider", None)
    out.pop("vendor_task_id", None)
    params = dict(cfg.get("params") or {})
    params["is_uploaded"] = True
    params["source"] = "upload"
    cfg["params"] = params
    cfg["is_uploaded"] = True
    cfg["source"] = "upload"
    if clear_model:
        cfg["model"] = None
    for v_item in ver_entries or []:
        if isinstance(v_item, dict):
            v_item["source"] = "upload"
            v_item.pop("generation_provider", None)
            v_item.pop("vendor_task_id", None)


_STEP_TITLE_STRIP_TRAILING = " _-·—:：、，,（(["


def _short_step_title(raw_title: str, max_chars: int = 14) -> str:
    """Cleanly truncate a node title for step summary tags without ugly trailing punctuation."""
    clean = str(raw_title or "").strip()
    if len(clean) <= max_chars:
        return clean
    clipped = clean[:max_chars].rstrip(_STEP_TITLE_STRIP_TRAILING)
    return f"{clipped}…" if clipped else f"{clean[:max_chars]}…"


_LEGACY_SPOKEN_TITLE_START_RE = re.compile(r"^\s*(?:【[^】]*】\s*)?(?:配音|旁白|独白|台词|对白|人声)")


def _heal_legacy_audio_purpose(raw_purpose: str, title: str | None) -> str:
    p = str(raw_purpose or "").strip().lower()
    if p == "music" and bool(_LEGACY_SPOKEN_TITLE_START_RE.match(str(title or ""))):
        return "voice"
    return p


def _extract_audio_purpose_from_spec(sp: dict[str, Any] | None) -> str:
    if not isinstance(sp, dict):
        return ""
    cfg_p = ((sp.get("config") or {}).get("params") or {}) if isinstance(sp.get("config"), dict) else {}
    out_d = sp.get("output") if isinstance(sp.get("output"), dict) else {}
    raw_p = str((cfg_p or {}).get("purpose") or (out_d or {}).get("purpose") or "").strip().lower()
    return _heal_legacy_audio_purpose(raw_p, str(sp.get("title") or ""))


def _extract_audio_purpose_from_node(nd: CanvasNode | None) -> str:
    if nd is None:
        return ""
    cfg_d = nd.config if isinstance(nd.config, dict) else {}
    cfg_p = cfg_d.get("params") if isinstance(cfg_d.get("params"), dict) else {}
    out_d = nd.output if isinstance(nd.output, dict) else {}
    raw_p = str((cfg_p or {}).get("purpose") or (out_d or {}).get("purpose") or "").strip().lower()
    return _heal_legacy_audio_purpose(raw_p, nd.title)


def _infer_audio_node_purpose_from_text(
    title: str | None,
    prompt: str | None,
    params: dict[str, Any],
    *,
    model_spec: str | None = None,
    has_audio_ref: bool = False,
    has_char_cards: bool = False,
) -> str:
    raw_task = str(params.get("audio_task_type") or "").strip().lower()
    if raw_task in ("separate", "dubbing"):
        return raw_task
    m_low = str(model_spec or "").strip().lower()
    if m_low.startswith("minimax:music-") or "music-3" in m_low:
        return "music"
    if (
        m_low.startswith("minimax:speech-")
        or m_low == "deepseek:deepseek-tts"
        or any(k in m_low for k in ("cosyvoice", "qwen3-tts-vc", "qwen-tts-vc", "seed-icl"))
    ):
        return "voice"
    has_voice_param = bool(
        str(
            params.get("voice_id")
            or params.get("voice_clone_id")
            or params.get("speaker_id")
            or params.get("voice_reference_audio_url")
            or ""
        ).strip()
        or params.get("reference_audios")
        or params.get("reference_audio_url")
        or params.get("reference_audio_urls")
        or _coerce_param_bool(params.get("subtitles"))
    )
    has_quote = bool(re.search(r"“[^”]+”|\"[^\"]+\"|「[^」]+」|『[^』]+』", prompt or ""))
    combined_tp = f"{title or ''}\n{prompt or ''}"
    clean_spoken_tp = re.sub(
        r"(?:无|不含|不要|没有|禁|零)\s*(?:人声|配音|旁白|独白|台词|对白|说话|念白|口播)",
        "",
        combined_tp,
    )
    has_spoken_cue = bool(
        re.search(
            r"(?:配音|旁白|独白|台词|对白|人声|口播|念白|朗读|说道|轻声说|低声说)",
            clean_spoken_tp,
        )
    )
    if has_voice_param or has_audio_ref or has_char_cards or has_quote or has_spoken_cue:
        return "voice"
    clean_bgm_tp = re.sub(
        r"(?:无|不含|不要|没有|禁|零)\s*(?:配乐|bgm|纯音乐|音乐|伴奏|旋律)",
        "",
        combined_tp,
        flags=re.IGNORECASE,
    )
    has_sfx_cue = bool(
        re.search(
            r"(?:音效|拟音|环境音|雨声|雷声|脚步|刺啦|爆炸|风声|水滴|滴答|电流声|呼啸|\bsfx\b|\bfoley\b|\bambience\b)",
            combined_tp,
            flags=re.IGNORECASE,
        )
    )
    has_bgm_cue = (
        bool(
            re.search(
                r"(?:配乐|\bbgm\b|纯音乐|纯器乐|背景音乐|底乐|伴奏|旋律|主题曲|钢琴|弦乐|提琴|吉他|管弦|合成器|鼓点|曲风|\bmusic\b|\binstrumental\b|\bscore\b)",
                clean_bgm_tp,
                flags=re.IGNORECASE,
            )
        )
        or bool(str(params.get("lyrics") or "").strip())
        or params.get("is_instrumental") is not None
    )
    if has_sfx_cue and not has_bgm_cue:
        return "sfx"
    if has_bgm_cue:
        return "music"
    if not (title or "").strip() and not (prompt or "").strip():
        return ""
    return "music"


def _build_header_aware_obstacle_boxes(
    nodes: list[CanvasNode],
    *,
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
) -> list[tuple[float, float, float, float]]:
    """Build obstacle bounding boxes including floating header clearance above non-group cards."""
    ign = ignore_ids or set()
    boxes: list[tuple[float, float, float, float]] = []
    for nd in nodes:
        if nd.id in ign:
            continue
        if target_group_id and nd.id == target_group_id and is_group_node(nd):
            continue
        nw, nh = get_node_dimensions(nd)
        nx, ny = float(nd.position_x), float(nd.position_y)
        if is_group_node(nd):
            boxes.append((nx, ny, nw, nh))
        else:
            boxes.append((nx, ny - _NODE_HEADER_CLEARANCE_H, nw, nh + _NODE_HEADER_CLEARANCE_H))
    return boxes


def _find_header_aware_pos(
    desired_x: float,
    desired_y: float,
    nodes: list[CanvasNode],
    *,
    w: float = DEFAULT_NODE_W,
    h: float = DEFAULT_NODE_H,
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
    prefer_axis: str = "column",
    precomputed_boxes: list[tuple[float, float, float, float]] | None = None,
) -> tuple[float, float]:
    """Find a non-overlapping `(x, y)` with symmetric floating header clearance above the candidate card."""
    obs = (
        precomputed_boxes
        if precomputed_boxes is not None
        else _build_header_aware_obstacle_boxes(nodes, ignore_ids=ignore_ids, target_group_id=target_group_id)
    )
    found_x, found_top_y = _find_non_overlapping_pos(
        desired_x,
        desired_y - _NODE_HEADER_CLEARANCE_H,
        nodes,
        w=w,
        h=h + _NODE_HEADER_CLEARANCE_H,
        ignore_ids=ignore_ids,
        target_group_id=target_group_id,
        prefer_axis=prefer_axis,
        precomputed_boxes=obs,
    )
    return round(found_x, 1), round(found_top_y + _NODE_HEADER_CLEARANCE_H, 1)


def _compute_header_aware_semantic_position(
    *,
    placement: str | None,
    anchor_node: CanvasNode | None,
    nodes: list[CanvasNode],
    selected_ids: list[str],
    point_anchor: dict[str, float] | None,
    viewport_rect: dict[str, float] | None,
    node_w: float = DEFAULT_NODE_W,
    node_h: float = DEFAULT_NODE_H,
    modality: str | None = None,
    upstream_nodes: list[CanvasNode] | None = None,
) -> tuple[float, float]:
    """Compute semantic placement and enforce symmetric floating-header clearance above & below."""
    sem_x, sem_y = _compute_semantic_position(
        placement=placement,
        anchor_node=anchor_node,
        nodes=nodes,
        selected_ids=selected_ids,
        point_anchor=point_anchor,
        viewport_rect=viewport_rect,
        node_w=node_w,
        node_h=node_h,
        modality=modality,
        upstream_nodes=upstream_nodes,
    )
    mode = (placement or "").strip().lower()
    tgt_grp_id: str | None = None
    if anchor_node is None and not mode and upstream_nodes:
        up_media = [u for u in upstream_nodes if not is_group_node(u)]
        if up_media:
            up_grps = [_find_containing_group(u.id, nodes) for u in up_media]
            if up_grps and up_grps[0] is not None and all(g is not None and g.id == up_grps[0].id for g in up_grps):
                tgt_grp_id = up_grps[0].id
    elif anchor_node is not None and mode != "outside_group":
        anchor_grp = anchor_node if is_group_node(anchor_node) else _find_containing_group(anchor_node.id, nodes)
        tgt_grp_id = anchor_grp.id if anchor_grp is not None else None

    hdr_obs = _build_header_aware_obstacle_boxes(nodes, target_group_id=tgt_grp_id)
    cand_top = sem_y - _NODE_HEADER_CLEARANCE_H
    cand_h = node_h + _NODE_HEADER_CLEARANCE_H
    if not _boxes_overlap_tuples(sem_x, cand_top, node_w, cand_h, hdr_obs):
        return sem_x, sem_y

    pad = 24.0
    hits = [
        box
        for box in hdr_obs
        if not (
            sem_x + node_w + pad <= box[0]
            or box[0] + box[2] + pad <= sem_x
            or cand_top + cand_h + pad <= box[1]
            or box[1] + box[3] + pad <= cand_top
        )
    ]
    if hits:
        if mode == "above":
            nudged_y = round(min(b[1] for b in hits) - node_h - pad, 1)
            if not _boxes_overlap_tuples(sem_x, nudged_y - _NODE_HEADER_CLEARANCE_H, node_w, cand_h, hdr_obs):
                return sem_x, nudged_y
        else:
            nudged_y = round(max(b[1] + b[3] for b in hits) + _NODE_HEADER_CLEARANCE_H + pad, 1)
            if 0.0 < nudged_y - sem_y <= _NODE_HEADER_CLEARANCE_H + pad and not _boxes_overlap_tuples(
                sem_x, nudged_y - _NODE_HEADER_CLEARANCE_H, node_w, cand_h, hdr_obs
            ):
                return sem_x, nudged_y

    return _find_header_aware_pos(
        sem_x,
        sem_y,
        nodes,
        w=node_w,
        h=node_h,
        target_group_id=tgt_grp_id,
        prefer_axis="row" if mode in ("below", "above") else "column",
        precomputed_boxes=hdr_obs,
    )


def _collect_active_timeline_ref_ids(
    all_nodes: list[CanvasNode],
    *,
    removed_node_ids: set[str],
    exclude_node_id: str | None = None,
) -> set[str]:
    """Return every node_id referenced inside `config.timeline_spec` on any active sibling node."""
    from app.services.timeline_spec import collect_timeline_media_refs, normalize_timeline_spec

    ref_ids: set[str] = set()
    for other in all_nodes:
        if other.id in removed_node_ids or (exclude_node_id and other.id == exclude_node_id):
            continue
        if is_group_node(other):
            continue
        raw_tl = (other.config or {}).get("timeline_spec") if isinstance(other.config, dict) else None
        if not isinstance(raw_tl, dict):
            continue
        try:
            tl_spec, _ = normalize_timeline_spec(raw_tl)
            for mref in collect_timeline_media_refs(tl_spec):
                if mref.node_id:
                    ref_ids.add(str(mref.node_id))
            if tl_spec.subtitle and tl_spec.subtitle.source_node_id:
                ref_ids.add(str(tl_spec.subtitle.source_node_id))
        except Exception:
            for list_key in ("video_clips", "voice_clips", "sfx_clips"):
                for item in list(raw_tl.get(list_key) or []):
                    if isinstance(item, dict) and item.get("node_id"):
                        ref_ids.add(str(item["node_id"]))
            bgm_d = raw_tl.get("bgm")
            if isinstance(bgm_d, dict) and bgm_d.get("node_id"):
                ref_ids.add(str(bgm_d["node_id"]))
            sub_d = raw_tl.get("subtitle")
            if isinstance(sub_d, dict) and sub_d.get("source_node_id"):
                ref_ids.add(str(sub_d["source_node_id"]))
    return ref_ids


_EXTEND_BACKWARD_ALIASES = frozenset({"backward", "prepend", "before", "head", "start", "向前", "向前延长", "片头"})
_EXTEND_FORWARD_ALIASES = frozenset({"forward", "append", "after", "tail", "end", "向后", "向后延长", "片尾"})
_VIDEO_EXT_TO_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".flv": "video/x-flv",
    ".ogv": "video/ogg",
    ".3gp": "video/3gpp",
    ".m4v": "video/mp4",
}
_EXT_BOUNDARY_TAG_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance)\b[^>]*>?",
    re.IGNORECASE,
)


def _escape_external_content(text: str) -> str:
    return _EXT_BOUNDARY_TAG_RE.sub(
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text or "",
    )


def _collect_unresolved_virt_ids(spec_obj: Any, raw_dict: dict[str, Any] | None = None) -> list[str]:
    from app.services.timeline_spec import collect_timeline_media_refs

    found: list[str] = []
    if spec_obj is not None:
        for mref in collect_timeline_media_refs(spec_obj):
            if mref.node_id and str(mref.node_id).startswith("virt_") and str(mref.node_id) not in found:
                found.append(str(mref.node_id))
        sub_obj = getattr(spec_obj, "subtitle", None)
        sub_nid = getattr(sub_obj, "source_node_id", None) if sub_obj is not None else None
        if sub_nid and str(sub_nid).startswith("virt_") and str(sub_nid) not in found:
            found.append(str(sub_nid))
    if isinstance(raw_dict, dict):
        for list_k in ("video_clips", "voice_clips", "sfx_clips"):
            for item_d in list(raw_dict.get(list_k) or []):
                if isinstance(item_d, dict):
                    nid_s = str(item_d.get("node_id") or "")
                    if nid_s.startswith("virt_") and nid_s not in found:
                        found.append(nid_s)
        bgm_d = raw_dict.get("bgm")
        if isinstance(bgm_d, dict):
            bnid = str(bgm_d.get("node_id") or "")
            if bnid.startswith("virt_") and bnid not in found:
                found.append(bnid)
        sub_d = raw_dict.get("subtitle")
        if isinstance(sub_d, dict):
            snid = str(sub_d.get("source_node_id") or "")
            if snid.startswith("virt_") and snid not in found:
                found.append(snid)
    return found


async def _delete_or_expunge(db: AsyncSession, obj: Any) -> None:
    """Safely remove an ORM object whether already flushed (persistent), unflushed (pending), or detached."""
    st = sa_inspect(obj)
    if st.persistent:
        await db.delete(obj)
    elif st.pending:
        db.expunge(obj)


def _normalize_extend_direction(raw_direction: Any) -> Literal["forward", "backward"]:
    val = str(raw_direction or "forward").strip().lower()
    if val in _EXTEND_BACKWARD_ALIASES:
        return "backward"
    if val in _EXTEND_FORWARD_ALIASES:
        return "forward"
    return "forward"


def _infer_video_mime_type(explicit_mime: Any, url: str, local_path: Path | None = None) -> str:
    url_clean = (url or "").split("?", 1)[0].split("#", 1)[0].strip()
    url_ext = Path(url_clean).suffix.lower() if url_clean else ""
    path_ext = local_path.suffix.lower() if local_path is not None else ""
    raw_mime = str(explicit_mime or "").split(";", 1)[0].strip().lower()
    if raw_mime and raw_mime != "application/octet-stream":
        return raw_mime
    for ext in (url_ext, path_ext):
        if ext in _VIDEO_EXT_TO_MIME:
            return _VIDEO_EXT_TO_MIME[ext]
        if ext:
            guessed = (mimetypes.guess_type(f"clip{ext}")[0] or "").strip().lower()
            if guessed.startswith("video/"):
                return guessed
    return "video/mp4"


def _coerce_timeline_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    return default


def _coerce_optional_revision(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError("expected_revision 必须是整数")
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not val.is_integer():
            raise ValueError("expected_revision 必须是整数")
        return int(val)
    s = str(val).strip()
    if s.lower().startswith("r") and s[1:].isdigit():
        return int(s[1:])
    try:
        return int(s)
    except ValueError:
        raise ValueError("expected_revision 必须是整数") from None


def _is_svg_url_or_output(url: str, out_d: dict[str, Any]) -> bool:
    u_low = (url or "").strip().lower()
    m_low = str(out_d.get("mime_type") or "").strip().lower()
    return u_low.startswith("data:image/svg+xml") or u_low.endswith(".svg") or m_low == "image/svg+xml"


def _extract_positive_duration_sec(out_d: dict[str, Any], cfg_d: dict[str, Any]) -> float | None:
    raw_dur = out_d.get("duration")
    if raw_dur is None and isinstance(cfg_d.get("params"), dict):
        raw_dur = cfg_d["params"].get("duration")
    if raw_dur is None or isinstance(raw_dur, bool):
        return None
    val = _safe_float(raw_dur, 0.0)
    if val <= 0:
        return None
    return val / 1000.0 if val > 3600.0 else val


EPHEMERAL_TEMPLATE_PARAM_KEYS = (
    "first_frame_url",
    "last_frame_url",
    "mask_url",
    "mask_bbox_pct",
    "crop_url",
    "annotated_ref_url",
    "reference_image_urls",
    "reference_audio_urls",
    "reference_video_urls",
    "character_refs",
    "draft_task_id",
    "vendor_task_id",
    "_ephemeral_inpaint",
    "_explicit_character_ids",
)
VALID_BIBLE_RATIOS = frozenset({"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "2:3", "3:2", "4:5"})


async def _cleanup_uploaded_keys(deps: AgentDeps, keys: list[str]) -> None:
    for key in dict.fromkeys(k for k in keys if k):
        try:
            await deps.storage.delete(key)
        except Exception:
            pass


def _format_missing_node_hint(
    token: str | None,
    nodes: Sequence[CanvasNode],
    removed_ids: set[str],
    aliases: AliasRegistry,
    *,
    want_group: bool | None = None,
) -> str:
    """Return top-3 fuzzy `[alias]「title」` candidates for a missing node/group token."""
    tok_low = str(token or "").strip().lower()
    scored: list[tuple[float, str, str]] = []
    for nd in nodes:
        if nd.id in removed_ids:
            continue
        is_grp = is_group_node(nd)
        if want_group is True and not is_grp:
            continue
        if want_group is False and is_grp:
            continue
        al = aliases.alias_of(nd.id)
        title = str(nd.title or "").strip()
        t_low = title.lower()
        a_low = al.lower()
        score = max(
            difflib.SequenceMatcher(None, tok_low, t_low).ratio() if (tok_low and t_low) else 0.0,
            difflib.SequenceMatcher(None, tok_low, a_low).ratio() if tok_low else 0.0,
        )
        if tok_low and t_low and (tok_low in t_low or t_low in tok_low):
            score += 0.35
        scored.append((score, al, title))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]))
    top = [f"[{al}]「{ti}」" if ti else f"[{al}]" for _, al, ti in scored[:3]]
    return f"（相近候选：{'、'.join(top)}）"


def _sort_storyboard_video_nodes(
    vnodes: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str] | None = None,
) -> list[CanvasNode]:
    """Order storyboard video clips by connected DAG topological precedence + row-major `(round(y / 80), x)`."""
    if len(vnodes) <= 1:
        return list(vnodes)
    rem_e = removed_edge_ids or set()
    vid_set = {v.id for v in vnodes}
    vid_by_id = {v.id: v for v in vnodes}

    raw_adj: dict[str, list[str]] = defaultdict(list)
    for e in all_edges:
        if e.id in rem_e or e.source_node_id == e.target_node_id:
            continue
        raw_adj[e.source_node_id].append(e.target_node_id)

    # Bounded BFS reachability (catches both direct `v1 -> v2` and 2-hop `v1 -> frame_img -> v2` chains!)
    vid_adj: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {v.id: 0 for v in vnodes}
    for v in vnodes:
        q: deque[tuple[str, int]] = deque([(nxt, 1) for nxt in raw_adj.get(v.id, [])])
        seen_hop: set[str] = {v.id}
        while q:
            cur_id, depth = q.popleft()
            if cur_id in seen_hop or depth > 4:
                continue
            seen_hop.add(cur_id)
            if cur_id in vid_set:
                if cur_id not in vid_adj[v.id]:
                    vid_adj[v.id].add(cur_id)
                    indeg[cur_id] += 1
                continue
            for nxt in raw_adj.get(cur_id, []):
                if nxt not in seen_hop:
                    q.append((nxt, depth + 1))

    def _row_major_key(nd: CanvasNode) -> tuple[int, float, str]:
        return (round(float(nd.position_y) / 80.0), float(nd.position_x), nd.id)

    heap: list[tuple[tuple[int, float, str], str]] = [(_row_major_key(v), v.id) for v in vnodes if indeg[v.id] == 0]
    heapq.heapify(heap)
    ordered: list[CanvasNode] = []
    visited: set[str] = set()

    while heap:
        _, vid = heapq.heappop(heap)
        if vid in visited:
            continue
        visited.add(vid)
        ordered.append(vid_by_id[vid])
        for nxt_vid in vid_adj[vid]:
            indeg[nxt_vid] -= 1
            if indeg[nxt_vid] == 0 and nxt_vid not in visited:
                heapq.heappush(heap, (_row_major_key(vid_by_id[nxt_vid]), nxt_vid))

    if len(ordered) < len(vnodes):
        rem_nodes = [v for v in vnodes if v.id not in visited]
        rem_nodes.sort(key=_row_major_key)
        ordered.extend(rem_nodes)
    return ordered


def _resolve_split_grid_refs(
    ref: str | None,
    refs: list[str],
    group_ref: str | None,
) -> tuple[list[str | None], str | None]:
    """Resolve consistent `(tile_refs, eff_group_ref)` across Stage A, Stage B, and Stage C for `split_grid`."""
    clean_ref = (ref or "").strip() or None
    clean_grp_ref = (group_ref or "").strip() or None
    if refs:
        eff_grp = clean_grp_ref if clean_grp_ref is not None else clean_ref
        return list(refs), eff_grp
    tile_refs: list[str | None] = [clean_ref] if clean_ref is not None else []
    return tile_refs, clean_grp_ref


def _sort_storyboard_video_specs(
    vspecs: list[dict[str, Any]],
    sim_edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Order Stage A virtual/DB video clip specs by DAG reachability + row-major `(round(y / 80), x)`."""
    if len(vspecs) <= 1:
        return list(vspecs)
    vid_set = {str(v["id"]) for v in vspecs}
    vid_by_id = {str(v["id"]): v for v in vspecs}

    raw_adj: dict[str, list[str]] = defaultdict(list)
    for e in sim_edges:
        u = str(e.get("source_node_id") or "")
        v = str(e.get("target_node_id") or "")
        if u and v and u != v:
            raw_adj[u].append(v)

    vid_adj: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {str(v["id"]): 0 for v in vspecs}
    for v in vspecs:
        vid0 = str(v["id"])
        q: deque[tuple[str, int]] = deque([(nxt, 1) for nxt in raw_adj.get(vid0, [])])
        seen_hop: set[str] = {vid0}
        while q:
            cur_id, depth = q.popleft()
            if cur_id in seen_hop or depth > 4:
                continue
            seen_hop.add(cur_id)
            if cur_id in vid_set:
                if cur_id not in vid_adj[vid0]:
                    vid_adj[vid0].add(cur_id)
                    indeg[cur_id] += 1
                continue
            for nxt in raw_adj.get(cur_id, []):
                if nxt not in seen_hop:
                    q.append((nxt, depth + 1))

    def _row_major_spec_key(sp: dict[str, Any]) -> tuple[int, float, str]:
        return (
            round(_safe_float(sp.get("position_y"), 0.0) / 80.0),
            _safe_float(sp.get("position_x"), 0.0),
            str(sp["id"]),
        )

    heap: list[tuple[tuple[int, float, str], str]] = [
        (_row_major_spec_key(v), str(v["id"])) for v in vspecs if indeg[str(v["id"])] == 0
    ]
    heapq.heapify(heap)
    ordered: list[dict[str, Any]] = []
    visited: set[str] = set()

    while heap:
        _, vid = heapq.heappop(heap)
        if vid in visited:
            continue
        visited.add(vid)
        ordered.append(vid_by_id[vid])
        for nxt_vid in vid_adj[vid]:
            indeg[nxt_vid] -= 1
            if indeg[nxt_vid] == 0 and nxt_vid not in visited:
                heapq.heappush(heap, (_row_major_spec_key(vid_by_id[nxt_vid]), nxt_vid))

    if len(ordered) < len(vspecs):
        rem_specs = [v for v in vspecs if str(v["id"]) not in visited]
        rem_specs.sort(key=_row_major_spec_key)
        ordered.extend(rem_specs)
    return ordered
