"""Project an immutable version onto the active output in every editing path."""

from __future__ import annotations

import copy
import re
from typing import Any

from app.core.canvas_values import _safe_int

VERSIONED_MEDIA_OUTPUT_KEYS = (
    "url",
    "thumbnail_url",
    "object_key",
    "asset_id",
    "last_frame_url",
    "extra_image_urls",
    "prompt",
    "text",
    "transcript",
    "mime_type",
    "model_id",
    "ratio",
    "resolution",
    "duration",
    "width",
    "height",
    "fps",
    "has_audio",
    "has_audio_signal",
    "audio_mismatch",
    "duration_sec",
    "purpose",
    "operation",
    "frame_request",
    "frame_sample",
    "subtitle_position",
    "pause_edit",
    "image_revision",
    "origin_version",
    "origin_node_id",
    "origin_unavailable",
    "ancestor_node_id",
    "ancestor_version",
    "ancestor_unavailable",
    "size_bytes",
    "seed",
    "vendor_task_id",
    "is_draft",
    "track_type",
    "track_description",
    "dubbed_video_url",
    "subtitle",
    "subtitle_error",
    "subtitle_srt",
    "subtitle_source_srt",
    "subtitle_text",
    "subtitle_srt_url",
    "subtitle_source_srt_url",
    "audio_clip_processed",
    "transcript_reference",
    "web_search_calls",
    "layers_manifest",
    "z_index",
    "layer_name",
    "layer_description",
    "bounding_box",
    "text_recognition",
    "source",
    "generation_provider",
    "voice_clone_id",
    "is_uploaded",
    "output_format",
    "first_frame_url",
    "reasoning",
    "storage_provider",
    "fps",
)


def _version_source(chosen: dict[str, Any]) -> str | None:
    source = chosen.get("source")
    if source in ("upload", "generated"):
        return source
    if isinstance(chosen.get("is_uploaded"), bool):
        return "upload" if chosen["is_uploaded"] else "generated"
    if re.match(r"^(本地上传|拖入上传|粘贴上传|上传素材|本地导入)\s*[:：]", str(chosen.get("prompt") or "")):
        return "upload"
    if chosen.get("generation_provider") or chosen.get("model_id") or chosen.get("vendor_task_id"):
        return "generated"
    return None


def _project_version(output: dict[str, Any], chosen: dict[str, Any], number: int | None) -> str | None:
    """The selected version owns file metadata. Keep node-wide associations intact."""
    before = tuple(output.get(k) for k in ("active_version", "active_version_id", "url", "object_key"))
    for key in VERSIONED_MEDIA_OUTPUT_KEYS:
        if key in chosen:
            output[key] = chosen[key]
        else:
            output.pop(key, None)
    if number is not None:
        output["active_version"] = number
    version_id = str(chosen.get("id") or "").strip()
    if version_id:
        output["active_version_id"] = version_id
    else:
        output.pop("active_version_id", None)
    output.pop("error", None)
    if before != tuple(output.get(k) for k in ("active_version", "active_version_id", "url", "object_key")):
        for key in ("media_caption", "media_caption_url", "media_caption_key", "media_caption_source"):
            output.pop(key, None)
    source = _version_source(chosen)
    if source:
        output["source"] = source
    return source


def append_edit(
    output: dict[str, Any],
    entry: dict[str, Any],
    previous: int | None,
    *,
    keep: tuple[str, ...] = (),
    limit: int | None = None,
) -> int:
    """Append above the whole history, even after selecting an older version.

    A local edit has no claim on a previous paid task, draft ID or cached
    subtitle. Callers may explicitly carry over unchanged track/layer metadata.
    """
    history = [v for v in output.get("versions") or [] if isinstance(v, dict)]
    number = 1 + max(
        previous or 0, _safe_int(output.get("active_version"), 0), *(_safe_int(v.get("version"), 0) for v in history)
    )
    for key in keep:
        if key in output:
            entry.setdefault(key, output[key])
    entry["version"] = number
    history.append(entry)
    _project_version(output, entry, number)
    output["versions"] = history[-limit:] if limit and limit > 0 else history
    output["error"] = None
    for key in ("versions_trimmed", "versions_count", "versions_max_version"):
        output.pop(key, None)
    return number


