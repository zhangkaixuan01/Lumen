"""Text actually consumed by slotted generation and its pre-dispatch guard."""

from typing import Any

from app.models.canvas import CanvasNode


def _has_valid_media_caption(out: dict[str, Any]) -> bool:
    if not out.get("media_caption"):
        return False
    cur_url = str(out.get("url") or "").strip()
    cap_url = str(out.get("media_caption_url") or "").strip()
    if cur_url:
        return bool(cur_url and cap_url == cur_url)
    return True


def context_line(source: CanvasNode) -> str:
    out = source.output or {}
    if source.node_type == "text":
        body = str(out["text"])[:600] if out.get("text") else source.summary
        return f"[{source.title or '文本'}]: {body}" if body else ""
    title = source.title or source.node_type
    if _has_valid_media_caption(out):
        return f"[{title} 多模态解析]: {str(out['media_caption'])[:700]}"
    return f"[{title}]: {source.summary}" if source.summary else ""
