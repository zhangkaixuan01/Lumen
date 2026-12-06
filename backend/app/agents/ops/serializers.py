"""Node/edge SSE serializers, snapshot builders, and canvas op write/authorization guards."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from app.agents.aliases import is_group_node
from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate

MODALITY_BADGES: dict[str, dict[str, str]] = {
    "text": {"name": "Agent", "role_label": "文案分镜", "color": "#F59E0B"},
    "image": {"name": "Agent", "role_label": "视觉图像", "color": "#EF4444"},
    "video": {"name": "Agent", "role_label": "动态影像", "color": "#10B981"},
    "audio": {"name": "Agent", "role_label": "声音设计", "color": "#8B5CF6"},
}

VALID_MODALITIES = ("text", "image", "video", "audio")
VALID_GROUP_COLORS = ("slate", "blue", "emerald", "amber", "violet", "rose")
VALID_PIN_COLORS = ("emerald", "amber", "blue", "purple", "rose")
PIN_COLOR_SYNONYMS: dict[str, str] = {
    "green": "emerald",
    "yellow": "amber",
    "orange": "amber",
    "cyan": "blue",
    "sky": "blue",
    "violet": "purple",
    "magenta": "purple",
    "red": "rose",
    "pink": "rose",
}
VALID_EDGE_SLOTS = ("first_frame", "last_frame", "reference", "audio_drive", "video_ref")
EDGE_SLOT_SYNONYMS: dict[str, str] = {
    "start_frame": "first_frame",
    "end_frame": "last_frame",
    "ref": "reference",
    "reference_image": "reference",
    "audio": "audio_drive",
    "reference_audio": "audio_drive",
    "video": "video_ref",
    "reference_video": "video_ref",
}


def normalize_pin_colors(raw_colors: Any) -> tuple[list[str], list[str]]:
    """Normalize pin colors (mapping common synonyms) and return `(valid_colors, invalid_tokens)`."""
    tokens = _as_str_list(raw_colors)
    valid: list[str] = []
    invalid: list[str] = []
    for tok in tokens:
        low = tok.strip().lower()
        if not low:
            continue
        mapped = PIN_COLOR_SYNONYMS.get(low, low)
        if mapped in VALID_PIN_COLORS:
            if mapped not in valid:
                valid.append(mapped)
        else:
            invalid.append(tok)
    return valid, invalid


def normalize_edge_slot(raw_slot: Any) -> tuple[str | None, str | None]:
    """Normalize an edge slot value, returning `(canonical_slot, error_msg)`."""
    if raw_slot is None:
        return None, None
    s = str(raw_slot).strip().lower()
    if not s or s == "none":
        return None, None
    mapped = EDGE_SLOT_SYNONYMS.get(s, s)
    if mapped in VALID_EDGE_SLOTS:
        return mapped, None
    return None, (
        f"不支持的连线槽位 '{raw_slot}'，可选值为: {', '.join(VALID_EDGE_SLOTS)}"
    )


def _as_str_list(val: Any) -> list[str]:
    """Normalize scalar string or iterable to a clean `list[str]` (never iterating string chars!)."""
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance((val), (list, tuple, set)):
        out: list[str] = []
        for item in val:
            if item is None:
                continue
            s = str(item).strip()
            if s:
                out.append(s)
        return out
    s = str(val).strip()
    return [s] if s else []


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 1) -> int:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        m = re.search(r"-?\d+", val)
        if m:
            return int(m.group(0))
    return default


def _parse_iso_utc_ts(raw: str | datetime | None) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, datetime):
        return (raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)).timestamp()
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)).timestamp()
    except ValueError:
        return 0.0


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    import app.agents.canvas_ops as _ops_facade

    try:
        await _ops_facade.publish_canvas_event(canvas_id, event)
    except Exception:
        pass


def serialize_node_for_sse(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": float(n.position_x),
        "position_y": float(n.position_y),
        "width": float(n.width) if n.width is not None else None,
        "height": float(n.height) if n.height is not None else None,
        "config": dict(n.config or {}),
        "output": dict(n.output or {}),
        "summary": n.summary or "",
        "version": int(n.version or 1),
    }


def serialize_edge_for_sse(e: CanvasEdge) -> dict[str, Any]:
    return {
        "id": e.id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
    }


def _node_snapshot(n: CanvasNode) -> dict[str, Any]:
    return {
        "id": n.id,
        "canvas_id": n.canvas_id,
        "node_type": n.node_type,
        "title": n.title,
        "status": n.status,
        "execution_mode": n.execution_mode,
        "position_x": float(n.position_x),
        "position_y": float(n.position_y),
        "width": float(n.width) if n.width is not None else None,
        "height": float(n.height) if n.height is not None else None,
        "config": dict(n.config or {}),
        "output": dict(n.output or {}),
        "summary": n.summary or "",
        "version": int(n.version or 1),
        "updated_at": n.updated_at.isoformat() if n.updated_at else "",
    }


def _edge_snapshot(e: CanvasEdge) -> dict[str, Any]:
    return {
        "id": e.id,
        "canvas_id": e.canvas_id,
        "source_node_id": e.source_node_id,
        "target_node_id": e.target_node_id,
        "source_handle": e.source_handle,
        "target_handle": e.target_handle,
        "edge_meta": dict(e.edge_meta or {}),
    }


def _node_has_content(n: CanvasNode) -> bool:
    if is_group_node(n):
        return False
    out = dict(n.output or {})
    if str(out.get("url") or "").strip():
        return True
    if str(out.get("text") or "").strip():
        return True
    if list(out.get("versions") or []):
        return True
    return False


async def _check_node_writable(
    node: CanvasNode,
    deps: AgentDeps,
) -> str | None:
    """Return error reason if node cannot be mutated right now, else None."""
    import app.agents.canvas_ops as _ops_facade

    cfg = dict(node.config or {})
    if cfg.get("locked"):
        return f"节点「{node.title or node.id}」已锁定，拒绝修改（如需修改请提示用户在节点菜单中解锁）"
    if node.id in deps.active_node_ids:
        return f"节点「{node.title or node.id}」正由用户拖拽或编辑中，暂不可修改"
    if node.status in ("generating", "queued") or await _ops_facade.is_node_locked(node.id):
        return f"节点「{node.title or node.id}」正在生成中，请等待生成结束后再修改"
    return None


def _is_asset_authorized(
    asset: Asset,
    *,
    canvas: Canvas,
    requester_user_id: str | None,
    asset_canvas: Canvas | None = None,
    authorized_canvas_ids: set[str] | None = None,
) -> bool:
    meta = dict(asset.meta or {})
    if meta.get("deleted_from_library"):
        return False
    owner = meta.get("user_id")
    if requester_user_id and owner == requester_user_id:
        return True
    if asset.canvas_id and asset.canvas_id == canvas.id:
        return True
    if asset.canvas_id and authorized_canvas_ids and asset.canvas_id in authorized_canvas_ids:
        return True
    if (
        asset_canvas is not None
        and canvas.folder_id
        and asset_canvas.folder_id == canvas.folder_id
        and asset_canvas.space_type == canvas.space_type
        and asset_canvas.team_id == canvas.team_id
    ):
        return True
    if (
        canvas.space_type == "team"
        and meta.get("space_type") == "team"
        and bool(meta.get("saved"))
    ):
        if asset_canvas is not None and asset_canvas.team_id and canvas.team_id:
            return asset_canvas.team_id == canvas.team_id
        return True
    return False


def _is_template_authorized(
    tpl: WorkflowTemplate,
    *,
    canvas: Canvas,
    requester_user_id: str | None,
    accessible_team_ids: set[str] | None = None,
) -> bool:
    if tpl.space_type == "public":
        return True
    if tpl.space_type == "personal":
        return bool(requester_user_id and tpl.user_id == requester_user_id)
    if tpl.space_type == "team":
        tpl_tid = str((tpl.graph_data or {}).get("team_id") or "").strip()
        if tpl_tid:
            if accessible_team_ids is not None:
                return tpl_tid in accessible_team_ids
            return bool(canvas.space_type == "team" and canvas.team_id and canvas.team_id == tpl_tid)
        if requester_user_id and tpl.user_id == requester_user_id:
            return True
        return bool(
            canvas.space_type == "team"
            and not canvas.team_id
            and canvas.user_id
            and tpl.user_id == canvas.user_id
        )
    return bool(requester_user_id and tpl.user_id == requester_user_id)