def activate_version(
    output: dict[str, Any], chosen: dict[str, Any], number: int | None, config: dict[str, Any]
) -> dict[str, Any]:
    """Update a *copy* of output in place, returning the corresponding config."""
    source = _project_version(output, chosen, number)
    if not source:
        return config
    config = dict(config)
    params = dict(config["params"]) if isinstance(config.get("params"), dict) else {}
    for target in (params, config):
        target.pop("source", None)
        target.pop("is_uploaded", None)
    if source == "upload":
        params.update(source="upload", is_uploaded=True)
        params.pop("draft_task_id", None)
    if params or "params" in config:
        config["params"] = params
    return config


def video_resolution_label(width: int | None, height: int | None) -> str | None:
    if not width or not height or width <= 0 or height <= 0:
        return None
    short = min(width, height)
    if short >= 2000:
        return "4K"
    if short >= 1400:
        return "2K"
    if short >= 1000:
        return "1080p"
    if short >= 680:
        return "720p"
    if short >= 420:
        return "480p"
    return f"{short}p"


def effective_version(output: dict[str, Any], row_number: int | None) -> int | None:
    """Resolve historical selection by stable id, then number. Never guess through conflicting pointers."""
    history = output.get("versions") or []
    if not isinstance(history, list) or not all(isinstance(entry, dict) for entry in history):
        return None
    rows = history
    raw = output.get("active_version")
    active = _safe_int(raw, 0)
    if raw is not None and (isinstance(raw, bool) or active < 1 or str(active) != str(raw)):
        return None
    version_id = output.get("active_version_id")
    if not rows:
        return active or row_number or 1
    if version_id:
        linked = [_safe_int(v.get("version"), 0) for v in rows if v.get("id") == version_id]
        if len(linked) != 1 or not linked[0] or (active and active != linked[0]):
            return None
        active = linked[0]
    number = active or row_number or 1
    matched = [v for v in rows if _safe_int(v.get("version"), 0) == number]
    if len(matched) != 1:
        return None
    row = matched[0]
    # A stable object key can legitimately have two different signed URLs.
    key = "object_key" if row.get("object_key") and output.get("object_key") else "url"
    if row.get(key) and output.get(key) and row[key] != output[key]:
        return None
    return number


def unique_version(output: dict[str, Any] | None, number: int) -> dict[str, Any] | None:
    history = (output or {}).get("versions")
    if not isinstance(history, list) or number < 1:
        return None
    # Older writers normalized numeric strings and trimmed stable IDs. A
    # second matching pointer must not become selectable via that fallback.
    matches = [row for row in history if isinstance(row, dict) and _safe_int(row.get("version"), 0) == number]
    if len(matches) != 1 or str(matches[0].get("version")) != str(number):
        return None
    stable_id = str(matches[0].get("id") or "").strip()
    if (
        stable_id
        and sum(isinstance(row, dict) and str(row.get("id") or "").strip() == stable_id for row in history) != 1
    ):
        return None
    return matches[0]


def split_version_snapshot(
    source_id: str, chosen: dict[str, Any], number: int, config: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A new history starts at v1. Its parent is the actual selection, even on a second split."""
    entry = copy.deepcopy(chosen)
    entry.pop("id", None)
    if not (entry.get("ancestor_node_id") or entry.get("ancestor_unavailable")):
        parent = entry.get("origin_node_id")
        if parent and parent != source_id:
            entry["ancestor_node_id"] = parent
            if entry.get("origin_version"):
                entry["ancestor_version"] = entry["origin_version"]
        elif entry.get("origin_unavailable"):
            entry["ancestor_unavailable"] = True
    entry.pop("origin_unavailable", None)
    entry.update(version=1, operation="版本拆分", origin_node_id=source_id, origin_version=number)
    cfg = {**copy.deepcopy(config or {}), "prompt": str(entry.get("prompt") or ""), "locked": False}
    if isinstance(entry.get("timeline_spec"), dict):
        # The independent project and its matching render both start at r1.
        entry["timeline_spec"]["revision"] = 1
        cfg["timeline_spec"] = copy.deepcopy(entry["timeline_spec"])
    else:
        cfg.pop("timeline_spec", None)
    output = {k: v for k, v in entry.items() if k not in ("timeline_spec", "version")}
    output["versions"] = [entry]
    return output, activate_version(output, entry, 1, cfg)
