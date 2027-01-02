"""Direct fast-path runner for node generation (upstream refs, audio subtitles, multi-version, sandbox)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm.exc import StaleDataError

from app.agents.character_cards import (
    classify_image_studio_char_card_policy,
    exclude_literal_characters,
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
    normalize_ark_asset_id,
    resolve_character_card_live_urls,
)
from app.core.client_ip import get_current_client_ip
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.redis import (
    acquire_node_lock,
    publish_canvas_event,
    release_node_lock,
    renew_node_lock,
)
from app.core.video_audio import video_audio_params
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.user import User
from app.orchestration.audio_subtitles import _build_subtitle_markdown as _build_subtitle_markdown
from app.orchestration.audio_subtitles import (
    _extract_dialogue_for_subtitle_fallback as _extract_dialogue_for_subtitle_fallback,
)
from app.orchestration.audio_subtitles import _format_srt_ts as _format_srt_ts
from app.orchestration.direct_audio import generate_audio
from app.orchestration.direct_dispatch import Dispatch, GenerationIO
from app.orchestration.direct_dispatch import ExecutionCancelledError as ExecutionCancelledError
from app.orchestration.direct_dispatch import GenerationAttempt as GenerationAttempt
from app.orchestration.direct_dispatch import NodeLockBusyError as NodeLockBusyError
from app.orchestration.direct_dispatch import NodeLockLostError as NodeLockLostError
from app.orchestration.direct_image import generate_image
from app.orchestration.direct_inputs import (
    CardReferences,
    DirectInputs,
    GenerationInput,
    VisualContext,
    next_version,
    prepare_prompt,
    resolve_image_settings,
    split_inputs,
)
from app.orchestration.direct_models import resolve_direct_model
from app.orchestration.direct_result import StagedOutput, stage_result
from app.orchestration.direct_sandbox import generate_sandbox
from app.orchestration.direct_text import generate_text
from app.orchestration.direct_video import generate_video
from app.orchestration.generation_rules import _CANONICAL_IMAGE_RATIO_SET as _CANONICAL_IMAGE_RATIO_SET
from app.orchestration.generation_rules import _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES as _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES
from app.orchestration.generation_rules import (
    _SEED_AUDIO_1_5_TA2A_MAX_BYTES,
    _SEED_AUDIO_1_5_TI2A_MAX_BYTES,
    MAX_TOTAL_INLINE_BYTES_SEEDANCE,
    _coerce_bool,
    _extract_card_clean_aliases,
)
from app.orchestration.generation_rules import MAX_SPAWNED_LAYER_NODES as MAX_SPAWNED_LAYER_NODES
from app.orchestration.generation_rules import (
    MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5 as MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5,
)
from app.orchestration.generation_rules import (
    MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE as MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE,
)
from app.orchestration.generation_rules import _assemble_budgeted_media_prompt as _assemble_budgeted_media_prompt
from app.orchestration.generation_rules import _closest_canonical_image_ratio as _closest_canonical_image_ratio
from app.orchestration.generation_rules import _enforce_inline_payload_budget as _enforce_inline_payload_budget
from app.orchestration.generation_rules import (
    _filter_voice_id_for_audio_provider as _filter_voice_id_for_audio_provider,
)
from app.orchestration.generation_rules import _image_model_max_refs as _image_model_max_refs
from app.orchestration.generation_rules import _InlinePayloadBudget as _InlinePayloadBudget
from app.orchestration.generation_rules import _is_seedance_2_0_model as _is_seedance_2_0_model
from app.orchestration.generation_rules import _trim_prompt_preserving_tags as _trim_prompt_preserving_tags
from app.orchestration.generation_rules import (
    sort_incoming_edges_deterministically as sort_incoming_edges_deterministically,
)
from app.orchestration.input_references import _is_derived_provenance_edge as _is_derived_provenance_edge
from app.orchestration.input_references import _substitute_at_tokens_in_place as _substitute_at_tokens_in_place
from app.orchestration.input_references import compute_node_input_ref_mapping as compute_node_input_ref_mapping
from app.orchestration.input_references import format_node_input_ref_mapping as format_node_input_ref_mapping
from app.orchestration.media_processing import _prepare_layer_decomp_image_sync as _prepare_layer_decomp_image_sync
from app.orchestration.media_result import persist_media_result as _persist_media_result
from app.orchestration.node_lease import NodeLease
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.orchestration.sandbox import synthesize_sandbox_text
from app.orchestration.upstream_media import _collect_slotted_upstream_context as _collect_slotted_upstream_context
from app.orchestration.upstream_media import _encode_url_for_cloud_provider as _encode_url_for_cloud_provider
from app.orchestration.upstream_media import _has_valid_media_caption as _has_valid_media_caption
from app.orchestration.upstream_media import _is_uploaded_media_node as _is_uploaded_media_node
from app.orchestration.upstream_media import (
    _resolve_ref_tokens_to_provider_urls as _resolve_ref_tokens_to_provider_urls,
)
from app.orchestration.upstream_media import _resolve_ref_tokens_with_labels as _resolve_ref_tokens_with_labels
from app.orchestration.upstream_media import _SlottedUpstreamContext
from app.orchestration.upstream_media import collect_upstream_context as collect_upstream_context
from app.orchestration.upstream_media import fetch_upstream_nodes as fetch_upstream_nodes
from app.orchestration.video_plan import resolve_video_plan
from app.orchestration.video_poll import poll_inputs
from app.orchestration.video_pricing import VideoQuoteChangedError
from app.orchestration.voice_backfill import (
    VoiceCardSnapshot,
)
from app.orchestration.voice_backfill import (
    _select_unambiguous_card_for_vc_backfill_with_reason as _select_unambiguous_card_for_vc_backfill_with_reason,
)
from app.providers import ModelRegistry
from app.providers.base import ProgressCallback
from app.services import direct_jobs
from app.services.canvas_delivery import acknowledge_sync, reserve_sync
from app.services.usage_audit import (
    audit_scope,
    begin_audit,
    current_audit_context_var,
)
from app.storage import StorageProvider
from app.storage.generation import GenerationUploads, current_uploads

logger = logging.getLogger(__name__)


async def _call_persist_media_result(
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    media_url: str | None,
    media_bytes: bytes | None,
    mime_type: str,
    *,
    owner_user_id: str | None = None,
    prompt: str = "",
    media_type_override: str | None = None,
    sandbox_video_preview: bool = False,
    max_mirror_bytes: int | None = None,
    pending_assets: list[Asset] | None = None,
    local_copy_path: Path | None = None,
) -> dict[str, Any]:
    """Invoke `_persist_media_result` passing optional kwargs only when supported (monkeypatch-safe)."""
    sig_params = inspect.signature(_persist_media_result).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    extra_kw: dict[str, Any] = {}
    if media_type_override is not None and (has_var_kw or "media_type_override" in sig_params):
        extra_kw["media_type_override"] = media_type_override
    if sandbox_video_preview and (has_var_kw or "sandbox_video_preview" in sig_params):
        extra_kw["sandbox_video_preview"] = True
    if max_mirror_bytes is not None and (has_var_kw or "max_mirror_bytes" in sig_params):
        extra_kw["max_mirror_bytes"] = max_mirror_bytes
    if pending_assets is not None and (has_var_kw or "pending_assets" in sig_params):
        extra_kw["pending_assets"] = pending_assets
    if local_copy_path is not None and (has_var_kw or "local_copy_path" in sig_params):
        extra_kw["local_copy_path"] = local_copy_path
    return await _persist_media_result(
        db,
        node,
        storage,
        media_url,
        media_bytes,
        mime_type,
        owner_user_id=owner_user_id,
        prompt=prompt,
        **extra_kw,
    )


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> bool:
    try:
        await publish_canvas_event(canvas_id, event)
        return True
    except Exception:
        return False


async def _publish_result(
    *,
    db: AsyncSession,
    staged: StagedOutput,
    canvas_id: str,
    node_id: str,
    run_id: str | None,
    execution_mode: str,
    graceful_landing_active: bool,
    owner: dict[str, str | int] | None = None,
) -> bool:
    changes = staged.changes
    delivered = await _safe_publish(
        canvas_id,
        CanvasEvent(
            type="node.output",
            canvas_id=canvas_id,
            run_id=run_id,
            node_id=node_id,
            data={
                "status": "done",
                "progress": 100,
                **(owner or {}),
                "output": staged.output,
                "summary": staged.summary,
                "version": staged.version,
                "prompt": staged.prompt,
                **(
                    {
                        "graceful_landed": True,
                        "node_title": staged.title,
                    }
                    if graceful_landing_active
                    else {}
                ),
            },
        ),
    )

    if staged.canvas_cards is not None:
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="canvas.character_cards.updated",
                canvas_id=canvas_id,
                run_id=run_id,
                data={"scope": "canvas", "items": staged.canvas_cards},
            ),
        )
    if staged.folder_cards is not None:
        bf_folder_id, bf_folder_items, bf_target_cids = staged.folder_cards
        for bf_cid in bf_target_cids:
            await _safe_publish(
                bf_cid,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=bf_cid,
                    run_id=run_id if bf_cid == canvas_id else None,
                    data={
                        "scope": "folder",
                        "folder_id": bf_folder_id,
                        "items": bf_folder_items,
                    },
                ),
            )

    if (
        changes.spawned_sub_node is not None
        or changes.spawned_layer_nodes
        or changes.spawned_audio_derived_nodes
        or changes.updated_dubbed_video_node is not None
        or changes.pushed_nodes_for_sub
        or changes.pushed_nodes_for_layers
        or changes.pushed_nodes_for_audio_derived
    ):
        from app.agents.canvas_ops import serialize_edge_for_sse, serialize_node_for_sse

        patch_nodes: list[dict[str, Any]] = []
        patch_edges: list[dict[str, Any]] = []
        seen_patch_nids: set[str] = set()

        # Hydrate full columns for any `load_only` pushed nodes before SSE serialization.
        pushed_ids_to_hydrate = list(
            dict.fromkeys(
                pn.id
                for pn in [
                    *changes.pushed_nodes_for_sub,
                    *changes.pushed_nodes_for_layers,
                    *changes.pushed_nodes_for_audio_derived,
                ]
            )
        )
        hydrated_pushed_map: dict[str, CanvasNode] = {}
        if pushed_ids_to_hydrate:
            hydrated_rows = (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.id.in_(pushed_ids_to_hydrate))
                    .execution_options(populate_existing=True)
                )
            ).all()
            hydrated_pushed_map = {hr.id: hr for hr in hydrated_rows}
            await release_readonly_tx(db)

        for sn in [
            *([changes.spawned_sub_node] if changes.spawned_sub_node is not None else []),
            *changes.spawned_layer_nodes,
            *changes.spawned_audio_derived_nodes,
            *([changes.updated_dubbed_video_node] if changes.updated_dubbed_video_node is not None else []),
            *([changes.updated_group_for_sub] if changes.updated_group_for_sub is not None else []),
            *([changes.updated_group_for_layers] if changes.updated_group_for_layers is not None else []),
            *([changes.updated_group_for_audio_derived] if changes.updated_group_for_audio_derived is not None else []),
            *[hydrated_pushed_map[pn.id] for pn in changes.pushed_nodes_for_sub if pn.id in hydrated_pushed_map],
            *[hydrated_pushed_map[pn.id] for pn in changes.pushed_nodes_for_layers if pn.id in hydrated_pushed_map],
            *[
                hydrated_pushed_map[pn.id]
                for pn in changes.pushed_nodes_for_audio_derived
                if pn.id in hydrated_pushed_map
            ],
        ]:
            if sn.id not in seen_patch_nids:
                seen_patch_nids.add(sn.id)
                patch_nodes.append(serialize_node_for_sse(sn))

        if changes.spawned_sub_edge is not None:
            patch_edges.append(serialize_edge_for_sse(changes.spawned_sub_edge))
        for led in changes.spawned_layer_edges:
            patch_edges.append(serialize_edge_for_sse(led))
        for aed in changes.spawned_audio_derived_edges:
            patch_edges.append(serialize_edge_for_sse(aed))

        patch_actor = "agent" if (execution_mode == "agent" or run_id) else "user"
        patch_data: dict[str, Any] = {
            "actor": patch_actor,
            "nodes": patch_nodes,
            "edges": patch_edges,
        }
        if run_id:
            patch_data["run_id"] = run_id

        delivered = (
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    data=patch_data,
                ),
            )
            and delivered
        )

    return delivered


async def _set_cover(db: AsyncSession, canvas_id: str, node_id: str, candidate_cover_url: str) -> None:
    is_pg_cov = db.bind is not None and db.bind.dialect.name == "postgresql"
    stmt = (
        update(Canvas)
        .where(Canvas.id == canvas_id, or_(Canvas.cover_url.is_(None), Canvas.cover_url == ""))
        .values(cover_url=candidate_cover_url)
    )
    try:
        if is_pg_cov:
            # Use the same database as the committed generation, not a global
            # session factory owned by another worker or event loop.
            async with AsyncSession(bind=db.bind) as cov_db:
                await cov_db.execute(stmt)
                await cov_db.commit()
        else:
            await db.execute(stmt)
            await db.commit()
    except Exception as cov_exc:
        logger.debug(
            "Best-effort canvas cover_url update skipped for canvas %s: %s",
            canvas_id,
            cov_exc,
        )
        if not is_pg_cov:
            with contextlib.suppress(Exception):
                await db.rollback()
            with contextlib.suppress(Exception):
                await db.scalar(
                    select(CanvasNode).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
                )


async def _collect_cards(
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    *,
    owner_user_id: str | None,
    options: DirectInputs,
    prompt: str,
    all_cards: list[dict[str, Any]],
    slotted_ctx: _SlottedUpstreamContext,
    inline_budget: _InlinePayloadBudget | None,
    is_volc_seedance_video: bool,
    decompose: bool,
) -> CardReferences:
    canvas_id = node.canvas_id
    params, eff_inpaint = options.persisted_params, options.inpaint
    if node.node_type == "image":
        _skip_img_char_cards, _require_at_img_char_cards = classify_image_studio_char_card_policy(
            prompt, params, eff_inpaint
        )
    else:
        _skip_img_char_cards, _require_at_img_char_cards = False, False
    matched_cards = (
        []
        if _skip_img_char_cards
        else match_character_cards_in_prompt(
            prompt,
            all_cards,
            None if _require_at_img_char_cards else options.character_ids,
            order_by_appearance=True,
            require_at_prefix=_require_at_img_char_cards,
        )
    )
    character_ref_images: list[str] = []
    character_ref_entries_standard: list[tuple[str, str | None, str | None]] = []
    character_ref_entries_seedance: list[tuple[str, str | None, str | None]] = []
    char_aliases_by_name_low: dict[str, list[str]] = {}
    ark_only_unusable_card_names: list[str] = []

    raw_mode_pre = str(params.get("omni_reference_task_type") or params.get("video_mode") or "").strip().lower()
    if matched_cards and node.node_type in ("image", "video") and not decompose and not options.draft_task_id:
        for mc in matched_cards:
            cname = str(mc.get("name") or "").strip().lstrip("@").strip()
            c_aliases = _extract_card_clean_aliases(mc)
            if cname and c_aliases:
                bucket_als = char_aliases_by_name_low.setdefault(cname.lower(), [])
                seen_b_low = {a.lower() for a in bucket_als}
                for al in c_aliases:
                    if al.lower() not in seen_b_low:
                        seen_b_low.add(al.lower())
                        bucket_als.append(al)

            ark_id = normalize_ark_asset_id(mc.get("ark_asset_id"))
            needs_standalone_char_ff_pre = (
                raw_mode_pre == "first_last"
                and not slotted_ctx.slot_first_frame
                and not slotted_ctx.slot_last_frame
                and not slotted_ctx.unslotted_edge_images
                and not slotted_ctx.slotted_ref_images
                and not slotted_ctx.upstream_videos
                and not slotted_ctx.upstream_audios
                and not params.get("first_frame_url")
                and not params.get("first_frame")
                and not params.get("last_frame_url")
                and not params.get("last_frame")
                and not params.get("reference_images")
                and not params.get("reference_videos")
                and not params.get("reference_audios")
            )
            need_live_urls = (
                node.node_type == "image" or not is_volc_seedance_video or not ark_id or needs_standalone_char_ff_pre
            )
            resolved_live_for_card: list[str] = []
            if need_live_urls:
                live_card_urls = await resolve_character_card_live_urls(db, canvas_id, mc)
                if live_card_urls:
                    resolved_live_for_card = [
                        u
                        for u in await _resolve_ref_tokens_to_provider_urls(
                            [
                                str(u)
                                for u in live_card_urls
                                if u and not str(u).strip().startswith(("asset://", "asset-"))
                            ],
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                            allow_ark_asset=False,
                            allow_tos_uri=False,
                            inline_budget=inline_budget,
                        )
                        if not u.startswith("asset://")
                    ]
            if (
                node.node_type == "video"
                and not is_volc_seedance_video
                and ark_id
                and not resolved_live_for_card
                and cname
            ):
                ark_only_unusable_card_names.append(cname)
            for ru in resolved_live_for_card:
                if ru not in character_ref_images:
                    character_ref_images.append(ru)
                character_ref_entries_standard.append((ru, None, cname or None))
            if is_volc_seedance_video and ark_id:
                character_ref_entries_seedance.append((ark_id, None, cname or None))
            else:
                for ru in resolved_live_for_card:
                    character_ref_entries_seedance.append((ru, None, cname or None))

    return CardReferences(
        all_cards=all_cards,
        matched=matched_cards,
        images=character_ref_images,
        standard=character_ref_entries_standard,
        seedance=character_ref_entries_seedance,
        aliases=char_aliases_by_name_low,
        ark_only=ark_only_unusable_card_names,
    )


async def _check_agent_task(db: AsyncSession, *, task_id: str, node_id: str, run_id: str | None) -> bool:
    """Read authoritative ownership even when the Redis cancellation flag is late."""
    from app.models.task import TaskItem

    with db.no_autoflush:
        row = (
            await db.execute(
                select(TaskItem.status, TaskItem.result_payload, TaskItem.target_node_id, TaskItem.run_id).where(
                    TaskItem.id == task_id
                )
            )
        ).first()
    if row is None or row.status == "cancelled":
        raise ExecutionCancelledError("任务已取消，放弃执行")
    if row.status != "running" or row.target_node_id != node_id or (run_id and row.run_id != run_id):
        raise NodeLockLostError("生成任务已不再持有当前节点")
    return bool(isinstance(row.result_payload, dict) and row.result_payload.get("stop_after_land"))


async def _restore_after_error(
    db: AsyncSession,
    lease: NodeLease,
    *,
    node_id: str,
    canvas_id: str,
    run_id: str | None,
    task_id: str | None,
    exc: BaseException,
) -> None:
    """Only Agent and legacy direct calls own status recovery here."""
    async with db.begin():
        node = await direct_jobs.locked_node(db, node_id)
        if node is None or node.canvas_id != canvas_id:
            return
        if task_id:
            # An external stop settles the node. It can already belong to a new task.
            await _check_agent_task(db, task_id=task_id, node_id=node_id, run_id=run_id)
        if isinstance(exc, ExecutionCancelledError):
            if node.status not in ("generating", "queued", "needs_review"):
                return
            status = _reset_cancelled_node_status(node)
            data = {"status": status, "progress": 0, "message": str(exc) or "任务已停止"}
        else:
            if node.status not in ("generating", "queued"):
                return
            status = "failed"
            message = "任务执行超时或被系统取消" if isinstance(exc, asyncio.CancelledError) else str(exc)
            data = {"status": status, "error": message}
        if await direct_jobs.active_job(db, node_id) or lease.lost.is_set():
            return
        node.status = status
        if status == "failed":
            node.output = {**dict(node.output or {}), "error": data["error"]}
            flag_modified(node, "output")
    await _safe_publish(
        canvas_id, CanvasEvent(type="node.status", canvas_id=canvas_id, run_id=run_id, node_id=node_id, data=data)
    )


async def execute_node_directly(
    *,
    db: AsyncSession,
    node: CanvasNode,
    prompt: str,
    models: ModelRegistry,
    storage: StorageProvider,
    model_spec: str | None = None,
    params: dict[str, Any] | None = None,
    execution_mode: str = "manual",
    requester_user_id: str | None = None,
    allow_sandbox: bool = False,
    inject_upstream_text: bool = True,
    ephemeral_inpaint: dict[str, Any] | None = None,
    literal_character_ids: list[str] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    direct_job_id: str | None = None,
    direct_job_created_at: datetime | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    on_provider_task_created: Callable[[str], Awaitable[None]] | None = None,
    resume_provider_task_id: str | None = None,
    poll_snapshot: dict[str, Any] | None = None,
    generation_attempt: GenerationAttempt | None = None,
    on_progress: ProgressCallback | None = None,
    client_ip: str | None = None,
) -> dict[str, Any]:
    """Run generation for a single node, preserve version history, mirror media to StorageProvider, and emit SSE."""
    if resume_provider_task_id and node.node_type != "video":
        raise ValueError("原视频任务的节点类型发生变化，无法安全续查")

    if poll_snapshot is not None:
        model_spec, prompt, params = poll_inputs(poll_snapshot, resume_provider_task_id or "", prompt)

    options = split_inputs(node.node_type, params, ephemeral_inpaint)
    params = options.persisted_params
    eff_inpaint = options.inpaint
    draft_task_id_param = options.draft_task_id
    node_id = node.id
    canvas_id = node.canvas_id

    lock_token = await acquire_node_lock(node_id)
    if lock_token is None:
        raise NodeLockBusyError(f"Node {node_id} is currently locked by another running task.")

    lease = NodeLease(node_id, lock_token, renew_node_lock, release_node_lock)
    audit_stack = contextlib.ExitStack()

    owner = direct_jobs.event_owner(direct_job_id, direct_job_created_at)
    if task_id:
        owner["task_id"] = task_id
    prepared: str | None = None
    graceful_landing_active = False
    graceful_landing_last_checked_mono: float = 0.0
    _GRACEFUL_LANDING_RECHECK_INTERVAL_SEC = 8.0

    async def _check_task_graceful_landing(*, allow_pre_dispatch: bool = False) -> bool:
        """True iff this task was marked `stop_after_land` by manual_stop (not reverted/deleted)."""
        nonlocal graceful_landing_active, graceful_landing_last_checked_mono
        if not task_id or (not dispatch.dispatched and not allow_pre_dispatch):
            return False
        from app.core.redis import is_task_cancelled
        from app.models.task import TaskItem

        # Always check Redis immediately (no throttle — sub-second abort for node delete / revert)
        try:
            if await is_task_cancelled(task_id):
                graceful_landing_active = False
                return False
        except Exception:
            pass

        now_mono = time.monotonic()
        if (
            graceful_landing_active
            and graceful_landing_last_checked_mono > 0.0
            and (now_mono - graceful_landing_last_checked_mono) < _GRACEFUL_LANDING_RECHECK_INTERVAL_SEC
        ):
            return True

        try:
            with db.no_autoflush:
                row = (
                    await db.execute(
                        select(TaskItem.status, TaskItem.result_payload)
                        .where(TaskItem.id == task_id)
                        .execution_options(populate_existing=True)
                    )
                ).first()
                node_exists = await db.scalar(
                    select(CanvasNode.id).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
                )
        except Exception:
            # Fail-safe: once graceful landing was verified True, a transient DB error must
            # NEVER abort an already-paid in-flight vendor call.
            return graceful_landing_active
        finally:
            with contextlib.suppress(Exception):
                await release_readonly_tx(db)

        graceful_landing_last_checked_mono = time.monotonic()
        if row is None or node_exists is None:
            graceful_landing_active = False
            return False
        cur_t_status, cur_t_payload = row
        if cur_t_status == "running" and bool(isinstance(cur_t_payload, dict) and cur_t_payload.get("stop_after_land")):
            graceful_landing_active = True
            return True
        graceful_landing_active = False
        return False

    async def _abort_if_stopped_before_vendor_call(*, allow_graceful_resume: bool = False) -> None:
        """Prevent spending vendor money if the run/task was stopped before the HTTP call left."""
        if lease.lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired before generation; aborting.")
        if cancel_check is not None:
            try:
                if await cancel_check():
                    raise ExecutionCancelledError("任务在发起模型请求前已取消")
            except (NodeLockLostError, ExecutionCancelledError):
                raise
            except Exception:
                if direct_job_id:
                    raise
        if task_id:
            from app.core.redis import is_task_cancelled

            if await is_task_cancelled(task_id):
                raise ExecutionCancelledError("任务在发起模型请求前已取消")
        if run_id:
            from app.core.redis import is_run_cancelled

            if await is_run_cancelled(run_id):
                if not (allow_graceful_resume and await _check_task_graceful_landing(allow_pre_dispatch=True)):
                    raise ExecutionCancelledError("任务在发起模型请求前已停止")
        if task_id:
            async with AsyncSession(bind=db.bind) as check_db:
                landing = await _check_agent_task(check_db, task_id=task_id, node_id=node_id, run_id=run_id)
                if not landing and not resume_provider_task_id:
                    from app.orchestration.generation_contract import verify_agent_submission

                    await verify_agent_submission(
                        check_db,
                        task_id,
                        node_id,
                        canvas_id,
                        prepared if prepared is not None else direct_jobs.config_key(initial_config),
                    )
            if landing and not allow_graceful_resume:
                raise ExecutionCancelledError("任务在发起模型请求前已停止")
        if direct_job_id and (prepared or resume_provider_task_id):
            # A fresh session also discards any cached permission decision.
            async with AsyncSession(bind=db.bind) as check_db:
                await direct_jobs.check_inputs(check_db, direct_job_id, node_id, expected_config=prepared)
        if node.node_type == "image" and "edit_source" in eff_inpaint:
            from app.orchestration.image_evidence import verify_edit_source

            async with AsyncSession(bind=db.bind) as check_db:
                await verify_edit_source(check_db, canvas_id, node_id, eff_inpaint)
        if lease.lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired before dispatch.")

    async def _report_progress(pct: int, msg: str) -> None:
        nonlocal graceful_landing_active
        if direct_job_id and await _is_execution_cancelled():
            return
        eff_msg = msg
        is_gl = graceful_landing_active
        if not is_gl and dispatch.dispatched and run_id and task_id:
            from app.core.redis import is_run_cancelled

            try:
                if await is_run_cancelled(run_id) and await _check_task_graceful_landing():
                    is_gl = True
            except Exception:
                pass
        if is_gl:
            eff_msg = "已停止后续步骤，正在等待已发起的请求返回结果…"
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                run_id=run_id,
                node_id=node_id,
                data={
                    "status": "generating",
                    **owner,
                    "progress": pct,
                    "message": eff_msg,
                    **({"graceful_landing": True} if is_gl else {}),
                },
            ),
        )
        if on_progress is not None:
            with contextlib.suppress(Exception):
                await on_progress(pct, eff_msg)

    async def _is_execution_cancelled() -> bool:
        if lease.lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired during generation; aborting.")
        if cancel_check is not None:
            try:
                if await cancel_check():
                    return True
            except NodeLockLostError:
                raise
            except Exception:
                pass
        if run_id:
            from app.core.redis import is_run_cancelled

            if await is_run_cancelled(run_id):
                if await _check_task_graceful_landing():
                    return False
                return True
        return False

    uploads = GenerationUploads(storage, _is_execution_cancelled)
    upload_scope = None
    dispatch = Dispatch(
        attempt=generation_attempt or GenerationAttempt(),
        guard=_abort_if_stopped_before_vendor_call,
        progress=_report_progress,
        cancelled=_is_execution_cancelled,
        begin_audit=begin_audit,
    )
    try:
        initial_config = dict(node.config or {})
        initial_mode = node.execution_mode
        model = resolve_direct_model(
            models=models,
            node_type=node.node_type,
            title=node.title,
            config=initial_config,
            params=params,
            model_spec=model_spec,
            allow_sandbox=allow_sandbox,
        )
        model_spec = model.spec
        if node.node_type == "video" and poll_snapshot is None:
            params = video_audio_params(model_spec, params)
        use_sandbox = model.sandbox
        if resume_provider_task_id and use_sandbox:
            raise ValueError("无法在沙箱中续查原视频任务，请核对模型服务配置")
        vid_prov_pre = model.video_provider
        is_volc_seedance_video = model.seedance
        is_ark_audio_15 = model.seed_audio
        eff_audio_task_pre = model.audio_task
        canvas = await db.get(Canvas, canvas_id)
        owner_user_id = requester_user_id or (canvas.user_id if canvas else None)
        eff_client_ip = client_ip
        if not eff_client_ip:
            existing_audit_ctx = current_audit_context_var.get()
            eff_client_ip = (existing_audit_ctx.client_ip if existing_audit_ctx else None) or get_current_client_ip()
        if not eff_client_ip and run_id:
            try:
                from app.models.task import AgentRun

                parent_run_ip = await db.get(AgentRun, run_id)
                if parent_run_ip is not None:
                    eff_client_ip = (parent_run_ip.state or {}).get("client_ip")
            except Exception:
                pass
        folder = await db.get(CanvasFolder, canvas.folder_id) if (canvas is not None and canvas.folder_id) else None
        audit_stack.enter_context(
            audit_scope(
                user_id=owner_user_id,
                canvas_id=canvas_id,
                node_id=node_id,
                run_id=run_id,
                task_item_id=task_id,
                client_ip=eff_client_ip,
                preloaded_canvas=canvas,
                preloaded_folder=folder,
                preloaded_node=node,
            )
        )
        production_bible = merge_production_bible(
            (folder.settings or {}).get("production_bible") if folder is not None else None,
            (canvas.settings or {}).get("production_bible") if canvas is not None else None,
        )
        voice_cards = VoiceCardSnapshot.capture(canvas, folder) if node.node_type == "audio" else None
        all_cards = merge_character_cards(
            list((folder.settings or {}).get("character_cards") or []) if folder is not None else [],
            list((canvas.settings or {}).get("character_cards") or []) if canvas is not None else [],
        )
        all_cards = exclude_literal_characters(all_cards, literal_character_ids)
        inline_budget: _InlinePayloadBudget | None = None
        if not use_sandbox and not draft_task_id_param:
            if node.node_type == "audio" and is_ark_audio_15:
                inline_budget = _InlinePayloadBudget(
                    MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE
                    if eff_audio_task_pre == "separate"
                    else MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5
                )
            elif node.node_type in ("video", "image"):
                inline_budget = _InlinePayloadBudget(MAX_TOTAL_INLINE_BYTES_SEEDANCE)
        disallow_vid_b64_pre = (
            node.node_type == "video" and vid_prov_pre in ("volcengine", "kling", "minimax") and not use_sandbox
        )
        await release_readonly_tx(db)
        slotted_ctx = (
            _SlottedUpstreamContext()
            if draft_task_id_param or poll_snapshot is not None
            else await _collect_slotted_upstream_context(
                db,
                canvas_id,
                node_id,
                storage=storage,
                requester_user_id=owner_user_id,
                allow_video_base64=not is_ark_audio_15 and not disallow_vid_b64_pre,
                allow_ark_asset=is_volc_seedance_video and not use_sandbox,
                allow_video_tos_uri=is_ark_audio_15,
                audio_max_inline_bytes=(
                    _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES
                    if (is_ark_audio_15 and eff_audio_task_pre == "separate")
                    else _SEED_AUDIO_1_5_TA2A_MAX_BYTES
                    if is_ark_audio_15
                    else None
                ),
                raise_on_audio_too_large=(not use_sandbox and is_ark_audio_15),
                image_max_inline_bytes=(_SEED_AUDIO_1_5_TI2A_MAX_BYTES if is_ark_audio_15 else None),
                raise_on_image_too_large=(not use_sandbox and is_ark_audio_15),
                inline_budget=inline_budget,
                skip_av_encoding=model.skip_av_encoding,
                expected_video_quote=dispatch.attempt.video_quote,
            )
        )

        prev_output = dict(node.output or {})
        image_settings = resolve_image_settings(
            node_type=node.node_type,
            params=params,
            prompt=prompt,
            eff_inpaint=eff_inpaint,
            prev_output=prev_output,
            production_bible=production_bible,
            upstream_images=slotted_ctx.upstream_image_meta,
        )
        context = prepare_prompt(
            node_type=node.node_type,
            prompt=prompt,
            upstream=slotted_ctx.upstream_text,
            captions=slotted_ctx.upstream_media_captions,
            execution_mode=execution_mode,
            inject_upstream_text=inject_upstream_text,
            is_image_layer_decomp=image_settings.decompose,
            draft_task_id=draft_task_id_param,
        )

        cards = (
            CardReferences(all_cards=[], matched=[], images=[], standard=[], seedance=[], aliases={}, ark_only=[])
            if poll_snapshot is not None
            else await _collect_cards(
                db,
                node,
                storage,
                owner_user_id=owner_user_id,
                options=options,
                prompt=prompt,
                all_cards=all_cards,
                slotted_ctx=slotted_ctx,
                inline_budget=inline_budget,
                is_volc_seedance_video=is_volc_seedance_video,
                decompose=image_settings.decompose,
            )
        )
        visual = VisualContext(cards, production_bible, context.capped, inject_upstream_text)
        next_ver = next_version(node.version, prev_output)
        await release_readonly_tx(db)

        await _abort_if_stopped_before_vendor_call(allow_graceful_resume=bool(resume_provider_task_id))
        # Preflight can await external checks. Re-read under lock and keep fields changed since then.
        with db.no_autoflush:
            current = await db.scalar(
                select(CanvasNode)
                .where(CanvasNode.id == node_id, CanvasNode.canvas_id == canvas_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        if current is None:
            raise ExecutionCancelledError("目标节点已被删除")
        node = current
        if not direct_job_id and await direct_jobs.active_job(db, node_id):
            raise NodeLockBusyError("该节点已有手动生成请求")
        node.status = "generating"
        if node.execution_mode == initial_mode:
            node.execution_mode = execution_mode
        new_cfg = dict(node.config or {})
        new_cfg.pop("last_skip_reason", None)
        for key, value in (("prompt", prompt), ("params", params), ("model", model_spec)):
            if resume_provider_task_id or (key == "model" and not value):
                continue
            if new_cfg.get(key) == initial_config.get(key):
                new_cfg[key] = value
        if direct_job_id and resume_provider_task_id:
            await direct_jobs.check_inputs(db, direct_job_id, node_id)
        elif direct_job_id:
            prepared = await direct_jobs.prepare(db, direct_job_id, node_id, new_cfg)
        if task_id and not resume_provider_task_id:
            if direct_jobs.config_key(node.config or {}) != direct_jobs.config_key(initial_config):
                raise ValueError("准备生成期间参数已变更，请重新确认。")
            prepared = direct_jobs.config_key(new_cfg)
        if task_id:
            await _check_agent_task(db, task_id=task_id, node_id=node_id, run_id=run_id)
        if lease.lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired during preparation.")
        node.config = new_cfg
        flag_modified(node, "config")
        try:
            await db.commit()
        except StaleDataError as stale_exc:
            await db.rollback()
            if run_id or task_id:
                raise ExecutionCancelledError("目标节点在提交前已被删除，放弃写入结果") from stale_exc
            return {"status": "cancelled", "deleted": True}
        await _report_progress(15, "正在准备上下文与生成参数...")

        raw_wm = params.get("watermark")
        if raw_wm is not None and not isinstance(raw_wm, dict):
            watermark = _coerce_bool(raw_wm)
        elif isinstance(raw_wm, dict) and ("aigc_watermark" in raw_wm or "enabled" in raw_wm):
            wm_inner = raw_wm.get("aigc_watermark") if "aigc_watermark" in raw_wm else raw_wm.get("enabled")
            watermark = _coerce_bool(wm_inner, False)
        elif owner_user_id:
            owner_user = await db.scalar(
                select(User).where(User.id == owner_user_id).execution_options(populate_existing=True)
            )
            watermark = (
                _coerce_bool((owner_user.preferences or {}).get("ai_watermark"), False)
                if owner_user is not None
                else False
            )
        else:
            watermark = False
        # Close any read-only PG transaction opened by `owner_user` lookup before provider calls.
        await release_readonly_tx(db)
        video_plan = resolve_video_plan(
            models=models,
            model_spec=model_spec,
            node_type=node.node_type,
            params=params,
            vid_prov_pre=vid_prov_pre,
            draft_task_id_param=draft_task_id_param,
            ratio=image_settings.ratio,
            use_sandbox=use_sandbox,
        )

        inputs = GenerationInput(
            prompt=prompt,
            model_spec=model_spec,
            params=params,
            owner_user_id=owner_user_id,
            watermark=watermark,
            prev_output=prev_output,
            next_version=next_ver,
        )
        upload_scope = current_uploads.set(uploads)
        io = GenerationIO(db, node, models, storage, _call_persist_media_result)
        # Every live modality opens dispatch.audit before dispatch.submit.
        # The sandbox has no paid calls, vendor callbacks or billing audit.
        if use_sandbox:
            await _abort_if_stopped_before_vendor_call()
            await asyncio.sleep(0.35)
            await _report_progress(55, "本地沙盒引擎正在合成结果...")
            await asyncio.sleep(0.35)

            candidate = await generate_sandbox(
                io,
                inputs,
                upstream_text=context.upstream,
                video_plan=video_plan,
                transparent_bg=image_settings.transparent_bg,
                draft_task_id_param=draft_task_id_param,
                eff_audio_task_pre=eff_audio_task_pre,
                slotted_ctx=slotted_ctx,
                synthesize_text=synthesize_sandbox_text,
            )
        elif node.node_type == "text":
            candidate = await generate_text(
                io,
                inputs,
                dispatch,
                slotted_ctx=slotted_ctx,
                effective_prompt=context.effective,
                all_ref_images=list(dict.fromkeys([*slotted_ctx.all_edge_images, *cards.images])),
            )
        elif node.node_type == "image":
            candidate = await generate_image(
                io,
                inputs,
                dispatch,
                slotted_ctx=slotted_ctx,
                visual=visual,
                inline_budget=inline_budget,
                settings=image_settings,
            )
        elif node.node_type == "video":
            candidate = await generate_video(
                io,
                inputs,
                dispatch,
                slotted_ctx=slotted_ctx,
                visual=visual,
                inline_budget=inline_budget,
                video_plan=video_plan,
                draft_task_id_param=draft_task_id_param,
                resume_provider_task_id=resume_provider_task_id,
                poll_snapshot=poll_snapshot,
                on_provider_task_created=on_provider_task_created,
            )
        elif node.node_type == "audio":
            candidate = await generate_audio(
                io,
                inputs,
                dispatch,
                slotted_ctx=slotted_ctx,
                cards=cards,
                inline_budget=inline_budget,
                has_real_key_for_node=model.configured,
                eff_audio_task_pre=eff_audio_task_pre,
                confirm_overwrite_flag=options.confirm_overwrite,
            )
        else:
            raise ValueError(f"Unsupported node_type: {node.node_type}")

        if lease.lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired during generation; aborting commit.")

        if await _is_execution_cancelled():
            raise ExecutionCancelledError("任务已取消，放弃写入结果")

        if task_id:
            from app.core.redis import is_task_cancelled

            if await is_task_cancelled(task_id):
                raise ExecutionCancelledError("任务已取消，放弃写入结果")
            graceful_landing_active = await _check_agent_task(db, task_id=task_id, node_id=node_id, run_id=run_id)
        if run_id:
            from app.core.redis import is_run_cancelled

            if await is_run_cancelled(run_id) and not await _check_task_graceful_landing():
                raise ExecutionCancelledError("任务已被停止或撤销，放弃写入结果")

        # Preserve the canvas -> node lock order. Revalidate the inputs and
        # permissions, but the next prompt may have changed since dispatch.
        with db.no_autoflush:
            await db.scalar(select(Canvas.id).where(Canvas.id == canvas_id).with_for_update())
        fresh_node_stmt = select(CanvasNode).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
        if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
            fresh_node_stmt = fresh_node_stmt.with_for_update()
        with db.no_autoflush:
            fresh_node = await db.scalar(fresh_node_stmt)
        if fresh_node is None:
            await db.rollback()
            if run_id or task_id:
                raise ExecutionCancelledError("目标节点已被删除或撤销，放弃写入结果")
            return {"status": "cancelled", "deleted": True}
        if direct_job_id:
            with db.no_autoflush:
                await direct_jobs.check_inputs(db, direct_job_id, node_id)

        staged = await stage_result(
            db=db,
            node=fresh_node,
            canvas=canvas,
            storage=storage,
            inputs=inputs,
            candidate=candidate,
            is_ark_audio_15=is_ark_audio_15,
            requester_user_id=requester_user_id,
            execution_mode=execution_mode,
            matched_cards=cards.matched,
            voice_cards=voice_cards,
        )
        node = staged.node
        if direct_job_id:
            if not await direct_jobs.finish(db, node, direct_job_id):
                raise ExecutionCancelledError("任务已取消，放弃写入结果")
        elif task_id:
            # The canvas lock and derived writes may have waited behind a stop.
            # Recheck without flushing the candidate or releasing our row locks.
            graceful_landing_active = await _check_agent_task(db, task_id=task_id, node_id=node_id, run_id=run_id)
        elif cancel_check is not None and not run_id and not task_id:
            if await cancel_check():
                raise ExecutionCancelledError("任务已取消，放弃写入结果")

        # Both the row locks and derived writes may have suspended this worker.
        if lease.lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired while staging the result.")
        pending_sync = reserve_sync(db, canvas_id)
        uploads.committing = True
        try:
            await db.commit()
            uploads.committed = True
        except StaleDataError as stale_exc:
            await db.rollback()
            if run_id or task_id:
                raise ExecutionCancelledError("目标节点在提交前已被删除，放弃写入结果") from stale_exc
            return {"status": "cancelled", "deleted": True}

        # From this point onward the result is durable. A failed notification
        # leaves the resync row and must not fail or replay a paid generation.
        try:
            delivered = await _publish_result(
                db=db,
                staged=staged,
                owner=owner,
                canvas_id=canvas_id,
                node_id=node_id,
                run_id=run_id,
                execution_mode=execution_mode,
                graceful_landing_active=graceful_landing_active,
            )
            if delivered:
                await acknowledge_sync(db, pending_sync)
        except Exception:
            logger.exception("Failed to notify canvas %s after generation commit", canvas_id)
            if db.in_transaction():
                with contextlib.suppress(Exception):
                    await db.rollback()
        if staged.cover_url:
            await _set_cover(db, canvas_id, node_id, staged.cover_url)
        return staged.for_caller(include_edges=bool(task_id))

    except (NodeLockBusyError, NodeLockLostError, VideoQuoteChangedError):
        with contextlib.suppress(Exception):
            await db.rollback()
        raise
    except (Exception, asyncio.CancelledError) as exc:
        # Release pending writes before releasing the lease. For a manual job
        # only the worker may settle the exact DirectJob through terminate().
        with contextlib.suppress(Exception):
            await db.rollback()
            if not direct_job_id and not lease.lost.is_set():
                await _restore_after_error(
                    db, lease, node_id=node_id, canvas_id=canvas_id, run_id=run_id, task_id=task_id, exc=exc
                )
        raise
    finally:
        unwinding_exc = sys.exc_info()[0] is not None
        with contextlib.suppress(Exception):
            audit_stack.close()
        if upload_scope is not None:
            current_uploads.reset(upload_scope)
        try:
            await uploads.cleanup(db, node_id)
        finally:
            await lease.close(unwinding_exc=unwinding_exc)
