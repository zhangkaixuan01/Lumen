"""Match active media to a completed task or a delivery without exposing media URLs."""

from __future__ import annotations

import hashlib
import json
import zlib
from typing import TYPE_CHECKING, Any

from app.core.media_versions import effective_version

if TYPE_CHECKING:
    from app.models.canvas import CanvasNode


def receipt_digest(data: Any) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def content_key(n: CanvasNode) -> str:
    return _key(n.id, n.node_type, n.version, n.output or {}, n.config or {})


def snapshot_key(before: dict[str, Any]) -> str:
    return _key(
        before.get("id"),
        before.get("node_type"),
        before.get("version"),
        before.get("output") or {},
        before.get("config") or {},
    )


def _key(node_id: str | None, kind: str | None, version: int | None, out: dict, config: dict) -> str:
    return receipt_digest(
        [
            node_id,
            kind,
            out.get("active_version") or version,
            out.get("active_version_id"),
            out.get("object_key"),
            out.get("url"),
            out.get("asset_id"),
            out.get("first_frame_url"),
            out.get("text"),
            out.get("transcript"),
            out.get("duration"),
            out.get("last_frame_url"),
            config.get("timeline_spec"),
        ]
    )


def output_problem(node: CanvasNode) -> str:
    out = node.output or {}
    if node.status in ("queued", "generating", "planning", "needs_review"):
        return "待确认或生成中"
    if node.status in ("failed", "error", "cancelled", "canceled") or out.get("error"):
        return "任务未成功"
    key = "text" if node.node_type == "text" else "url"
    if not isinstance(out.get(key), str) or not out[key].strip():
        return "缺少正文" if key == "text" else "没有成品文件"
    if effective_version(out, node.version) is None:
        return "版本信息冲突"
    return ""


def derived_ids(output: Any) -> set[str]:
    if not isinstance(output, dict):
        return set()
    ids = [output.get("spawned_subtitle_node_id")]
    for field in ("spawned_audio_derived_node_ids", "spawned_layer_node_ids"):
        if isinstance(items := output.get(field), list):
            ids.extend(items)
    return {item for item in ids if isinstance(item, str) and item}


def preview_checksum(node: CanvasNode) -> int:
    """Fast UI change detector only. Downloads always verify the full content key."""
    field = "text" if node.node_type == "text" else "url"
    return zlib.adler32(node.output[field].encode())


def candidate_matches(node: CanvasNode | None, choice: dict[str, Any]) -> bool:
    if node is None or node.id != choice.get("node_id") or output_problem(node):
        return False
    out = node.output or {}
    version = choice.get("version")
    draft = (node.config or {}).get("timeline_spec") if node.node_type == "video" else None
    return (
        (
            version == effective_version(out, node.version)
            or (version is None and not out.get("versions") and not out.get("active_version"))
        )
        and choice.get("version_id") == (out.get("active_version_id") or None)
        and choice.get("preview_checksum") == preview_checksum(node)
        and choice.get("draft") == (draft.get("revision") if isinstance(draft, dict) else None)
        and (not choice.get("content") or choice["content"] == content_key(node))
    )
