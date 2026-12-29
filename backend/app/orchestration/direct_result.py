"""Merge a generation candidate into the locked node. The runner owns commit and delivery."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.ops.event_snapshots import _edge_snapshot
from app.core.media_versions import VERSIONED_MEDIA_OUTPUT_KEYS, effective_version
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.voice_clone import UserVoiceClone
from app.orchestration.derived_outputs import DerivedChanges, stage_audio_outputs, stage_layers, stage_subtitle
from app.orchestration.direct_inputs import GenerationInput, next_version
from app.orchestration.generation_rules import (
    _MAX_NODE_VERSIONS,
    _coerce_bool,
)
from app.orchestration.voice_backfill import VoiceCardSnapshot, stage_voice_backfill
from app.storage import StorageProvider


@dataclass(frozen=True, slots=True, kw_only=True)
class VoiceResolution:
    clone_id: str
    row: UserVoiceClone | None
    source_url: str
    model_spec: str
    upstream_url: str
    explicit_url: str
    param_url: str
    upstream_title: str
    migrated: bool
    mismatched: bool
    dashscope: bool
    from_card: bool
    connected: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class AudioOutput:
    duration: float | None
    suppress_fallback: bool
    purpose: str | None
    subtitle: Any = None
    srt: str | None = None
    voice: VoiceResolution | None = None
    stems: list[dict[str, Any]] = field(default_factory=list)
    dubbed_video: dict[str, Any] | None = None
    title_suffix: str = ""


@dataclass(frozen=True, slots=True)
class ImageOutput:
    layers: list[dict[str, Any]]
    ratio: str
    transparent_bg: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class Candidate:
    entry: dict[str, Any]
    summary: str
    provider_name: str | None
    pending_assets: list[Asset] = field(default_factory=list)
    image: ImageOutput | None = None
    audio: AudioOutput | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class StagedOutput:
    node: CanvasNode
    output: dict[str, Any]
    changes: DerivedChanges
    version: int
    prompt: str
    summary: str
    title: str
    cover_url: str | None
    canvas_cards: list[dict[str, Any]] | None
    folder_cards: tuple[str, list[dict[str, Any]], list[str]] | None

    def for_caller(self, *, include_edges: bool = False) -> dict[str, Any]:
        # Undo snapshots belong only to the worker, never to the stored output or SSE.
        result = dict(self.output)
        if include_edges:
            if self.changes.subtitle_edit:
                result["_subtitle_edit"] = self.changes.subtitle_edit
            edges = [*self.changes.spawned_layer_edges, *self.changes.spawned_audio_derived_edges]
            if self.changes.spawned_sub_edge is not None:
                edges.append(self.changes.spawned_sub_edge)
            if edges:
                result["_derived_edges"] = {edge.id: _edge_snapshot(edge) for edge in edges}
        for key, before in (
            ("_updated_layer_group_before", self.changes.updated_layer_group_before),
            ("_updated_subtitle_group_before", self.changes.updated_subtitle_group_before),
            ("_updated_audio_derived_group_before", self.changes.updated_audio_derived_group_before),
        ):
            if before is not None:
                result[key] = before
        return result


def _same_model(config: dict[str, Any], inputs: GenerationInput) -> bool:
    current_model = str(config.get("model") or "").strip()
    return (None if current_model.lower() in ("", "auto") else current_model) == inputs.model_spec


def _same_voice_selection(config: dict[str, Any], inputs: GenerationInput) -> bool:
    params = config.get("params")
    params = params if isinstance(params, dict) else {}
    return _same_model(config, inputs) and all(
        params.get(k) == inputs.params.get(k)
        for k in (
            "voice_clone_id",
            "voice_id",
            "voice",
            "speaker_id",
            "voice_reference_audio_url",
            "reference_audios",
            "reference_video_url",
            "reference_videos",
            "character_ids",
        )
    )


def merge_config(config: dict[str, Any], inputs: GenerationInput, audio: AudioOutput | None) -> dict[str, Any]:
    """Preserve edits made during generation, including a new voice selection."""
    fresh = dict(config)
    for key in ("is_uploaded", "source", "last_skip_reason"):
        fresh.pop(key, None)
    original = fresh.get("params")
    params = dict(original) if isinstance(original, dict) else {}
    for key in ("is_uploaded", "source", "confirm_overwrite", "last_skip_reason"):
        params.pop(key, None)
    if audio and _same_model(config, inputs):
        if (
            audio.purpose
            and not str(params.get("purpose") or "").strip()
            and params.get("purpose") == inputs.params.get("purpose")
        ):
            params["purpose"] = str(audio.purpose)
        voice = audio.voice
        if voice and _same_voice_selection(config, inputs):
            current = str(params.get("voice_clone_id") or "").strip()
            if voice.migrated or (not current and not voice.from_card and not voice.connected):
                params["voice_clone_id"] = voice.clone_id
            if voice.migrated:
                for key in ("voice_id", "voice"):
                    if voice.mismatched or voice.dashscope or not str(params.get(key) or "").strip().startswith("S_"):
                        params.pop(key, None)
    if params or isinstance(original, dict):
        fresh["params"] = params
    return fresh


async def stage_result(
    *,
    db: AsyncSession,
    node: CanvasNode,
    canvas: Canvas | None,
    storage: StorageProvider,
    inputs: GenerationInput,
    candidate: Candidate,
    is_ark_audio_15: bool,
    requester_user_id: str | None,
    execution_mode: str,
    matched_cards: list[dict[str, Any]],
    voice_cards: VoiceCardSnapshot | None,
) -> StagedOutput:
    node_id, canvas_id = node.id, node.canvas_id
    prompt, params = inputs.prompt, inputs.params
    pending_summary, old_next_ver = candidate.summary, inputs.next_version
    result_entry = dict(candidate.entry)
    generated_provider_name = candidate.provider_name
    audio, image = candidate.audio, candidate.image
    voice = audio.voice if audio and _same_voice_selection(node.config or {}, inputs) else None
    db.add_all(candidate.pending_assets)
    fresh_output = dict(node.output or {})
    fresh_versions: list[dict[str, Any]] = [
        dict(v) for v in list(fresh_output.get("versions") or []) if isinstance(v, dict)
    ]

    # A legacy upload may only have a top-level URL. Preserve it as a selectable
    # version before an in-place correction replaces that URL.
    edit = result_entry.get("image_revision")
    if (
        not fresh_versions
        and isinstance(edit, dict)
        and edit.get("id") == node_id
        and fresh_output.get("url")
        and fresh_output.get("url") == inputs.prev_output.get("url")
        and effective_version(fresh_output, node.version) == edit.get("version")
        and fresh_output.get("active_version_id") == edit.get("version_id")
    ):
        prior = {key: fresh_output[key] for key in VERSIONED_MEDIA_OUTPUT_KEYS if key in fresh_output}
        prior["version"] = edit["version"]
        if edit.get("version_id"):
            prior["id"] = edit["version_id"]
        fresh_versions.append(prior)

    next_ver = next_version(node.version, {**fresh_output, "versions": fresh_versions})
    if pending_summary:
        if next_ver != old_next_ver and f" v{old_next_ver}:" in pending_summary:
            pending_summary = pending_summary.replace(f" v{old_next_ver}:", f" v{next_ver}:", 1)
        node.summary = pending_summary

    if node.node_type in ("image", "video", "audio"):
        result_entry["source"] = "generated"
        if generated_provider_name:
            result_entry["generation_provider"] = generated_provider_name

    fresh_cfg = merge_config(node.config or {}, inputs, audio)
    if fresh_cfg != node.config:
        node.config = fresh_cfg
        flag_modified(node, "config")

    version_item = {
        "version": next_ver,
        "prompt": prompt,
        "created_at": datetime.now(UTC).isoformat(),
        **result_entry,
    }
    updated_versions = [*fresh_versions, version_item][-_MAX_NODE_VERSIONS:]
    merged_output: dict[str, Any] = {
        **result_entry,
        "prompt": prompt,
        "active_version": next_ver,
        "versions": updated_versions,
        "error": None,
    }
    derived_id = str(fresh_output.get("derived_dubbed_video_node_id") or "").strip()
    if derived_id and node.node_type == "audio":
        merged_output["derived_dubbed_video_node_id"] = derived_id

    node.status = "done"
    node.output = merged_output
    node.version = next_ver
    flag_modified(node, "output")

    candidate_cover_url: str | None = (
        str(result_entry["url"])
        if (canvas is not None and not canvas.cover_url and node.node_type == "image" and result_entry.get("url"))
        else None
    )

    changes = DerivedChanges()

    if audio and (audio.srt or (_coerce_bool(params.get("subtitles"), default=False) and not audio.suppress_fallback)):
        node = await stage_subtitle(
            db=db,
            node=node,
            changes=changes,
            merged_output=merged_output,
            prompt=prompt,
            result_entry=result_entry,
            raw_audio_subtitle_srt=audio.srt,
            raw_audio_subtitle=audio.subtitle,
            raw_audio_duration=audio.duration,
            is_ark_audio_15=is_ark_audio_15,
        )

    if image and image.layers:
        node = await stage_layers(
            db=db,
            node=node,
            changes=changes,
            merged_output=merged_output,
            canvas_id=canvas_id,
            node_id=node_id,
            execution_mode=execution_mode,
            prompt=prompt,
            params=params,
            ratio=image.ratio,
            transparent_bg=image.transparent_bg,
            generated_provider_name=generated_provider_name,
            extra_layer_entries=image.layers,
        )

    if audio and (audio.stems or audio.dubbed_video):
        node = await stage_audio_outputs(
            db=db,
            node=node,
            changes=changes,
            merged_output=merged_output,
            canvas_id=canvas_id,
            node_id=node_id,
            execution_mode=execution_mode,
            prompt=prompt,
            allow_video_discovery=not inputs.prev_output.get("derived_dubbed_video_node_id"),
            generated_provider_name=generated_provider_name,
            extra_audio_stem_entries=audio.stems,
            dubbed_video_entry=audio.dubbed_video,
            dubbed_video_title_suffix=audio.title_suffix,
        )

    node_summary = str(node.summary or "")
    node_title = str(node.title or "")
    backfilled_canvas_cards_sse: list[dict[str, Any]] | None = None
    backfilled_folder_cards_sse: tuple[str, list[dict[str, Any]], list[str]] | None = None

    if voice and voice_cards is not None:
        backfilled_canvas_cards_sse, backfilled_folder_cards_sse = await stage_voice_backfill(
            db=db,
            storage=storage,
            canvas_id=canvas_id,
            node_title=node_title,
            owner_user_id=inputs.owner_user_id,
            requester_user_id=requester_user_id,
            matched_cards=matched_cards,
            voice_cards=voice_cards,
            resolved_voice_clone_id=voice.clone_id,
            resolved_vc_row=voice.row,
            resolved_vc_source_url=voice.source_url,
            resolved_vc_model_spec=voice.model_spec,
            explicit_raw_audio_url=voice.explicit_url,
            param_ref_audio_url=voice.param_url,
            upstream_raw_audio_url=voice.upstream_url,
            upstream_title_vc=voice.upstream_title,
        )

    return StagedOutput(
        node=node,
        output=merged_output,
        changes=changes,
        version=next_ver,
        prompt=fresh_cfg.get("prompt") or "",
        summary=node_summary,
        title=node_title,
        cover_url=candidate_cover_url,
        canvas_cards=backfilled_canvas_cards_sse,
        folder_cards=backfilled_folder_cards_sse,
    )
