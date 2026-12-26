"""Direct fast-path runner for node generation (upstream refs, audio subtitles, multi-version, sandbox)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm.exc import StaleDataError

from app.agents.character_cards import (
    VOICE_PRESET_MAP,
    classify_image_studio_char_card_policy,
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
    normalize_ark_asset_id,
    resolve_character_card_live_urls,
    resolve_voice_preset,
)
from app.agents.ops.serializers import (
    is_voice_clone_audio_model,
    normalize_node_model_spec,
    resolve_smart_default_node_model,
)
from app.agents.perception import (
    _is_local_storage_backed,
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
from app.core.user_credentials import assert_registry_can_generate
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.user import User
from app.models.voice_clone import UserVoiceClone
from app.orchestration.audio_subtitles import (
    _SA15_QUOTED_DIALOGUE_RE,
    _compact_audio_subtitle_payload,
    _infer_audio_purpose_when_empty,
    _maybe_offload_large_srt,
)
from app.orchestration.audio_subtitles import _build_subtitle_markdown as _build_subtitle_markdown
from app.orchestration.audio_subtitles import (
    _extract_dialogue_for_subtitle_fallback as _extract_dialogue_for_subtitle_fallback,
)
from app.orchestration.audio_subtitles import _format_srt_ts as _format_srt_ts
from app.orchestration.derived_outputs import DerivedChanges, stage_audio_outputs, stage_layers, stage_subtitle
from app.orchestration.generation_rules import _CANONICAL_IMAGE_RATIO_SET as _CANONICAL_IMAGE_RATIO_SET
from app.orchestration.generation_rules import (
    _CANONICAL_MODALITY_TOKEN_RE,
    _DEFAULT_AUTO_LAYER_PROMPTS,
    _KLING_LOCAL_VIDEO_ERROR,
    _LAYER_DECOMP_UNSUPPORTED_IMAGE_EXTS,
    _MAX_NODE_VERSIONS,
    _MINIMAX_LOCAL_AUDIO_ERROR,
    _MINIMAX_LOCAL_VIDEO_ERROR,
    _RAW_ARK_ASSET_LEAK_RE,
    _SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR,
    _SEED_AUDIO_1_5_MAX_VIDEO_PIXELS,
    _SEED_AUDIO_1_5_TA2A_MAX_BYTES,
    _SEED_AUDIO_1_5_TASK_GATE_ERROR,
    _SEED_AUDIO_1_5_TI2A_MAX_BYTES,
    _SEEDANCE_CONTROL_BOILERPLATE_RE,
    _SEEDANCE_LOCAL_VIDEO_ERROR,
    _SPATIAL_TAG_SPAN_RE,
    _STUDIO_SKIP_BIBLE_MODES,
    MAX_TOTAL_INLINE_BYTES_SEEDANCE,
    MAX_VIDEO_MIRROR_BYTES,
    _coerce_bool,
    _coerce_seed_int,
    _extract_card_clean_aliases,
    _guess_audio_ext_for_vc,
    _image_vendor_prompt_max_chars,
    _infer_video_provider_name,
    _is_happywan_model,
    _is_seedream_5_0_model,
    _is_seedream_5_5_model,
    _is_volcengine_preset_voice,
    _normalize_audio_task_token,
    _safe_num,
    _sanitize_verbatim_tts_for_engine,
    _strip_leading_verbatim_speaker_tag,
    _sub_outside_quotes,
    _video_model_ref_limits,
    _video_vendor_prompt_max_chars,
)
from app.orchestration.generation_rules import _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES as _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES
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
from app.orchestration.input_references import _dedup_labeled_urls
from app.orchestration.input_references import _is_derived_provenance_edge as _is_derived_provenance_edge
from app.orchestration.input_references import _substitute_at_tokens_in_place as _substitute_at_tokens_in_place
from app.orchestration.input_references import compute_node_input_ref_mapping as compute_node_input_ref_mapping
from app.orchestration.input_references import format_node_input_ref_mapping as format_node_input_ref_mapping
from app.orchestration.media_processing import (
    _b64decode_async,
    _b64encode_async,
    _ensure_sa15_supported_audio_url,
    _load_media_bytes_for_processing,
    _maybe_extract_video_last_frame,
    _maybe_extract_video_poster,
    _probe_image_dimensions_sync,
    _resolve_audio_duration_seconds,
    _resolve_audio_duration_with_source,
    _run_pillow_inpaint_composite,
    _sync_pending_asset_thumbnail,
    _synthesize_bbox_mask_bytes_sync,
)
from app.orchestration.media_processing import _prepare_layer_decomp_image_sync as _prepare_layer_decomp_image_sync
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.orchestration.sandbox import (
    synthesize_sandbox_svg,
    synthesize_sandbox_text,
    synthesize_sandbox_wav,
)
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
from app.orchestration.voice_backfill import (
    _select_unambiguous_card_for_vc_backfill_with_reason as _select_unambiguous_card_for_vc_backfill_with_reason,
)
from app.orchestration.voice_backfill import stage_voice_backfill
from app.providers import (
    AudioGenerationRequest,
    ImageGenerationRequest,
    ModelRegistry,
    TextGenerationRequest,
    VideoGenerationRequest,
)
from app.providers.base import ProgressCallback
from app.providers.dashscope.audio import is_dashscope_voice_clone_model
from app.providers.volcengine.audio import (
    SEED_ICL_2_0_MODEL_ID,
    format_seed_audio_1_5_voice_uri,
    is_seed_audio_1_5_model,
    is_seed_icl_2_0_model,
)
from app.services.canvas_delivery import acknowledge_sync, reserve_sync
from app.services.usage_audit import (
    audit_scope,
    begin_audit,
    current_audit_context_var,
    resume_audit_by_vendor_task,
)
from app.services.voice_clone_prep import (
    VoiceCloneOverwriteConfirmRequiredError,
    resolve_or_enroll_voice_clone,
)
from app.storage import StorageProvider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
)
from app.storage.media import upload_media_bytes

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


@dataclass
class GenerationAttempt:
    """One worker attempt, independent of graceful-stop eligibility for async jobs."""

    started: bool = False
    received: bool = False

    @contextlib.contextmanager
    def dispatch(self):
        self.started = True
        yield
        self.received = True


class ExecutionCancelledError(RuntimeError):
    """Raised when an agent run/task was cancelled or reverted while generation was in-flight."""


class NodeLockBusyError(RuntimeError):
    """Raised when another worker already holds the execution lock for a node."""


class NodeLockLostError(RuntimeError):
    """Raised when a node's execution lock expired or was lost mid-generation."""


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
    run_id: str | None = None,
    task_id: str | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    on_provider_task_created: Callable[[str], Awaitable[None]] | None = None,
    resume_provider_task_id: str | None = None,
    generation_attempt: GenerationAttempt | None = None,
    on_progress: ProgressCallback | None = None,
    client_ip: str | None = None,
) -> dict[str, Any]:
    """Run generation for a single node, preserve version history, mirror media to StorageProvider, and emit SSE."""
    if resume_provider_task_id and node.node_type != "video":
        raise ValueError("原视频任务的节点类型发生变化，无法安全续查")
    params = dict(params) if isinstance(params, dict) else {}
    ephemeral_char_ids_raw = params.pop("_explicit_character_ids", None)
    transient_inpaint = params.pop("_ephemeral_inpaint", None)
    popped_mask_url = params.pop("mask_url", None)
    popped_mask_bbox = params.pop("mask_bbox_pct", None)
    popped_draft_task_id = params.pop("draft_task_id", None)
    params.pop("last_skip_reason", None)
    confirm_overwrite_flag = _coerce_bool(params.pop("confirm_overwrite", False), False)
    eff_inpaint: dict[str, Any] = {}
    if isinstance(transient_inpaint, dict):
        eff_inpaint.update(transient_inpaint)
    if isinstance(ephemeral_inpaint, dict):
        eff_inpaint.update(ephemeral_inpaint)
    if popped_mask_url and not eff_inpaint.get("mask_url"):
        eff_inpaint["mask_url"] = popped_mask_url
    if popped_mask_bbox is not None and eff_inpaint.get("mask_bbox_pct") is None:
        eff_inpaint["mask_bbox_pct"] = popped_mask_bbox
    node_id = node.id
    canvas_id = node.canvas_id

    lock_token = await acquire_node_lock(node_id)
    if lock_token is None:
        raise NodeLockBusyError(f"Node {node_id} is currently locked by another running task.")

    stop_renew = asyncio.Event()
    lock_lost = asyncio.Event()

    async def _lock_heartbeat() -> None:
        while not stop_renew.is_set():
            try:
                await asyncio.wait_for(stop_renew.wait(), timeout=60.0)
            except TimeoutError:
                ok = False
                for attempt in range(2):
                    try:
                        ok = await renew_node_lock(node_id, lock_token, ttl_seconds=300)
                    except Exception:
                        ok = False
                    if ok or stop_renew.is_set():
                        break
                    if attempt == 0:
                        try:
                            await asyncio.wait_for(stop_renew.wait(), timeout=1.5)
                            return
                        except TimeoutError:
                            pass
                if stop_renew.is_set():
                    return
                if not ok:
                    lock_lost.set()
                    return

    renew_task = asyncio.create_task(_lock_heartbeat())
    audit_stack = contextlib.ExitStack()
    active_audit_handle: Any = None

    vendor_dispatched = False
    generation_attempt = generation_attempt or GenerationAttempt()
    graceful_landing_active = False
    graceful_landing_last_checked_mono: float = 0.0
    _GRACEFUL_LANDING_RECHECK_INTERVAL_SEC = 8.0

    async def _check_task_graceful_landing(*, allow_pre_dispatch: bool = False) -> bool:
        """True iff this task was marked `stop_after_land` by manual_stop (not reverted/deleted)."""
        nonlocal graceful_landing_active, graceful_landing_last_checked_mono
        if not task_id or (not vendor_dispatched and not allow_pre_dispatch):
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
        if lock_lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired before generation; aborting.")
        if cancel_check is not None:
            try:
                if await cancel_check():
                    raise ExecutionCancelledError("任务在发起模型请求前已取消")
            except (NodeLockLostError, ExecutionCancelledError):
                raise
            except Exception:
                pass
        if task_id:
            from app.core.redis import is_task_cancelled

            if await is_task_cancelled(task_id):
                raise ExecutionCancelledError("任务在发起模型请求前已取消")
        if run_id:
            from app.core.redis import is_run_cancelled

            if await is_run_cancelled(run_id):
                if allow_graceful_resume and await _check_task_graceful_landing(allow_pre_dispatch=True):
                    return
                raise ExecutionCancelledError("任务在发起模型请求前已停止")

    async def _report_progress(pct: int, msg: str) -> None:
        nonlocal graceful_landing_active
        eff_msg = msg
        is_gl = graceful_landing_active
        if not is_gl and vendor_dispatched and run_id and task_id:
            from app.core.redis import is_run_cancelled

            try:
                if await is_run_cancelled(run_id) and await _check_task_graceful_landing():
                    is_gl = True
            except Exception:
                pass
        if is_gl:
            eff_msg = "已停止后续，等待当前已扣费生成落盘…"
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                run_id=run_id,
                node_id=node_id,
                data={
                    "status": "generating",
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
        if lock_lost.is_set():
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

    try:
        raw_model_spec = (model_spec or "").strip() if isinstance(model_spec, str) else ""
        initial_config = dict(node.config or {})
        initial_mode = node.execution_mode
        cfg_model_spec = str((node.config or {}).get("model") or "").strip()
        if raw_model_spec.lower() == "auto":
            raw_model_spec = ""
        if cfg_model_spec.lower() == "auto":
            cfg_model_spec = ""
        model_spec = raw_model_spec or cfg_model_spec or None
        if model_spec:
            norm_ms, norm_ms_err = normalize_node_model_spec(node.node_type, model_spec)
            if norm_ms and norm_ms_err is None:
                model_spec = norm_ms

        settings = models.settings
        has_volc_speech = bool(
            settings.volcengine_speech_api_key
            or (settings.volcengine_speech_app_id and settings.volcengine_speech_access_token)
        )
        has_kling_creds = bool(
            getattr(settings, "kling_api_key", None)
            or (getattr(settings, "kling_access_key", None) and getattr(settings, "kling_secret_key", None))
        )
        has_ark_cred = bool(settings.volcengine_ark_api_key)
        has_ds_key_cred = bool(settings.dashscope_api_key)
        has_ds_full_cred = bool(has_ds_key_cred and settings.dashscope_base_url)
        has_mm_cred = bool(getattr(settings, "minimax_api_key", None))
        has_deepseek_cred = bool(settings.deepseek_api_key)

        if model_spec is None:
            needs_smart_vendor_fallback = (
                (node.node_type == "image" and not has_ark_cred and has_ds_key_cred)
                or (
                    node.node_type == "video"
                    and not has_ark_cred
                    and (has_ds_key_cred or has_mm_cred or has_kling_creds)
                )
                or (
                    node.node_type == "audio"
                    and not has_volc_speech
                    and not (has_deepseek_cred and not allow_sandbox)
                    and (has_ark_cred or has_mm_cred or has_ds_key_cred)
                )
                or (
                    node.node_type == "text"
                    and not has_ark_cred
                    and not has_deepseek_cred
                    and (has_ds_key_cred or has_mm_cred)
                )
            )
            if needs_smart_vendor_fallback:
                ncfg_init = dict(node.config or {})
                nparams_init = dict(ncfg_init["params"]) if isinstance(ncfg_init.get("params"), dict) else {}
                cand_smart_spec = resolve_smart_default_node_model(
                    node.node_type,
                    title=str(node.title or ""),
                    prompt=str(ncfg_init.get("prompt") or ""),
                    params=nparams_init,
                    dashscope_enabled=has_ds_full_cred,
                    dashscope_audio_enabled=has_ds_key_cred,
                    dashscope_key_enabled=has_ds_key_cred,
                    ark_enabled=has_ark_cred,
                    speech_enabled=has_volc_speech,
                    volcengine_icl_enabled=bool(has_volc_speech and getattr(settings, "volcengine_icl_speaker_id", "")),
                    minimax_enabled=has_mm_cred,
                    kling_enabled=has_kling_creds,
                    deepseek_enabled=has_deepseek_cred,
                )
                if (
                    node.node_type == "video"
                    and cand_smart_spec.startswith("dashscope:happywan")
                    and not has_ds_full_cred
                    and has_ds_key_cred
                ):
                    cand_smart_spec = "dashscope:wan3.0-video"
                elif node.node_type == "audio" and cand_smart_spec.startswith("volcengine:"):
                    if is_seed_audio_1_5_model(cand_smart_spec) and not has_ark_cred:
                        if has_mm_cred:
                            cand_smart_spec = "minimax:speech-2.8-hd"
                        elif has_ds_key_cred:
                            cand_smart_spec = "dashscope:cosyvoice-v3-flash"
                    elif not is_seed_audio_1_5_model(cand_smart_spec) and not has_volc_speech:
                        if has_ark_cred:
                            cand_smart_spec = "volcengine:doubao-seed-audio-1-5-261128"
                        elif has_mm_cred:
                            cand_smart_spec = "minimax:speech-2.8-hd"
                        elif has_ds_key_cred:
                            cand_smart_spec = "dashscope:cosyvoice-v3-flash"
                model_spec = cand_smart_spec

        if not allow_sandbox:
            assert_registry_can_generate(models, modality=node.node_type, model_spec=model_spec)

        # Restrict direct LLM provider to authorized user-key providers
        if node.node_type == "text" and model_spec and not allow_sandbox:
            prov_prefix = model_spec.split(":", 1)[0].strip().lower() if ":" in model_spec else ""
            if prov_prefix and prov_prefix not in (
                "volcengine",
                "deepseek",
                "dashscope",
                "bailian",
                "minimax",
                "openai",
            ):
                raise ValueError(f"不支持的模型提供方: {prov_prefix}")
        explicit_ds_audio = bool(model_spec and model_spec.strip().lower().startswith("deepseek:"))
        eff_audio_spec_pre = (
            (model_spec or models.default_spec("audio") or "").strip() if node.node_type == "audio" else ""
        )
        eff_audio_spec_low = eff_audio_spec_pre.lower()
        is_ark_audio_15 = node.node_type == "audio" and is_seed_audio_1_5_model(eff_audio_spec_pre)
        is_dashscope_audio = node.node_type == "audio" and is_dashscope_voice_clone_model(eff_audio_spec_pre)
        is_icl_2_0_audio = node.node_type == "audio" and is_seed_icl_2_0_model(eff_audio_spec_pre)
        is_minimax_audio_pre = node.node_type == "audio" and (
            eff_audio_spec_low.startswith("minimax:")
            or eff_audio_spec_low.startswith(("speech-2", "speech-0", "music-"))
        )
        eff_video_spec_pre = (
            (model_spec or models.default_spec("video") or "").strip().lower() if node.node_type == "video" else ""
        )
        vid_prov_pre = _infer_video_provider_name(eff_video_spec_pre) if node.node_type == "video" else ""
        is_volc_seedance_video = node.node_type == "video" and vid_prov_pre == "volcengine"
        draft_task_id_param = str(popped_draft_task_id or "").strip() or None if node.node_type == "video" else None
        eff_image_spec_pre = (
            (model_spec or models.default_spec("image") or "").strip().lower() if node.node_type == "image" else ""
        )
        is_dashscope_image_pre = node.node_type == "image" and (
            eff_image_spec_pre.startswith(("dashscope:", "bailian:"))
            or any(k in eff_image_spec_pre for k in ("qwen-image", "wan2.7-image", "wan-2.7-image", "wanx", "z-image"))
        )
        eff_text_spec_low = (model_spec or "").strip().lower() if node.node_type == "text" else ""
        if node.node_type == "text":
            if eff_text_spec_low.startswith(("dashscope:", "bailian:")) or eff_text_spec_low.startswith("qwen"):
                has_real_key_for_node = bool(settings.dashscope_api_key)
            elif eff_text_spec_low.startswith("minimax:") or "minimax" in eff_text_spec_low:
                has_real_key_for_node = bool(getattr(settings, "minimax_api_key", None))
            elif eff_text_spec_low.startswith(("volcengine:", "ark:")) or eff_text_spec_low.startswith(
                ("doubao", "seed-")
            ):
                has_real_key_for_node = bool(settings.volcengine_ark_api_key)
            elif eff_text_spec_low.startswith("deepseek:") or "deepseek" in eff_text_spec_low:
                has_real_key_for_node = bool(settings.deepseek_api_key)
            elif eff_text_spec_low.startswith("openai:"):
                has_real_key_for_node = bool(settings.openai_api_key)
            else:
                has_real_key_for_node = bool(
                    settings.volcengine_ark_api_key
                    or settings.deepseek_api_key
                    or settings.dashscope_api_key
                    or getattr(settings, "minimax_api_key", None)
                )
        elif node.node_type == "audio":
            if is_ark_audio_15:
                has_real_key_for_node = bool(settings.volcengine_ark_api_key)
            elif is_dashscope_audio:
                has_real_key_for_node = bool(settings.dashscope_api_key)
            elif is_icl_2_0_audio:
                has_real_key_for_node = bool(has_volc_speech)
            elif is_minimax_audio_pre:
                has_real_key_for_node = bool(getattr(settings, "minimax_api_key", None))
            elif explicit_ds_audio:
                has_real_key_for_node = bool(settings.deepseek_api_key)
            else:
                has_real_key_for_node = bool(
                    has_volc_speech or (settings.deepseek_api_key and (not allow_sandbox or explicit_ds_audio))
                )
        elif node.node_type == "video":
            if vid_prov_pre == "kling":
                has_real_key_for_node = has_kling_creds
            elif vid_prov_pre == "minimax":
                has_real_key_for_node = bool(getattr(settings, "minimax_api_key", None))
            elif vid_prov_pre == "dashscope":
                if _is_happywan_model(eff_video_spec_pre):
                    has_real_key_for_node = bool(settings.dashscope_api_key and settings.dashscope_base_url)
                else:
                    has_real_key_for_node = bool(settings.dashscope_api_key)
            else:
                has_real_key_for_node = bool(settings.volcengine_ark_api_key)
        elif node.node_type == "image":
            if is_dashscope_image_pre:
                has_real_key_for_node = bool(settings.dashscope_api_key)
            elif eff_image_spec_pre.startswith("openai:"):
                has_real_key_for_node = bool(settings.openai_api_key)
            else:
                has_real_key_for_node = bool(settings.volcengine_ark_api_key)
        else:
            has_real_key_for_node = bool(settings.volcengine_ark_api_key)
        use_sandbox = allow_sandbox and not has_real_key_for_node

        eff_audio_task_pre = "generate"
        if node.node_type == "audio":
            _raw_p = str(params.get("purpose") or "").strip().lower()
            _raw_t = str(params.get("audio_task_type") or "").strip().lower()
            _norm_p_task = _normalize_audio_task_token(_raw_p)
            _norm_t_task = _normalize_audio_task_token(_raw_t)
            if not is_ark_audio_15:
                if _norm_p_task in ("separate", "dubbing") or (
                    _norm_t_task in ("separate", "dubbing") and (not _raw_p or _norm_p_task in ("separate", "dubbing"))
                ):
                    raise ValueError(_SEED_AUDIO_1_5_TASK_GATE_ERROR)
                eff_audio_task_pre = "generate"
            else:
                if _raw_t:
                    eff_audio_task_pre = _norm_t_task or _raw_t
                elif _norm_p_task in ("separate", "dubbing"):
                    eff_audio_task_pre = _norm_p_task
                else:
                    eff_audio_task_pre = "generate"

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
        all_cards = merge_character_cards(
            list((folder.settings or {}).get("character_cards") or []) if folder is not None else [],
            list((canvas.settings or {}).get("character_cards") or []) if canvas is not None else [],
        )
        combined_char_ids: list[str] = []
        for raw_cid_src in (params.get("character_ids"), ephemeral_char_ids_raw):
            if isinstance(raw_cid_src, str) and raw_cid_src.strip():
                combined_char_ids.append(raw_cid_src.strip())
            elif isinstance(raw_cid_src, (list, tuple, set)):
                for cid_item in raw_cid_src:
                    cid_s = str(cid_item or "").strip()
                    if cid_s:
                        combined_char_ids.append(cid_s)
        explicit_char_ids = list(dict.fromkeys(combined_char_ids)) or None
        is_image_layer_decomp = node.node_type == "image" and _coerce_bool(params.get("layer_decomposition"), False)
        transparent_bg = bool(
            _coerce_bool(params.get("transparent_bg"), False)
            or ("抠图" in prompt and "不要抠图" not in prompt and "勿抠图" not in prompt)
        )
        _pre_img_studio_mode = (
            str(
                params.get("studio_mode")
                or params.get("image_process_mode")
                or params.get("studio_action")
                or params.get("action")
                or params.get("mode")
                or ""
            )
            .strip()
            .lower()
        )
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
                None if _require_at_img_char_cards else explicit_char_ids,
                order_by_appearance=True,
                require_at_prefix=_require_at_img_char_cards,
            )
        )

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

        is_explicit_non_ds_text = bool(eff_text_spec_low and not eff_text_spec_low.startswith("deepseek"))
        is_deepseek_text_node = node.node_type == "text" and (
            eff_text_spec_low.startswith("deepseek")
            or (not is_explicit_non_ds_text and not settings.volcengine_ark_api_key and bool(settings.deepseek_api_key))
        )
        is_minimax_m4_text_node = node.node_type == "text" and (
            eff_text_spec_low.startswith("minimax") or "minimax-m4" in eff_text_spec_low
        )

        disallow_vid_b64_pre = (
            node.node_type == "video" and vid_prov_pre in ("volcengine", "kling", "minimax") and not use_sandbox
        )
        await release_readonly_tx(db)
        slotted_ctx = (
            _SlottedUpstreamContext()
            if draft_task_id_param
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
                skip_av_encoding=(is_deepseek_text_node or is_minimax_m4_text_node),
            )
        )
        # Strictly isolate `upstream_text` (text nodes ONLY) from non-text `media_caption`/`sn.summary`!
        # Only `text` LLM nodes consume upstream media captions; `image`/`video` NEVER receive media captions/summaries.
        if node.node_type == "text":
            upstream_text = "\n".join(p for p in (slotted_ctx.upstream_text, slotted_ctx.upstream_media_captions) if p)
        else:
            upstream_text = slotted_ctx.upstream_text
        upstream_images = slotted_ctx.all_edge_images
        upstream_videos = slotted_ctx.upstream_videos
        upstream_audios = slotted_ctx.upstream_audios

        # Cap upstream context to <= 400 chars for image/video/agent generation, and never inject into spoken TTS!
        capped_upstream_text = (
            upstream_text[:400]
            if (node.node_type in ("image", "video") or execution_mode == "agent")
            else upstream_text
        )
        effective_prompt = (
            f"{prompt}\n\n参考上下文:\n{capped_upstream_text}"
            if (
                inject_upstream_text
                and capped_upstream_text
                and node.node_type != "audio"
                and not is_image_layer_decomp
                and not draft_task_id_param
            )
            else prompt
        )
        character_ref_images: list[str] = []
        character_ref_entries_standard: list[tuple[str, str | None, str | None]] = []
        character_ref_entries_seedance: list[tuple[str, str | None, str | None]] = []
        char_aliases_by_name_low: dict[str, list[str]] = {}
        ark_only_unusable_card_names: list[str] = []

        raw_mode_pre = str(params.get("omni_reference_task_type") or params.get("video_mode") or "").strip().lower()
        if (
            matched_cards
            and node.node_type in ("image", "video")
            and not is_image_layer_decomp
            and not draft_task_id_param
        ):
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
                    node.node_type == "image"
                    or not is_volc_seedance_video
                    or not ark_id
                    or needs_standalone_char_ff_pre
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

        all_ref_images = list(dict.fromkeys([*upstream_images, *character_ref_images]))

        prev_output = dict(node.output or {})
        prev_versions: list[dict[str, Any]] = list(prev_output.get("versions") or [])
        has_prior_output = bool(prev_versions or prev_output.get("url") or prev_output.get("text"))
        next_ver = (
            max(
                int(node.version or 0) if has_prior_output else 0,
                *(int(v.get("version") or 0) for v in prev_versions if isinstance(v, dict)),
                0,
            )
            + 1
        )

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
        node.status = "generating"
        if node.execution_mode == initial_mode:
            node.execution_mode = execution_mode
        base_cfg_clean = dict(node.config or {})
        base_cfg_clean.pop("last_skip_reason", None)
        new_cfg = dict(base_cfg_clean)
        for key, value in (("prompt", prompt), ("params", params), ("model", model_spec)):
            if key == "model" and not value:
                continue
            if base_cfg_clean.get(key) == initial_config.get(key):
                new_cfg[key] = value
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

        explicit_ratio = str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
        ignore_pb = _coerce_bool(params.get("ignore_production_bible"), False)
        bible_default_ratio = "" if ignore_pb else str((production_bible or {}).get("default_ratio") or "").strip()
        _pre_is_img_studio_op = node.node_type == "image" and bool(
            transparent_bg
            or _coerce_bool(params.get("cutout"), False)
            or str(params.get("background") or "").strip().lower() == "transparent"
            or str(params.get("annotated_ref_url") or "").strip()
            or str(params.get("mask_url") or eff_inpaint.get("mask_url") or "").strip()
            or isinstance(params.get("mask_bbox_pct") or eff_inpaint.get("mask_bbox_pct"), dict)
            or _pre_img_studio_mode in _STUDIO_SKIP_BIBLE_MODES
        )
        _pre_is_outpaint = _pre_img_studio_mode == "outpaint"
        _pre_lock_studio_src_ratio = _pre_is_img_studio_op and not _pre_is_outpaint
        inferred_studio_src_ratio = ""
        if node.node_type == "image" and not explicit_ratio and _pre_lock_studio_src_ratio:
            prev_out_url_pre = str(prev_output.get("url") or "").strip()
            raw_param_refs_pre: list[str] = []
            if isinstance(params.get("reference_images"), list):
                for r_tok_pre in params["reference_images"]:
                    rs_pre = str(r_tok_pre or "").strip()
                    if rs_pre:
                        raw_param_refs_pre.append(rs_pre)
            for single_rk_pre in ("reference_image_url", "image_url"):
                rs_single_pre = str(params.get(single_rk_pre) or "").strip()
                if rs_single_pre and rs_single_pre not in raw_param_refs_pre:
                    raw_param_refs_pre.append(rs_single_pre)
            first_param_ref_pre = raw_param_refs_pre[0] if raw_param_refs_pre else ""
            has_external_param_ref = bool(
                first_param_ref_pre and (not prev_out_url_pre or first_param_ref_pre != prev_out_url_pre)
            )
            if slotted_ctx.upstream_image_meta:
                um0 = slotted_ctx.upstream_image_meta[0]
                um0_r = str(um0.get("ratio") or "").strip().replace("：", ":")
                if um0.get("width") and um0.get("height"):
                    inferred_studio_src_ratio = _closest_canonical_image_ratio(
                        _safe_num(um0.get("width"), 0.0),
                        _safe_num(um0.get("height"), 0.0),
                    ) or (um0_r if um0_r in _CANONICAL_IMAGE_RATIO_SET else "")
                elif um0_r in _CANONICAL_IMAGE_RATIO_SET:
                    inferred_studio_src_ratio = um0_r
            elif not has_external_param_ref:
                prev_r_cand = str(prev_output.get("ratio") or "").strip().replace("：", ":")
                if prev_r_cand in _CANONICAL_IMAGE_RATIO_SET:
                    inferred_studio_src_ratio = prev_r_cand
                elif prev_output.get("width") and prev_output.get("height"):
                    inferred_studio_src_ratio = (
                        _closest_canonical_image_ratio(
                            _safe_num(prev_output.get("width"), 0.0),
                            _safe_num(prev_output.get("height"), 0.0),
                        )
                        or ""
                    )
        ratio = (
            explicit_ratio
            or inferred_studio_src_ratio
            or ("" if _pre_lock_studio_src_ratio else bible_default_ratio)
            or "16:9"
        )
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
            ratio=ratio,
            use_sandbox=use_sandbox,
        )
        ratio = video_plan.ratio
        result_entry: dict[str, Any] = {}
        generated_provider_name: str | None = None
        pending_assets: list[Asset] = []
        extra_layer_entries: list[dict[str, Any]] = []
        extra_audio_stem_entries: list[dict[str, Any]] = []
        dubbed_video_entry: dict[str, Any] | None = None
        dubbed_video_title_suffix: str = ""
        raw_audio_subtitle: Any = None
        raw_audio_subtitle_srt: str | None = None
        raw_audio_duration: Any = None
        suppress_audio_subtitle_fallback = False
        is_vc_model = False
        is_vc_dashscope = False
        resolved_voice_clone_id: str | None = None
        resolved_vc_row: UserVoiceClone | None = None
        resolved_vc_source_url = ""
        resolved_vc_model_spec = ""
        upstream_raw_audio_url = ""
        explicit_raw_audio_url = ""
        param_ref_audio_url = ""
        upstream_title_vc = ""
        migrated_own_clone = False
        mismatched_own_ds_voice = False
        card_voice_clone_id = ""
        connected_ref_audio = ""

        if use_sandbox:
            generated_provider_name = "sandbox"
            await _abort_if_stopped_before_vendor_call()
            await asyncio.sleep(0.35)
            await _report_progress(55, "本地沙盒引擎正在合成结果...")
            await asyncio.sleep(0.35)

            if node.node_type == "text":
                thinking_effort = str(params.get("thinking_effort") or "fast")
                txt = synthesize_sandbox_text(prompt, upstream_text)
                mode_label = "专家深度推理" if thinking_effort == "expert" else "快速思考"
                sandbox_reasoning = (
                    f"已按「{mode_label}」模式分析提示词与上游上下文并整理结构化回复。"
                    if thinking_effort != "off"
                    else None
                )
                result_entry = {
                    "text": txt,
                    "reasoning": sandbox_reasoning,
                    "provider": "sandbox",
                    "model_id": model_spec or "sandbox:doubao-seed-2-1-preview",
                }
                node.summary = txt.splitlines()[0].lstrip("# ").strip()[:100]

            elif node.node_type in ("image", "video"):
                tag_prompt = f"[Draft 480P] {prompt}" if (node.node_type == "video" and video_plan.draft) else prompt
                svg_bytes = synthesize_sandbox_svg(
                    tag_prompt,
                    kind=node.node_type,
                    ratio=ratio,
                    version=next_ver,
                    watermark=watermark,
                    transparent_bg=transparent_bg,
                )
                result_entry = await _call_persist_media_result(
                    db,
                    node,
                    storage,
                    None,
                    svg_bytes,
                    "image/svg+xml",
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                    pending_assets=pending_assets,
                )
                result_entry["model_id"] = model_spec or (
                    "sandbox:seedream-5.5" if node.node_type == "image" else "sandbox:seedance-2.5"
                )
                result_entry["ratio"] = ratio
                result_entry["watermark"] = watermark
                if node.node_type == "video":
                    result_entry["is_draft"] = bool(video_plan.draft)
                    result_entry["resolution"] = video_plan.resolution
                    result_entry["output_format"] = video_plan.output_format
                    if draft_task_id_param:
                        result_entry["draft_task_id"] = draft_task_id_param
                        result_entry["ratio"] = (
                            str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
                            or str(prev_output.get("ratio") or "").strip()
                            or "16:9"
                        )
                        sb_dur = 0
                        prev_dur_raw_sb = prev_output.get("duration")
                        if prev_dur_raw_sb is not None and not isinstance(prev_dur_raw_sb, bool):
                            try:
                                parsed_prev_sb = int(round(float(prev_dur_raw_sb)))
                                if parsed_prev_sb > 0:
                                    sb_dur = parsed_prev_sb
                            except (TypeError, ValueError):
                                sb_dur = 0
                        result_entry["duration"] = sb_dur if sb_dur > 0 else 5
                    else:
                        min_vid_dur_sb, max_vid_dur_sb = (
                            (2, 45)
                            if video_plan.is_happywan_provider
                            else (4, 15)
                            if video_plan.is_seedance_2_0
                            else (4, 30)
                        )
                        has_exp_dur_sb = (
                            "duration" in params
                            and params.get("duration") is not None
                            and str(params.get("duration")).strip() != ""
                        )
                        if not has_exp_dur_sb and slotted_ctx.max_audio_drive_duration_sec > 0:
                            sb_dur = max(
                                min_vid_dur_sb,
                                min(
                                    max_vid_dur_sb,
                                    int(math.ceil(slotted_ctx.max_audio_drive_duration_sec)),
                                ),
                            )
                        else:
                            raw_d_val_sb = params.get("duration")
                            raw_d_str_sb = str(raw_d_val_sb if raw_d_val_sb is not None else "5").strip().lower()
                            if raw_d_str_sb in ("-1", "-1s", "auto", "adaptive") or (
                                isinstance(raw_d_val_sb, (int, float))
                                and not isinstance(raw_d_val_sb, bool)
                                and int(raw_d_val_sb) == -1
                            ):
                                sb_dur = 5
                            else:
                                dur_m_sb = re.search(r"-?\d+", raw_d_str_sb)
                                parsed_d_sb = int(dur_m_sb.group(0)) if dur_m_sb else 5
                                sb_dur = (
                                    5 if parsed_d_sb <= 0 else max(min_vid_dur_sb, min(max_vid_dur_sb, parsed_d_sb))
                                )
                        result_entry["duration"] = sb_dur
                elif node.node_type == "image" and _coerce_bool(params.get("layer_decomposition"), False):
                    for l_idx, l_label in enumerate(("主体前景层", "环境背景层"), start=1):
                        layer_svg = synthesize_sandbox_svg(
                            f"{prompt} · {l_label}",
                            kind="image",
                            ratio=ratio,
                            version=next_ver,
                            watermark=watermark,
                            transparent_bg=True,
                        )
                        l_entry = await _call_persist_media_result(
                            db,
                            node,
                            storage,
                            None,
                            layer_svg,
                            "image/svg+xml",
                            owner_user_id=owner_user_id,
                            prompt=f"{prompt} (图层 #{l_idx} · {l_label})",
                            pending_assets=pending_assets,
                        )
                        l_entry["model_id"] = model_spec or "sandbox:seedream-5.5"
                        l_entry["ratio"] = ratio
                        l_entry["watermark"] = watermark
                        extra_layer_entries.append(l_entry)
                node.summary = f"{'图像' if node.node_type == 'image' else '视频'} v{next_ver}: {prompt[:72]}"

            elif node.node_type == "audio":
                wav_bytes = synthesize_sandbox_wav(prompt)
                result_entry = await _call_persist_media_result(
                    db,
                    node,
                    storage,
                    None,
                    wav_bytes,
                    "audio/wav",
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                    pending_assets=pending_assets,
                )
                sb_voice = resolve_voice_preset(
                    params.get("voice_id") or params.get("voice_type") or params.get("speaker") or params.get("voice")
                )
                sb_enable_sub = _coerce_bool(params.get("subtitles"), default=False)
                sb_raw_purpose = str(params.get("purpose") or "").strip().lower()
                sb_has_audio_refs = bool(
                    slotted_ctx.edge_audio_entries
                    or params.get("reference_audios")
                    or params.get("reference_audio_url")
                    or params.get("reference_audio_urls")
                    or params.get("voice_reference_audio_url")
                )
                sb_has_quoted = bool(_SA15_QUOTED_DIALOGUE_RE.search(prompt or ""))
                sb_purpose = (
                    sb_raw_purpose
                    if sb_raw_purpose
                    else _infer_audio_purpose_when_empty(
                        node_title=node.title,
                        prompt_text=prompt,
                        has_voice_signal=bool(sb_voice or sb_has_audio_refs or sb_enable_sub or sb_has_quoted),
                    )
                )
                if eff_audio_task_pre in ("separate", "dubbing"):
                    sb_purpose = eff_audio_task_pre
                    if eff_audio_task_pre == "separate" or (
                        eff_audio_task_pre == "dubbing"
                        and bool(
                            params.get("custom_subtitle")
                            or (
                                isinstance(params.get("dubbing_config"), dict)
                                and params["dubbing_config"].get("custom_subtitle")
                            )
                        )
                    ):
                        suppress_audio_subtitle_fallback = True
                elif not sb_raw_purpose:
                    params["purpose"] = sb_purpose
                if sb_purpose in ("music", "sfx") and not (
                    _SA15_QUOTED_DIALOGUE_RE.search(prompt or "") or "{" in (prompt or "")
                ):
                    suppress_audio_subtitle_fallback = True
                if sb_purpose in ("voice", "tts", "speech", "narration", "dialogue"):
                    result_entry["transcript"] = prompt
                result_entry["purpose"] = sb_purpose
                result_entry["watermark"] = watermark
                result_entry["model_id"] = model_spec or "sandbox:seed-audio-1.0"
                sb_dur = await _resolve_audio_duration_seconds(
                    None,
                    audio_bytes=wav_bytes,
                    audio_url=result_entry.get("url"),
                    mime_type="audio/wav",
                    prompt=prompt,
                    db=db,
                    node=node,
                    storage=storage,
                    owner_user_id=owner_user_id,
                )
                raw_audio_duration = sb_dur
                result_entry["duration"] = sb_dur
                node.summary = f"音频 v{next_ver}: {prompt[:72]}"
            else:
                raise ValueError(f"Unsupported node_type: {node.node_type}")
        else:
            if node.node_type == "text":
                spec_low_txt = (model_spec or "").strip().lower()
                use_deepseek_llm = bool(
                    spec_low_txt.startswith("deepseek")
                    or (not spec_low_txt and not settings.volcengine_ark_api_key and bool(settings.deepseek_api_key))
                )
                if use_deepseek_llm:
                    provider, model_id = models.resolve_agent_llm(model_spec or "deepseek:deepseek-flash")
                else:
                    provider, model_id = models.resolve_llm(model_spec)
                generated_provider_name = getattr(provider, "provider_name", None)
                is_pure_text_minimax_llm = (
                    str(generated_provider_name or "").strip().lower() == "minimax" or "minimax-m4" in model_id.lower()
                )
                thinking_effort = str(params.get("thinking_effort") or "fast")
                thinking_enabled: bool | None = False if thinking_effort in ("off", "none") else True
                llm_extra_params: dict[str, Any] = {}
                for allowed_key in ("temperature", "top_p", "max_output_tokens", "max_tokens"):
                    if params.get(allowed_key) is not None:
                        llm_extra_params[allowed_key] = params[allowed_key]
                if use_deepseek_llm:
                    llm_extra_params["thinking_effort"] = thinking_effort
                elif (
                    thinking_enabled
                    and thinking_effort
                    and thinking_effort.lower() != "auto"
                    and ("doubao-seed-2" in model_id or "doubao-seed-evolving" in model_id)
                ):
                    llm_extra_params["reasoning_effort"] = thinking_effort
                text_prompt_for_llm = effective_prompt
                text_img_urls = list(all_ref_images)
                text_vid_urls = list(upstream_videos)
                text_aud_urls = list(upstream_audios)
                if is_pure_text_minimax_llm:
                    mm_media_notes: list[str] = []
                    for im_m in slotted_ctx.upstream_image_meta[:6]:
                        im_t = str(im_m.get("title") or "图片").strip()
                        im_c = str(im_m.get("caption") or im_m.get("summary") or "").strip()
                        if im_c and im_c[:40] not in text_prompt_for_llm:
                            mm_media_notes.append(f"[{im_t} 图片内容摘要]: {im_c[:600]}")
                    for vn in slotted_ctx.upstream_video_nodes[:3]:
                        vout_n = dict(vn.output or {})
                        v_title = (vn.title or "视频").strip()
                        cap_v = (
                            str(vout_n["media_caption"]).strip()
                            if _has_valid_media_caption(vout_n)
                            else str(vn.summary or "").strip()
                        )
                        if cap_v and cap_v[:40] not in text_prompt_for_llm:
                            mm_media_notes.append(f"[{v_title} 视频内容解析]: {cap_v[:700]}")
                    for an in slotted_ctx.upstream_audio_nodes[:4]:
                        aout_n = dict(an.output or {})
                        a_title = (an.title or "音频").strip()
                        cap_a = (
                            str(aout_n["media_caption"]).strip()
                            if _has_valid_media_caption(aout_n)
                            else str(aout_n.get("transcript") or aout_n.get("text") or an.summary or "").strip()
                        )
                        if cap_a and cap_a[:40] not in text_prompt_for_llm:
                            mm_media_notes.append(f"[{a_title} 音频内容/台词]: {cap_a[:600]}")
                    if mm_media_notes:
                        text_prompt_for_llm = f"{text_prompt_for_llm}\n\n上游多媒体上下文摘要:\n" + "\n".join(
                            mm_media_notes
                        )
                    text_img_urls = []
                    text_vid_urls = []
                    text_aud_urls = []
                elif use_deepseek_llm and (
                    slotted_ctx.upstream_video_nodes
                    or slotted_ctx.upstream_audio_nodes
                    or upstream_videos
                    or upstream_audios
                ):
                    from app.agents.perception import (
                        _normalize_image_for_deepseek_vision,
                        build_video_keyframes_sheet,
                    )

                    ds_media_notes: list[str] = []
                    for vn in slotted_ctx.upstream_video_nodes[:3]:
                        vout_n = dict(vn.output or {})
                        v_title = (vn.title or "视频").strip()
                        if _has_valid_media_caption(vout_n):
                            cap_v = str(vout_n["media_caption"]).strip()
                            if cap_v[:40] not in text_prompt_for_llm:
                                ds_media_notes.append(f"[{v_title} 视频内容解析]: {cap_v[:700]}")
                        v_raw_u = str(vout_n.get("url") or "").strip()
                        if v_raw_u:
                            try:
                                sheet_b = await build_video_keyframes_sheet(
                                    v_raw_u,
                                    num_frames=3,
                                    storage=storage,
                                    node=vn,
                                    db=db,
                                    requester_user_id=owner_user_id,
                                )
                                if sheet_b:
                                    nb, nm, _, _ = await asyncio.to_thread(
                                        _normalize_image_for_deepseek_vision,
                                        sheet_b,
                                        "image/png",
                                    )
                                    data_u = f"data:{nm};base64,{await _b64encode_async(nb)}"
                                    if data_u not in text_img_urls:
                                        text_img_urls.append(data_u)
                                        ds_media_notes.append(f"[{v_title} 首/中/尾三帧胶片预览已附于参考图]")
                            except Exception as sheet_exc:
                                logger.warning(
                                    "Failed extracting 3-frame strip for DeepSeek text node %s from video %s: %s",
                                    node_id,
                                    vn.id,
                                    sheet_exc,
                                )
                    for an in slotted_ctx.upstream_audio_nodes[:4]:
                        aout_n = dict(an.output or {})
                        a_title = (an.title or "音频").strip()
                        if _has_valid_media_caption(aout_n):
                            cap_a = str(aout_n["media_caption"]).strip()
                            if cap_a[:40] not in text_prompt_for_llm:
                                ds_media_notes.append(f"[{a_title} 音频内容解析]: {cap_a[:700]}")
                        else:
                            aud_txt = str(aout_n.get("transcript") or aout_n.get("text") or "").strip()
                            if aud_txt and aud_txt[:40] not in text_prompt_for_llm:
                                ds_media_notes.append(f"[{a_title} 音频台词/文本]: {aud_txt[:600]}")
                    if ds_media_notes:
                        text_prompt_for_llm = f"{text_prompt_for_llm}\n\n上游音视频上下文:\n" + "\n".join(
                            ds_media_notes
                        )
                    text_vid_urls = []
                    text_aud_urls = []

                await _abort_if_stopped_before_vendor_call()
                text_audit = await begin_audit(
                    category="text_gen",
                    provider=getattr(provider, "provider_name", None),
                    model_id=model_id,
                    action="direct_text_gen",
                    input_summary=prompt,
                    input_payload={
                        "prompt": prompt,
                        "refs": {
                            "images": len(text_img_urls),
                            "videos": len(text_vid_urls),
                            "audios": len(text_aud_urls),
                        },
                    },
                    params={
                        "thinking_effort": thinking_effort,
                        "thinking_enabled": thinking_enabled,
                        **llm_extra_params,
                    },
                )
                active_audit_handle = text_audit
                vendor_dispatched = True
                await release_readonly_tx(db)
                try:
                    with text_audit.bind(), generation_attempt.dispatch():
                        res = await provider.generate_text(
                            TextGenerationRequest(
                                model_id=model_id,
                                prompt=text_prompt_for_llm,
                                system_prompt=(
                                    str(params["system_prompt"])[:4000] if params.get("system_prompt") else None
                                ),
                                image_urls=text_img_urls,
                                video_urls=text_vid_urls,
                                audio_urls=text_aud_urls,
                                thinking_enabled=thinking_enabled,
                                params=llm_extra_params,
                            )
                        )
                except BaseException as exc:
                    is_cancel = isinstance(exc, (ExecutionCancelledError, asyncio.CancelledError))
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await text_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            error=exc,
                        )
                    raise
                await text_audit.finish(
                    status="success",
                    usage=getattr(res, "usage", None),
                    vendor_request_id=getattr(res, "vendor_request_id", None),
                    output_summary=res.text,
                    output_payload={
                        "text_length": len(res.text or ""),
                        "has_reasoning": bool(res.reasoning),
                    },
                )
                result_entry = {
                    "text": res.text,
                    "reasoning": res.reasoning,
                    "provider": res.provider,
                    "model_id": res.model_id,
                }
                node.summary = res.text[:120]

            elif node.node_type == "image":
                dropped_img_refs = [item for item in slotted_ctx.dropped_media_refs if item[1] == "image"]
                if dropped_img_refs:
                    bad_titles = "、".join(dict.fromkeys(item[0] for item in dropped_img_refs[:3]))
                    raise RuntimeError(
                        f"上游参考图片节点「{bad_titles}」读取或编码失败，已中止生成以防退化为纯文生图，"
                        "请检查原图是否已失效、格式是否受支持或超出体积上限"
                    )
                provider, model_id = models.resolve_image(model_spec)
                generated_provider_name = getattr(provider, "provider_name", None)
                img_prov_name = str(generated_provider_name or "").strip().lower()
                layer_decomp = is_image_layer_decomp
                if layer_decomp and img_prov_name != "volcengine":
                    raise ValueError("图层拆分仅火山方舟 Seedream 5.5 支持，请切换至 Seedream 5.5 后再开启图层拆分")
                raw_refs = params.get("reference_images")
                explicit_ref_pairs: list[tuple[str, str | None]] = []
                if isinstance(raw_refs, list) and raw_refs:
                    explicit_ref_pairs = await _resolve_ref_tokens_with_labels(
                        raw_refs[:1] if layer_decomp else raw_refs,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_ark_asset=False,
                        allow_tos_uri=False,
                        inline_budget=inline_budget,
                    )
                explicit_refs = [u for u, _ in explicit_ref_pairs]

                resolved_mask: str | None = None
                bbox_postprocess_pct: tuple[float, float, float, float] | None = None
                inpaint_base_raw_url: str | None = None
                inpaint_orig_bytes_cached: bytes | None = None
                bbox_constraint_block: str | None = None

                if layer_decomp:
                    primary_layer_img: str | None = None
                    if explicit_refs:
                        primary_layer_img = explicit_refs[0]
                    elif upstream_images:
                        primary_layer_img = upstream_images[0]
                    elif prev_output.get("url"):
                        prev_layer_urls = await _resolve_ref_tokens_to_provider_urls(
                            [str(prev_output["url"])],
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                            allow_ark_asset=False,
                            allow_tos_uri=False,
                            inline_budget=inline_budget,
                        )
                        primary_layer_img = prev_layer_urls[0] if prev_layer_urls else None

                    if primary_layer_img:
                        for imeta in slotted_ctx.upstream_image_meta:
                            if imeta.get("url") == primary_layer_img:
                                uw = _safe_num(imeta.get("width"), 0.0)
                                uh = _safe_num(imeta.get("height"), 0.0)
                                if uw > 0 and uh > 0:
                                    upx = int(uw * uh)
                                    if upx < 512 * 512 or upx > 6000 * 6000:
                                        raise ValueError(
                                            f"图层拆解输入图片像素总量（{int(uw)}×{int(uh)}={upx:,}）"
                                            "超出允许范围 [512×512, 6000×6000]，请调整图片分辨率后重试"
                                        )
                                break

                        if primary_layer_img.startswith("data:"):
                            hdr_ld, _, b64_ld = primary_layer_img.partition(",")
                            mime_ld = (
                                hdr_ld[5:].split(";", 1)[0].strip().lower()
                                if hdr_ld.startswith("data:")
                                else "image/png"
                            )
                            try:
                                raw_ld_bytes = await _b64decode_async(b64_ld)
                            except Exception:
                                raw_ld_bytes = b""
                            if raw_ld_bytes:
                                conv_b, conv_m, _ = await asyncio.to_thread(
                                    _prepare_layer_decomp_image_sync, raw_ld_bytes, mime_ld
                                )
                                primary_layer_img = f"data:{conv_m};base64," + await _b64encode_async(conv_b)
                        elif primary_layer_img.startswith(("http://", "https://")):
                            ld_ext = Path(primary_layer_img.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
                            if ld_ext in _LAYER_DECOMP_UNSUPPORTED_IMAGE_EXTS:
                                raw_ld_remote = await _load_media_bytes_for_processing(
                                    primary_layer_img,
                                    db=db,
                                    node=node,
                                    storage=storage,
                                    requester_user_id=owner_user_id,
                                )
                                if raw_ld_remote:
                                    conv_b, conv_m, _ = await asyncio.to_thread(
                                        _prepare_layer_decomp_image_sync,
                                        raw_ld_remote,
                                        f"image/{ld_ext.lstrip('.')}",
                                    )
                                    primary_layer_img = f"data:{conv_m};base64," + await _b64encode_async(conv_b)
                    ref_imgs = [primary_layer_img] if primary_layer_img else []
                    clean_lp = (prompt or "").strip()
                    node_title_clean = (node.title or "").strip()
                    is_auto_layer_prompt = (
                        not clean_lp
                        or clean_lp.lower() in _DEFAULT_AUTO_LAYER_PROMPTS
                        or (
                            bool(node_title_clean)
                            and clean_lp == node_title_clean
                            and (
                                "拆层" in clean_lp
                                or "图层拆解" in clean_lp
                                or clean_lp.lower() in _DEFAULT_AUTO_LAYER_PROMPTS
                            )
                        )
                        or clean_lp.endswith("· 图层拆解")
                        or clean_lp.endswith("· 智能拆层")
                    )
                    effective_prompt = "" if is_auto_layer_prompt else clean_lp
                else:
                    raw_mask_url = eff_inpaint.get("mask_url") or params.get("mask_url")
                    if raw_mask_url:
                        mask_urls = await _resolve_ref_tokens_to_provider_urls(
                            [raw_mask_url],
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                            allow_ark_asset=False,
                            allow_tos_uri=False,
                            inline_budget=inline_budget,
                        )
                        resolved_mask = mask_urls[0] if mask_urls else None

                    raw_point_tags = eff_inpaint.get("point_tags")
                    point_tags: list[str] = (
                        [str(pt).strip() for pt in raw_point_tags if str(pt or "").strip()]
                        if isinstance(raw_point_tags, list)
                        else []
                    )

                    raw_bbox = eff_inpaint.get("mask_bbox_pct") or params.get("mask_bbox_pct")
                    if isinstance(raw_bbox, dict):
                        if any(k in raw_bbox for k in ("x0", "x1", "y0", "y1")):
                            rx0 = _safe_num(raw_bbox.get("x0", 0), 0.0)
                            rx1 = _safe_num(raw_bbox.get("x1", 100), 100.0)
                            ry0 = _safe_num(raw_bbox.get("y0", 0), 0.0)
                            ry1 = _safe_num(raw_bbox.get("y1", 100), 100.0)
                            bbox_vals = (rx0, rx1, ry0, ry1)
                            is_frac_bbox = max(bbox_vals) <= 1.0 and any(0.0 < v < 1.0 for v in bbox_vals)
                            scale_pct = 100.0 if is_frac_bbox else 1.0
                            x0_f = max(0.0, min(100.0, rx0 * scale_pct))
                            x1_f = max(x0_f, min(100.0, rx1 * scale_pct))
                            y0_f = max(0.0, min(100.0, ry0 * scale_pct))
                            y1_f = max(y0_f, min(100.0, ry1 * scale_pct))
                        else:
                            bx = _safe_num(raw_bbox.get("x", 0), 0.0)
                            by = _safe_num(raw_bbox.get("y", 0), 0.0)
                            bw = _safe_num(raw_bbox.get("w", 100), 100.0)
                            bh = _safe_num(raw_bbox.get("h", 100), 100.0)
                            bbox_vals = (bx, by, bw, bh)
                            is_frac_bbox = max(bbox_vals) <= 1.0 and any(0.0 < v < 1.0 for v in bbox_vals)
                            scale_pct = 100.0 if is_frac_bbox else 1.0
                            x0_f = max(0.0, min(100.0, bx * scale_pct))
                            x1_f = max(x0_f, min(100.0, (bx + bw) * scale_pct))
                            y0_f = max(0.0, min(100.0, by * scale_pct))
                            y1_f = max(y0_f, min(100.0, (by + bh) * scale_pct))
                        x0, x1 = round(x0_f), round(x1_f)
                        y0, y1 = round(y0_f), round(y1_f)
                        bx1 = max(0, min(999, int(round((x0_f / 100.0) * 1000.0))))
                        by1 = max(0, min(999, int(round((y0_f / 100.0) * 1000.0))))
                        bx2 = max(bx1, min(999, int(round((x1_f / 100.0) * 1000.0))))
                        by2 = max(by1, min(999, int(round((y1_f / 100.0) * 1000.0))))
                        nl_bbox_block = (
                            f"[局部重绘选区约束：仅修改画面左起 {x0}%~{x1}%、上起 {y0}%~{y1}% 涂抹区域，"
                            "其余未涂抹背景与主体像素严格保持原图不变]"
                        )
                        bbox_constraint_block = (
                            f"图 1 <bbox>{bx1} {by1} {bx2} {by2}</bbox>\n{nl_bbox_block}"
                            if img_prov_name == "volcengine"
                            else nl_bbox_block
                        )
                        bbox_postprocess_pct = (x0_f, y0_f, x1_f, y1_f)

                    _omit_outpaint_edge_imgs = bool(
                        _pre_img_studio_mode == "outpaint" and resolved_mask and explicit_ref_pairs
                    )
                    _eff_edge_img_entries = [] if _omit_outpaint_edge_imgs else slotted_ctx.edge_image_entries
                    base_img_entries_ordered: list[tuple[str, str | None, str | None]] = [
                        *((u, lbl, None) for u, lbl in explicit_ref_pairs),
                        *((u, lbl, None) for lbl, u in _eff_edge_img_entries),
                        *character_ref_entries_standard,
                    ]
                    if resolved_mask or isinstance(raw_bbox, dict) or point_tags:
                        inpaint_base_raw_url = (
                            str(
                                eff_inpaint.get("source_image_url")
                                or (raw_refs[0] if isinstance(raw_refs, list) and raw_refs else "")
                                or prev_output.get("url")
                                or (slotted_ctx.raw_edge_image_urls[0] if slotted_ctx.raw_edge_image_urls else "")
                                or (upstream_images[0] if upstream_images else "")
                            ).strip()
                            or None
                        )
                        if inpaint_base_raw_url:
                            base_provider_pairs = await _resolve_ref_tokens_with_labels(
                                [inpaint_base_raw_url],
                                db=db,
                                canvas_id=canvas_id,
                                context_node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                                allow_ark_asset=False,
                                allow_tos_uri=False,
                            )
                            if base_provider_pairs:
                                base_img_entries_ordered = [
                                    (base_provider_pairs[0][0], base_provider_pairs[0][1], None),
                                    *((u, lbl, None) for u, lbl in explicit_ref_pairs),
                                    *((u, lbl, None) for lbl, u in _eff_edge_img_entries),
                                    *character_ref_entries_standard,
                                ]
                            if not explicit_ratio:
                                prev_out_url_s = str(prev_output.get("url") or "").strip()
                                prev_out_ratio_s = str(prev_output.get("ratio") or "").strip().replace("：", ":")
                                same_as_prev_out = not prev_out_url_s or inpaint_base_raw_url == prev_out_url_s
                                inferred_inpaint_ratio: str | None = None
                                if same_as_prev_out and prev_out_ratio_s in _CANONICAL_IMAGE_RATIO_SET:
                                    inferred_inpaint_ratio = prev_out_ratio_s
                                if inferred_inpaint_ratio is None:
                                    inpaint_orig_bytes_cached = await _load_media_bytes_for_processing(
                                        inpaint_base_raw_url,
                                        db=db,
                                        node=node,
                                        storage=storage,
                                        requester_user_id=owner_user_id,
                                    )
                                    await release_readonly_tx(db)
                                    if inpaint_orig_bytes_cached:
                                        orig_dims_pre = await asyncio.to_thread(
                                            _probe_image_dimensions_sync,
                                            inpaint_orig_bytes_cached,
                                        )
                                        if orig_dims_pre is not None:
                                            inferred_inpaint_ratio = _closest_canonical_image_ratio(
                                                orig_dims_pre[0], orig_dims_pre[1]
                                            )
                                if (
                                    inferred_inpaint_ratio is None
                                    and same_as_prev_out
                                    and prev_output.get("width")
                                    and prev_output.get("height")
                                ):
                                    inferred_inpaint_ratio = _closest_canonical_image_ratio(
                                        _safe_num(prev_output.get("width"), 0.0),
                                        _safe_num(prev_output.get("height"), 0.0),
                                    )
                                if inferred_inpaint_ratio is None and prev_out_ratio_s in _CANONICAL_IMAGE_RATIO_SET:
                                    inferred_inpaint_ratio = prev_out_ratio_s
                                if inferred_inpaint_ratio:
                                    ratio = inferred_inpaint_ratio

                    merged_img_entries = _dedup_labeled_urls(base_img_entries_ordered)
                    max_img_refs = _image_model_max_refs(
                        f"{img_prov_name}:{model_id}" if img_prov_name else model_id,
                        has_mask=bool(resolved_mask),
                    )
                    final_img_entries_list = merged_img_entries[:max_img_refs]
                    ref_imgs = [u for u, _, _ in final_img_entries_list]

                    img_char_first_idx: dict[str, int] = {}
                    img_token_map: dict[str, str] = {}
                    seen_img_tok_low: set[str] = set()
                    for idx_im, (_u, ntitles, cnames) in enumerate(final_img_entries_list, start=1):
                        prompt_idx = idx_im if (not resolved_mask or idx_im == 1) else idx_im + 1
                        for nt in ntitles:
                            nt_low = nt.lower()
                            if nt_low not in seen_img_tok_low:
                                seen_img_tok_low.add(nt_low)
                                img_token_map[nt] = f"图{prompt_idx}"
                        for cn in cnames:
                            cn_low = cn.lower()
                            img_char_first_idx.setdefault(cn_low, prompt_idx)
                            if cn_low not in seen_img_tok_low:
                                seen_img_tok_low.add(cn_low)
                                img_token_map[cn] = f"图{prompt_idx}"
                    for idx_im, (_u, _ntitles, cnames) in enumerate(final_img_entries_list, start=1):
                        prompt_idx = idx_im if (not resolved_mask or idx_im == 1) else idx_im + 1
                        for cn in cnames:
                            for al in char_aliases_by_name_low.get(cn.lower(), ()):
                                al_low = al.lower()
                                if al_low not in seen_img_tok_low:
                                    seen_img_tok_low.add(al_low)
                                    img_token_map[al] = f"图{prompt_idx}"

                    preserve_img_tokens = [
                        *slotted_ctx.upstream_node_titles,
                        *(str(c.get("name") or "").strip() for c in all_cards if isinstance(c, dict)),
                        *(al for c in all_cards if isinstance(c, dict) for al in _extract_card_clean_aliases(c)),
                    ]
                    prompt_for_img = prompt
                    if (
                        resolved_mask
                        and len(final_img_entries_list) >= 2
                        and "参考图2白色区域" not in prompt_for_img
                        and not re.search(r"图\s*2[^，。,\n]{0,12}蒙版", prompt_for_img)
                    ):
                        inp_prot_items: list[str] = []

                        def _mask_inp_span(m_sp: re.Match[str]) -> str:
                            ph = f"__INP_PROT_{len(inp_prot_items)}__"
                            inp_prot_items.append(m_sp.group(0))
                            return ph

                        prompt_for_img = _SPATIAL_TAG_SPAN_RE.sub(_mask_inp_span, prompt_for_img)
                        prompt_for_img = re.sub(
                            r"""https?://[^\s，。；！？：、（）【】《》"“”'‘’<>)\]]+""",
                            _mask_inp_span,
                            prompt_for_img,
                        )
                        if "@" in prompt_for_img:
                            known_non_mod_tokens = sorted(
                                {
                                    clean_tok
                                    for raw_tok in (*img_token_map.keys(), *preserve_img_tokens)
                                    for clean_tok in [(raw_tok or "").strip().lstrip("@").strip()]
                                    if clean_tok
                                    and not _CANONICAL_MODALITY_TOKEN_RE.match(clean_tok)
                                    and not re.match(r"^(?:参考)?图片?\s*\d+$", clean_tok)
                                },
                                key=lambda s: (-len(s), s),
                            )
                            at_branches: list[str] = []
                            if known_non_mod_tokens:
                                at_branches.append(
                                    r"@(?:"
                                    + "|".join(re.escape(t) for t in known_non_mod_tokens)
                                    + r")(?![0-9a-zA-Z_])"
                                )
                            at_branches.extend(
                                (
                                    r"@(?:参考)?图片?\s*\d+(?![0-9a-zA-Z_])",
                                    r"""@[^\s,，。；;！!？?：:、（）()\[\]【】"“”'‘’@]*?图片?\s*\d+(?![0-9a-zA-Z_])""",
                                    r"""@[^\s,，。；;！!？?：:、（）()\[\]【】"“”'‘’@]+""",
                                )
                            )
                            at_scan_re = re.compile("|".join(at_branches), re.IGNORECASE)

                            def _mask_non_mod_at(m_at: re.Match[str]) -> str:
                                tok_s = m_at.group(0)
                                if re.match(r"^@(?:参考)?图片?\s*\d+(?![0-9a-zA-Z_])$", tok_s):
                                    return tok_s
                                return _mask_inp_span(m_at)

                            prompt_for_img = at_scan_re.sub(_mask_non_mod_at, prompt_for_img)

                        max_shift_k = len(final_img_entries_list)

                        def _shift_inpaint_img_ref(m_ref: re.Match[str]) -> str:
                            k_val = int(m_ref.group(2))
                            if 2 <= k_val <= max_shift_k:
                                ref_prefix = m_ref.group(1) or ""
                                return f"{ref_prefix}图{k_val + 1}"
                            return m_ref.group(0)

                        prompt_for_img = re.sub(
                            r"@?(参考)?@?图片?\s*(\d+)(?![0-9a-zA-Z_]|\.\d)",
                            _shift_inpaint_img_ref,
                            prompt_for_img,
                        )
                        for prot_idx in range(len(inp_prot_items) - 1, -1, -1):
                            prompt_for_img = prompt_for_img.replace(
                                f"__INP_PROT_{prot_idx}__", inp_prot_items[prot_idx]
                            )

                    if img_token_map and "@" in prompt_for_img:
                        img_prompt_body = _substitute_at_tokens_in_place(
                            prompt_for_img,
                            img_token_map,
                            preserve_tokens=preserve_img_tokens,
                            skip_spatial_tags=True,
                        )
                    else:
                        img_prompt_body = prompt_for_img

                    anchor_specs_img: list[tuple[str, str, str, str]] = []
                    if matched_cards:
                        prompt_low_for_anchor = (prompt or "").lower()
                        for mc in matched_cards:
                            cname = str(mc.get("name") or "").strip().lstrip("@").strip()
                            cdesc = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("description") or "").strip()).strip()
                            cneg = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("negative_prompt") or "").strip()).strip()
                            if not cname or not (cdesc or cneg):
                                continue
                            c_aliases = _extract_card_clean_aliases(mc)
                            if c_aliases:
                                ordered_als = sorted(
                                    c_aliases,
                                    key=lambda a: 0 if a.lower() in prompt_low_for_anchor else 1,
                                )
                                alias_tag = f"（别名：{'/'.join(ordered_als[:6])}）"
                            else:
                                alias_tag = ""
                            c_img_idx = img_char_first_idx.get(cname.lower())
                            head_img = f"角色设定锚点 · {cname}{alias_tag}"
                            img_sfx = f"（见图{c_img_idx}）" if c_img_idx is not None else ""
                            anchor_specs_img.append((head_img, cdesc, img_sfx, cneg))

                    _img_studio_mode = (
                        str(
                            params.get("studio_mode")
                            or params.get("image_process_mode")
                            or params.get("studio_action")
                            or params.get("action")
                            or params.get("mode")
                            or ""
                        )
                        .strip()
                        .lower()
                    )
                    _img_transparent = bool(
                        transparent_bg
                        or _coerce_bool(params.get("transparent_bg"), False)
                        or str(params.get("background") or "").strip().lower() == "transparent"
                    )
                    _img_is_cutout = bool(_coerce_bool(params.get("cutout"), False) or _img_studio_mode == "cutout")
                    _img_has_annotated_ref = bool(str(params.get("annotated_ref_url") or "").strip())
                    _img_skip_bible = bool(
                        _coerce_bool(params.get("ignore_production_bible"), False)
                        or resolved_mask
                        or bbox_constraint_block
                        or point_tags
                        or _img_transparent
                        or _img_is_cutout
                        or _img_has_annotated_ref
                        or _img_studio_mode in _STUDIO_SKIP_BIBLE_MODES
                        or re.search(r"<\s*(?:point|bbox)\b", img_prompt_body, re.IGNORECASE)
                    )

                    # Fallback dimension probe for unmasked studio edits lacking ratio/width/height metadata
                    if (
                        not explicit_ratio
                        and not inferred_studio_src_ratio
                        and _img_studio_mode != "outpaint"
                        and not (resolved_mask or isinstance(raw_bbox, dict) or point_tags)
                        and (
                            _img_transparent
                            or _img_is_cutout
                            or _img_has_annotated_ref
                            or _img_studio_mode in _STUDIO_SKIP_BIBLE_MODES
                        )
                    ):
                        probe_src_u = str(
                            params.get("annotated_ref_url")
                            or (raw_refs[0] if isinstance(raw_refs, list) and raw_refs else "")
                            or params.get("reference_image_url")
                            or params.get("image_url")
                            or (slotted_ctx.raw_edge_image_urls[0] if slotted_ctx.raw_edge_image_urls else "")
                            or prev_output.get("url")
                            or ""
                        ).strip()
                        if probe_src_u:
                            probe_bytes = await _load_media_bytes_for_processing(
                                probe_src_u,
                                db=db,
                                node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                            )
                            await release_readonly_tx(db)
                            if probe_bytes:
                                probe_dims = await asyncio.to_thread(
                                    _probe_image_dimensions_sync,
                                    probe_bytes,
                                )
                                if probe_dims is not None:
                                    probed_r = _closest_canonical_image_ratio(probe_dims[0], probe_dims[1])
                                    if probed_r:
                                        ratio = probed_r

                    img_mandatory_tails: list[tuple[str, str]] = []
                    if bbox_constraint_block:
                        img_mandatory_tails.append(("\n\n", bbox_constraint_block))
                    if point_tags and img_prov_name == "volcengine":
                        missing_pts = [pt for pt in point_tags if pt not in img_prompt_body]
                        if missing_pts:
                            img_mandatory_tails.append(("\n", f"（定位点：{'、'.join(missing_pts)}）"))
                    if resolved_mask:
                        if _img_studio_mode == "outpaint":
                            inpaint_cn_instruction = (
                                "参考图1中央清晰区域为原画面，参考图2白色区域为需要向外自然延展补全的画幅区域，"
                                "黑色区域严格保持原图主体与细节不变，边缘透视、光影与画风无缝衔接。"
                            )
                        else:
                            inpaint_cn_instruction = (
                                "参考图1为原画面，参考图2白色区域为唯一允许重绘修改的蒙版区域，"
                                "黑色区域严禁改动，保持原构图与光影一致"
                            )
                        if inpaint_cn_instruction not in img_prompt_body:
                            img_mandatory_tails.append(("\n\n", inpaint_cn_instruction))

                    img_bible_style = (
                        str(production_bible.get("visual_style") or "").strip()
                        if (production_bible and not _img_skip_bible)
                        else ""
                    )
                    img_bible_neg = (
                        str(production_bible.get("negative_constraints") or "").strip()
                        if (production_bible and not _img_skip_bible)
                        else ""
                    )
                    effective_prompt = _assemble_budgeted_media_prompt(
                        body=img_prompt_body,
                        max_chars=_image_vendor_prompt_max_chars(img_prov_name, model_id),
                        upstream_context=(
                            capped_upstream_text if (inject_upstream_text and capped_upstream_text) else ""
                        ),
                        anchor_specs=anchor_specs_img,
                        bible_style=img_bible_style,
                        bible_neg=img_bible_neg,
                        mandatory_tail_blocks=img_mandatory_tails,
                    )

                _enforce_inline_payload_budget(
                    [*ref_imgs, resolved_mask],
                    limit_bytes=MAX_TOTAL_INLINE_BYTES_SEEDANCE,
                )
                img_size = str(params.get("size") or params.get("resolution") or "2K")
                layer_opts = (
                    dict(params["layer_decomposition_options"])
                    if isinstance(params.get("layer_decomposition_options"), dict)
                    else None
                )
                raw_explicit_bg = str(params.get("background") or "").strip().lower()
                explicit_bg = raw_explicit_bg if raw_explicit_bg in ("auto", "opaque", "transparent") else ""
                is_sr50 = _is_seedream_5_0_model(model_id)
                is_sr55 = _is_seedream_5_5_model(model_id)
                if transparent_bg or explicit_bg == "transparent":
                    effective_bg: Literal["auto", "transparent", "opaque"] = "transparent"
                elif explicit_bg in ("opaque", "auto"):
                    effective_bg = (
                        "opaque" if (is_sr50 and explicit_bg == "auto") else explicit_bg  # type: ignore[assignment]
                    )
                else:
                    if is_sr50:
                        effective_bg = "opaque"
                    elif is_sr55 and bool(ref_imgs):
                        effective_bg = "opaque"
                    else:
                        effective_bg = "auto"

                raw_img_out_fmt = str(params.get("output_format") or "").strip().lower()
                if layer_decomp or effective_bg == "transparent":
                    img_output_format: Literal["png", "jpeg"] = "png"
                elif raw_img_out_fmt in ("png", "jpeg"):
                    img_output_format = raw_img_out_fmt  # type: ignore[assignment]
                elif raw_img_out_fmt == "jpg":
                    img_output_format = "jpeg"
                else:
                    img_output_format = "png"

                img_extra_params: dict[str, Any] = {}
                coerced_img_seed = _coerce_seed_int(params.get("seed"))
                if coerced_img_seed is not None:
                    img_extra_params["seed"] = coerced_img_seed
                for allowed_key in (
                    "optimize_prompt_options",
                    "sequential_image_generation",
                    "sequential_image_generation_options",
                    "negative_prompt",
                    "prompt_extend",
                    "n",
                    "image_count",
                    "enable_sequential",
                    "sequential_count",
                ):
                    if params.get(allowed_key) is not None:
                        img_extra_params[allowed_key] = params[allowed_key]
                raw_studio_act = (
                    str(
                        params.get("studio_action")
                        or params.get("action")
                        or params.get("studio_mode")
                        or params.get("image_process_mode")
                        or ""
                    )
                    .strip()
                    .lower()
                )
                if raw_studio_act in ("inpaint", "outpaint", "relight", "upscale"):
                    img_action = raw_studio_act
                elif layer_decomp:
                    img_action = "layer_decomposition"
                elif resolved_mask or bbox_postprocess_pct is not None:
                    img_action = "inpaint"
                elif transparent_bg or effective_bg == "transparent":
                    img_action = "transparent_bg"
                elif ref_imgs:
                    img_action = "image_edit"
                else:
                    img_action = "image_gen"
                await _abort_if_stopped_before_vendor_call()
                img_audit = await begin_audit(
                    category="image",
                    provider=getattr(provider, "provider_name", None),
                    model_id=model_id,
                    action=img_action,
                    input_summary=prompt or ("自动图层拆解" if layer_decomp else ""),
                    input_payload={
                        "prompt": effective_prompt,
                        "refs": ref_imgs,
                        "has_mask": bool(resolved_mask),
                    },
                    params={
                        "size": img_size,
                        "ratio": ratio,
                        "output_format": img_output_format,
                        "background": effective_bg,
                        "watermark": watermark,
                        "layer_decomposition": layer_decomp,
                        **img_extra_params,
                    },
                )
                gen_img_kwargs: dict[str, Any] = {"on_progress": _report_progress}
                try:
                    gi_params = inspect.signature(provider.generate_image).parameters
                    gi_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in gi_params.values())
                    if gi_var_kw or "cancel_check" in gi_params:
                        gen_img_kwargs["cancel_check"] = _is_execution_cancelled
                except (TypeError, ValueError):
                    pass

                active_audit_handle = img_audit
                vendor_dispatched = True
                await release_readonly_tx(db)
                try:
                    with img_audit.bind(), generation_attempt.dispatch():
                        res = await provider.generate_image(
                            ImageGenerationRequest(
                                model_id=model_id,
                                prompt=effective_prompt,
                                reference_image_urls=ref_imgs,
                                mask_image_url=resolved_mask,
                                size=img_size,
                                ratio=ratio,
                                output_format=img_output_format,
                                background=effective_bg,
                                watermark=watermark,
                                layer_decomposition=layer_decomp,
                                layer_decomposition_options=layer_opts,
                                params=img_extra_params,
                            ),
                            **gen_img_kwargs,
                        )
                except BaseException as exc:
                    is_cancel = isinstance(exc, (ExecutionCancelledError, asyncio.CancelledError))
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await img_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            error=exc,
                        )
                    raise

                img_meta = dict(res.metadata or {})
                img_usage = img_meta.get("usage") if isinstance(img_meta.get("usage"), dict) else None
                img_req_id = getattr(res, "vendor_request_id", None) or img_meta.get("request_id") or img_meta.get("id")
                img_vtid_pre = (
                    getattr(res, "vendor_task_id", None)
                    or img_meta.get("vendor_task_id")
                    or img_meta.get("task_id")
                    or img_meta.get("id")
                )
                sorted_layers_meta: list[dict[str, Any]] = []
                img_vtid = img_vtid_pre
                try:
                    persist_url: str | None = res.media_url
                    persist_bytes: bytes | None = res.media_bytes
                    persist_mime: str = res.mime_type
                    if (resolved_mask or bbox_postprocess_pct is not None) and inpaint_base_raw_url:
                        orig_b = (
                            inpaint_orig_bytes_cached
                            if inpaint_orig_bytes_cached is not None
                            else await _load_media_bytes_for_processing(
                                inpaint_base_raw_url,
                                db=db,
                                node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                            )
                        )
                        gen_b = (
                            res.media_bytes
                            if res.media_bytes
                            else await _load_media_bytes_for_processing(
                                res.media_url,
                                db=db,
                                node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                            )
                        )
                        mask_b: bytes | None = None
                        if resolved_mask:
                            mask_b = await _load_media_bytes_for_processing(
                                resolved_mask,
                                db=db,
                                node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                            )
                        elif bbox_postprocess_pct is not None and gen_b:
                            gen_dims = await asyncio.to_thread(_probe_image_dimensions_sync, gen_b)
                            mw_pp, mh_pp = gen_dims if gen_dims is not None else (1024, 1024)
                            bx0_p, by0_p, bx1_p, by1_p = bbox_postprocess_pct
                            mask_b = await asyncio.to_thread(
                                _synthesize_bbox_mask_bytes_sync,
                                mw_pp,
                                mh_pp,
                                bx0_p,
                                by0_p,
                                bx1_p,
                                by1_p,
                            )
                        if orig_b and gen_b and mask_b:
                            comp = await asyncio.to_thread(
                                _run_pillow_inpaint_composite,
                                orig_b,
                                gen_b,
                                mask_b,
                                transparent_bg=transparent_bg or effective_bg == "transparent",
                            )
                            if comp is not None:
                                persist_url = None
                                persist_bytes, persist_mime = comp

                    if layer_decomp:
                        from app.providers.volcengine.image import sort_seedream_layer_items

                        raw_layers_meta = (
                            img_meta.get("layers")
                            if isinstance(img_meta.get("layers"), list) and img_meta.get("layers")
                            else None
                        )
                        if raw_layers_meta:
                            valid_layer_dicts = [
                                dict(item)
                                for item in raw_layers_meta
                                if isinstance(item, dict) and str(item.get("url") or "").strip()
                            ]
                            sorted_layers_meta = sort_seedream_layer_items(valid_layer_dicts)
                            if sorted_layers_meta:
                                top_layer_url = str(sorted_layers_meta[0].get("url") or "").strip()
                                if top_layer_url and top_layer_url != (res.media_url or "").strip():
                                    persist_url = top_layer_url
                                    persist_bytes = None

                    await release_readonly_tx(db)
                    result_entry = await _call_persist_media_result(
                        db,
                        node,
                        storage,
                        persist_url,
                        persist_bytes,
                        persist_mime,
                        owner_user_id=owner_user_id,
                        prompt=prompt,
                        pending_assets=pending_assets,
                    )
                    result_entry["model_id"] = model_id
                    result_entry["ratio"] = ratio
                    result_entry["resolution"] = img_size
                    result_entry["watermark"] = watermark
                    if img_meta.get("seed") is not None:
                        meta_img_seed = _coerce_seed_int(img_meta["seed"])
                        result_entry["seed"] = meta_img_seed if meta_img_seed is not None else img_meta["seed"]
                    elif coerced_img_seed is not None:
                        result_entry["seed"] = coerced_img_seed
                    img_vtid = (
                        img_meta.get("vendor_task_id")
                        or img_meta.get("task_id")
                        or img_meta.get("id")
                        or getattr(res, "vendor_task_id", None)
                    )
                    if img_vtid:
                        result_entry["vendor_task_id"] = str(img_vtid)

                    if layer_decomp:

                        def _safe_layer_z(raw_z: Any, default_z: int) -> int:
                            if raw_z is None or isinstance(raw_z, bool):
                                return default_z
                            try:
                                return int(raw_z)
                            except (TypeError, ValueError):
                                return default_z

                        if not sorted_layers_meta:
                            sorted_layers_meta.append({"url": result_entry.get("url") or res.media_url, "z_index": 0})
                            for extra_idx, extra_u in enumerate(res.extra_media_urls, start=1):
                                if extra_u:
                                    sorted_layers_meta.append({"url": extra_u, "z_index": extra_idx})

                        layers_manifest: list[dict[str, Any]] = []
                        if sorted_layers_meta:
                            base_layer = sorted_layers_meta[0]
                            base_z = _safe_layer_z(base_layer.get("z_index"), 0)
                            if base_layer.get("z_index") is not None and not isinstance(
                                base_layer.get("z_index"), bool
                            ):
                                result_entry["z_index"] = base_z
                            if str(base_layer.get("name") or "").strip():
                                result_entry["layer_name"] = str(base_layer["name"]).strip()
                            if str(base_layer.get("description") or "").strip():
                                result_entry["layer_description"] = str(base_layer["description"]).strip()
                            if base_layer.get("bounding_box") is not None:
                                result_entry["bounding_box"] = base_layer["bounding_box"]
                            if base_layer.get("text_recognition") is not None:
                                result_entry["text_recognition"] = base_layer["text_recognition"]
                            layers_manifest.append(
                                {
                                    "z_index": base_z,
                                    "url": result_entry.get("url") or base_layer.get("url"),
                                    "name": str(base_layer.get("name") or "").strip() or None,
                                    "description": str(base_layer.get("description") or "").strip() or None,
                                    "bounding_box": base_layer.get("bounding_box"),
                                    "text_recognition": base_layer.get("text_recognition"),
                                    "size": base_layer.get("size"),
                                }
                            )

                        layer_mime = res.mime_type if res.mime_type in ("image/png", "image/jpeg") else "image/png"
                        layer_ext = ".jpg" if layer_mime == "image/jpeg" else ".png"

                        spawned_layers = sorted_layers_meta[1 : 1 + MAX_SPAWNED_LAYER_NODES]
                        overflow_layers = sorted_layers_meta[1 + MAX_SPAWNED_LAYER_NODES :]

                        for l_idx, layer_item in enumerate(spawned_layers, start=1):
                            extra_u = str(layer_item.get("url") or "").strip()
                            l_z_index = _safe_layer_z(layer_item.get("z_index"), l_idx)
                            l_name = str(layer_item.get("name") or "").strip()
                            l_desc = str(layer_item.get("description") or "").strip()
                            l_bbox = layer_item.get("bounding_box")
                            l_ocr = layer_item.get("text_recognition")
                            l_size = layer_item.get("size")
                            persisted_layer_url = extra_u

                            if extra_u:
                                extra_bytes = await _load_media_bytes_for_processing(
                                    extra_u,
                                    db=db,
                                    node=node,
                                    storage=storage,
                                    requester_user_id=owner_user_id,
                                )
                                await release_readonly_tx(db)
                                extra_dims = await asyncio.to_thread(_probe_image_dimensions_sync, extra_bytes)
                                l_entry = await _call_persist_media_result(
                                    db,
                                    node,
                                    storage,
                                    None if extra_bytes else extra_u,
                                    extra_bytes,
                                    layer_mime,
                                    owner_user_id=owner_user_id,
                                    prompt=f"{prompt} ({l_name or f'图层 #{l_idx}'})".strip(),
                                    pending_assets=pending_assets,
                                )
                                l_entry["mime_type"] = layer_mime
                                l_entry["model_id"] = (
                                    f"{generated_provider_name}:{model_id}"
                                    if (generated_provider_name and ":" not in str(model_id))
                                    else model_id
                                )
                                if generated_provider_name:
                                    l_entry["generation_provider"] = str(generated_provider_name)
                                l_entry["ratio"] = ratio
                                l_entry["resolution"] = img_size
                                l_entry["watermark"] = watermark
                                l_entry["z_index"] = l_z_index
                                if l_name:
                                    l_entry["layer_name"] = l_name
                                if l_desc:
                                    l_entry["layer_description"] = l_desc
                                if l_bbox is not None:
                                    l_entry["bounding_box"] = l_bbox
                                if l_ocr is not None:
                                    l_entry["text_recognition"] = l_ocr
                                if extra_dims is not None:
                                    l_entry["width"], l_entry["height"] = extra_dims
                                extra_layer_entries.append(l_entry)
                                persisted_layer_url = str(l_entry.get("url") or extra_u)

                            layers_manifest.append(
                                {
                                    "z_index": l_z_index,
                                    "url": persisted_layer_url,
                                    "name": l_name or None,
                                    "description": l_desc or None,
                                    "bounding_box": l_bbox,
                                    "text_recognition": l_ocr,
                                    "size": l_size,
                                }
                            )

                        if overflow_layers:
                            # Mirror overflow layers (> MAX_SPAWNED_LAYER_NODES) concurrently via pure
                            # storage I/O (no DB session touches) so `layers_manifest` URLs never expire
                            # in 24h while preserving exact layer ordering.
                            ov_sem = asyncio.Semaphore(6)
                            ov_canvas_id = node.canvas_id
                            ov_node_id = node.id
                            ov_category = f"canvas/{ov_canvas_id}/layers"

                            async def _mirror_overflow_layer(ov_idx: int, ov_item: dict[str, Any]) -> dict[str, Any]:
                                extra_u = str(ov_item.get("url") or "").strip()
                                l_z_index = _safe_layer_z(ov_item.get("z_index"), ov_idx)
                                l_name = str(ov_item.get("name") or "").strip()
                                l_desc = str(ov_item.get("description") or "").strip()
                                l_bbox = ov_item.get("bounding_box")
                                l_ocr = ov_item.get("text_recognition")
                                l_size = ov_item.get("size")
                                persisted_layer_url = extra_u

                                if extra_u:
                                    async with ov_sem:
                                        try:
                                            if extra_u.startswith("data:"):
                                                header, _, b64_payload = extra_u.partition(",")
                                                if b64_payload:
                                                    ov_mime = layer_mime
                                                    if ";" in header and header.startswith("data:"):
                                                        parsed_m = header[5:].split(";", 1)[0].strip().lower()
                                                        if parsed_m in ("image/png", "image/jpeg"):
                                                            ov_mime = parsed_m
                                                    ov_ext = ".jpg" if ov_mime == "image/jpeg" else ".png"
                                                    ov_bytes = await _b64decode_async(b64_payload)
                                                    ov_key = storage.build_object_key(
                                                        category=ov_category,
                                                        filename=f"{ov_node_id}_layer_{ov_idx}{ov_ext}",
                                                        content_type=ov_mime,
                                                    )
                                                    ov_stored = await storage.put_bytes(
                                                        ov_bytes,
                                                        object_key=ov_key,
                                                        content_type=ov_mime,
                                                    )
                                                    persisted_layer_url = ov_stored.public_url
                                            elif extra_u.startswith(
                                                ("http://", "https://")
                                            ) and not is_internal_storage_url(extra_u, storage=storage):
                                                ov_stored = await storage.mirror_from_url(
                                                    extra_u,
                                                    category=ov_category,
                                                    filename=f"{ov_node_id}_layer_{ov_idx}{layer_ext}",
                                                    fallback_content_type=layer_mime,
                                                )
                                                persisted_layer_url = ov_stored.public_url
                                        except Exception as ov_exc:
                                            logger.warning(
                                                "Failed mirroring overflow layer #%d for node %s: %s",
                                                ov_idx,
                                                node_id,
                                                ov_exc,
                                            )

                                return {
                                    "z_index": l_z_index,
                                    "url": persisted_layer_url,
                                    "name": l_name or None,
                                    "description": l_desc or None,
                                    "bounding_box": l_bbox,
                                    "text_recognition": l_ocr,
                                    "size": l_size,
                                }

                            overflow_manifest_entries = await asyncio.gather(
                                *(
                                    _mirror_overflow_layer(ov_idx, ov_item)
                                    for ov_idx, ov_item in enumerate(overflow_layers, start=MAX_SPAWNED_LAYER_NODES + 1)
                                )
                            )
                            layers_manifest.extend(overflow_manifest_entries)

                        if layers_manifest:
                            result_entry["layers_manifest"] = layers_manifest
                    else:
                        raw_extra_img_urls = [
                            str(u).strip() for u in list(res.extra_media_urls or []) if str(u or "").strip()
                        ]
                        if not raw_extra_img_urls and isinstance(img_meta.get("extra_image_urls"), list):
                            raw_extra_img_urls = [
                                str(u).strip() for u in img_meta["extra_image_urls"] if str(u or "").strip()
                            ]
                        mirrored_extra_urls: list[str] = []
                        for l_idx, extra_u in enumerate(raw_extra_img_urls[:8], start=1):
                            extra_bytes = await _load_media_bytes_for_processing(
                                extra_u,
                                db=db,
                                node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                            )
                            await release_readonly_tx(db)
                            extra_dims = await asyncio.to_thread(_probe_image_dimensions_sync, extra_bytes)
                            l_entry = await _call_persist_media_result(
                                db,
                                node,
                                storage,
                                None if extra_bytes else extra_u,
                                extra_bytes,
                                res.mime_type,
                                owner_user_id=owner_user_id,
                                prompt=f"{prompt} (分镜 #{l_idx})",
                                pending_assets=pending_assets,
                            )
                            l_entry["model_id"] = (
                                f"{generated_provider_name}:{model_id}"
                                if (generated_provider_name and ":" not in str(model_id))
                                else model_id
                            )
                            if generated_provider_name:
                                l_entry["generation_provider"] = str(generated_provider_name)
                            l_entry["ratio"] = ratio
                            l_entry["resolution"] = img_size
                            l_entry["watermark"] = watermark
                            if extra_dims is not None:
                                l_entry["width"], l_entry["height"] = extra_dims
                            extra_layer_entries.append(l_entry)
                            if l_entry.get("url"):
                                mirrored_extra_urls.append(str(l_entry["url"]))
                        if mirrored_extra_urls:
                            result_entry["extra_image_urls"] = mirrored_extra_urls
                    extra_cnt_for_audit = len(
                        list(getattr(res, "extra_media_urls", None) or [])
                        or (img_meta["extra_image_urls"] if isinstance(img_meta.get("extra_image_urls"), list) else [])
                    )
                    img_media_cnt = (
                        max(1, len(sorted_layers_meta))
                        if (layer_decomp and sorted_layers_meta)
                        else (1 + extra_cnt_for_audit)
                    )
                    await img_audit.finish(
                        status="success",
                        usage=img_usage,
                        vendor_task_id=str(img_vtid) if img_vtid else None,
                        vendor_request_id=str(img_req_id) if img_req_id else None,
                        media_count=img_media_cnt,
                        output_summary=result_entry.get("url") or (prompt or "image")[:120],
                        output_payload={
                            "url": result_entry.get("url"),
                            "thumbnail_url": result_entry.get("thumbnail_url"),
                            "extra_count": len(extra_layer_entries),
                        },
                    )
                except BaseException as post_exc:
                    is_cancel = isinstance(post_exc, (ExecutionCancelledError, asyncio.CancelledError))
                    img_media_cnt_err = (
                        max(1, len(sorted_layers_meta))
                        if (layer_decomp and sorted_layers_meta)
                        else (1 + len(list(getattr(res, "extra_media_urls", None) or [])))
                    )
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await img_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            usage=img_usage,
                            vendor_task_id=str(img_vtid or img_vtid_pre) if (img_vtid or img_vtid_pre) else None,
                            vendor_request_id=str(img_req_id) if img_req_id else None,
                            media_count=img_media_cnt_err,
                            error=post_exc,
                        )
                    raise
                node.summary = f"图像 v{next_ver}: {(prompt or '自动图层拆解')[:80]}"

            elif node.node_type == "video":
                if video_plan.provider is not None:
                    provider, model_id = video_plan.provider, video_plan.model_id
                else:
                    provider, model_id = models.resolve_video(model_spec)
                vid_prov_name = (
                    str(
                        getattr(provider, "provider_name", "")
                        or video_plan.provider_name
                        or _infer_video_provider_name(model_id)
                    )
                    .strip()
                    .lower()
                )
                vid_full_spec_exec = f"{vid_prov_name}:{model_id}" if vid_prov_name else model_id
                is_seedance_provider = vid_prov_name == "volcengine"
                coerced_vid_seed = _coerce_seed_int(params.get("seed"))

                if draft_task_id_param:
                    if _is_happywan_model(vid_full_spec_exec):
                        raise ValueError(
                            "HappyWan 不支持 Seedance 2.5 两步法样片升清 (draft_task_id)，请使用 Seedance 2.5 旗舰版"
                        )
                    if not (
                        is_seedance_provider and video_plan.is_seedance_2_5_any and not video_plan.is_seedance_2_5_flash
                    ):
                        raise ValueError(
                            "两步法样片升清 (draft_task_id) 仅火山方舟 Seedance 2.5 旗舰版支持，"
                            "请切换至 Seedance 2.5 旗舰版"
                        )
                    # Step 2 two-step draft upscale (`draft_task`): allow empty prompt, no extra refs/params!
                    first_frame: str | None = None
                    last_frame: str | None = None
                    ref_images: list[str] = []
                    ref_videos: list[str] = []
                    ref_audios: list[str] = []
                    omni_task_type: Any = None
                    duration_sec = 0
                    gen_audio = _coerce_bool(
                        params.get("generate_audio")
                        if params.get("generate_audio") is not None
                        else params.get("with_audio"),
                        default=True,
                    )
                    want_last_frame = _coerce_bool(params.get("return_last_frame"), True)
                    enable_web_search = False
                    video_extra_params: dict[str, Any] = {}
                    effective_prompt = (prompt or "").strip()
                else:
                    max_vid_imgs, max_vid_vids, max_vid_auds = _video_model_ref_limits(vid_full_spec_exec)
                    disallow_vid_b64_exec = vid_prov_name in ("volcengine", "kling", "minimax")
                    disallowed_vid_b64_err = (
                        _SEEDANCE_LOCAL_VIDEO_ERROR
                        if is_seedance_provider
                        else (
                            _KLING_LOCAL_VIDEO_ERROR
                            if vid_prov_name == "kling"
                            else (_MINIMAX_LOCAL_VIDEO_ERROR if vid_prov_name == "minimax" else None)
                        )
                    )
                    if slotted_ctx.dropped_local_video_urls and max_vid_vids > 0:
                        if is_seedance_provider:
                            raise ValueError(_SEEDANCE_LOCAL_VIDEO_ERROR)
                        if vid_prov_name == "kling":
                            raise ValueError(_KLING_LOCAL_VIDEO_ERROR)
                        if vid_prov_name == "minimax":
                            raise ValueError(_MINIMAX_LOCAL_VIDEO_ERROR)
                    if not is_seedance_provider:
                        for raw_param_seq in (
                            params.get("reference_images"),
                            params.get("reference_videos"),
                            params.get("reference_audios"),
                            [
                                params.get("first_frame_url"),
                                params.get("first_frame"),
                                params.get("last_frame_url"),
                                params.get("last_frame"),
                            ],
                        ):
                            if isinstance(raw_param_seq, (list, tuple)):
                                for raw_ptok in raw_param_seq:
                                    ptok_s = str(raw_ptok or "").strip()
                                    if ptok_s.startswith(("asset://", "asset-")):
                                        raise ValueError(
                                            "asset:// 数字人资产仅火山方舟 Seedance 支持，"
                                            "当前视频平台无法解析 asset://，请改传普通参考图片或切换至 Seedance 模型"
                                        )
                    if slotted_ctx.dropped_media_refs:
                        bad_titles = "、".join(dict.fromkeys(item[0] for item in slotted_ctx.dropped_media_refs[:3]))
                        raise RuntimeError(
                            f"上游参考素材节点「{bad_titles}」读取或编码失败，已中止生成以防退化为纯文生视频，"
                            "请检查原素材是否已失效、格式异常或超出体积上限"
                        )

                    explicit_mode_val = params.get("omni_reference_task_type") or params.get("video_mode")
                    raw_mode = str(explicit_mode_val or "").strip().lower()
                    if raw_mode in ("edit", "extend") and not (is_seedance_provider or video_plan.is_wan3_video):
                        mode_cn = "原生视频编辑（edit）" if raw_mode == "edit" else "原生视频延长（extend）"
                        raise ValueError(
                            f"当前视频模型（{vid_full_spec_exec}）不支持{mode_cn}；"
                            "请切换至火山方舟 Seedance（2.0 / 2.5 / 2.5 Flash / 2.6）"
                            "或阿里云百炼万相 Wan 3.0（dashscope:wan3.0-video），或改用尾帧续接模式"
                        )
                    raw_vref_imgs = params.get("reference_images")
                    raw_vref_imgs_list: list[Any] = (
                        list(raw_vref_imgs)
                        if isinstance(raw_vref_imgs, list)
                        else ([raw_vref_imgs] if isinstance(raw_vref_imgs, str) and raw_vref_imgs.strip() else [])
                    )
                    for single_vrk in ("reference_image_url", "image_url"):
                        single_vrv = str(params.get(single_vrk) or "").strip()
                        if single_vrv and single_vrv not in raw_vref_imgs_list:
                            raw_vref_imgs_list.append(single_vrv)
                    explicit_vref_img_pairs = (
                        await _resolve_ref_tokens_with_labels(
                            raw_vref_imgs_list,
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                            allow_ark_asset=is_seedance_provider,
                            allow_tos_uri=False,
                            inline_budget=inline_budget,
                        )
                        if raw_vref_imgs_list
                        else []
                    )
                    explicit_vref_imgs = [u for u, _ in explicit_vref_img_pairs]
                    slot_first_frame = slotted_ctx.slot_first_frame
                    slot_last_frame = slotted_ctx.slot_last_frame
                    unslotted_edge_images = slotted_ctx.unslotted_edge_images
                    slotted_ref_images = slotted_ctx.slotted_ref_images

                    raw_vref_vids = params.get("reference_videos")
                    has_nonempty_raw_vref_vids = isinstance(raw_vref_vids, list) and any(
                        str(v or "").strip() for v in raw_vref_vids
                    )
                    if max_vid_vids == 0 and (bool(slotted_ctx.raw_upstream_video_urls) or has_nonempty_raw_vref_vids):
                        raise ValueError(
                            f"当前视频模型（{vid_full_spec_exec}）不支持参考视频输入；"
                            "请断开参考视频连线，或切换至支持参考视频的多模态模型"
                            "（如 Seedance、Wan 3.0 / HappyWan、kling:kling-v3-omni 或 minimax:MiniMax-H3）"
                        )
                    if slotted_ctx.dropped_local_video_urls and disallowed_vid_b64_err:
                        raise ValueError(disallowed_vid_b64_err)
                    explicit_vref_vid_pairs = (
                        await _resolve_ref_tokens_with_labels(
                            raw_vref_vids,
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                            allow_base64=not disallow_vid_b64_exec,
                            allow_ark_asset=is_seedance_provider,
                            allow_tos_uri=False,
                            disallowed_base64_error=disallowed_vid_b64_err,
                            inline_budget=inline_budget,
                        )
                        if isinstance(raw_vref_vids, list) and raw_vref_vids
                        else []
                    )
                    merged_vref_vid_entries = _dedup_labeled_urls(
                        [
                            *((u, lbl, None) for u, lbl in explicit_vref_vid_pairs),
                            *((u, lbl, None) for lbl, u in slotted_ctx.edge_video_entries),
                        ]
                    )
                    if max_vid_vids == 0 and merged_vref_vid_entries:
                        raise ValueError(
                            f"当前视频模型（{vid_full_spec_exec}）不支持参考视频输入；"
                            "请断开参考视频连线，或切换至支持参考视频的多模态模型"
                            "（如 Seedance、Wan 3.0 / HappyWan、kling:kling-v3-omni 或 minimax:MiniMax-H3）"
                        )
                    merged_vref_vids = [u for u, _, _ in merged_vref_vid_entries]

                    raw_vref_auds = params.get("reference_audios")
                    explicit_vref_aud_pairs = (
                        await _resolve_ref_tokens_with_labels(
                            raw_vref_auds,
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                            allow_ark_asset=is_seedance_provider,
                            allow_tos_uri=False,
                            inline_budget=inline_budget,
                        )
                        if isinstance(raw_vref_auds, list) and raw_vref_auds
                        else []
                    )
                    merged_vref_aud_entries = _dedup_labeled_urls(
                        [
                            *((u, lbl, None) for u, lbl in explicit_vref_aud_pairs),
                            *((u, lbl, None) for lbl, u in slotted_ctx.edge_audio_entries),
                        ]
                    )
                    if max_vid_auds == 0 and merged_vref_aud_entries:
                        raise ValueError(
                            f"当前视频模型（{vid_full_spec_exec}）不支持参考音频输入；"
                            "请断开参考音频连线，或切换至支持音频驱动的视频模型"
                            "（如 Seedance、Wan 3.0 / HappyWan、Wan 2.2 数字人口型或 minimax:MiniMax-H3）"
                        )
                    merged_vref_auds = [u for u, _, _ in merged_vref_aud_entries]

                    # NEVER promote `asset://` URLs into `first_frame` or `last_frame`!
                    raw_safe_ff = await _resolve_ref_tokens_to_provider_urls(
                        [params.get("first_frame_url") or params.get("first_frame")],
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_ark_asset=False,
                        allow_tos_uri=False,
                        inline_budget=inline_budget,
                    )
                    raw_safe_lf = await _resolve_ref_tokens_to_provider_urls(
                        [params.get("last_frame_url") or params.get("last_frame")],
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_ark_asset=False,
                        allow_tos_uri=False,
                        inline_budget=inline_budget,
                    )
                    safe_ff = [
                        u
                        for u in raw_safe_ff
                        if not u.startswith("asset://")
                        and u not in slotted_ref_images
                        and (not slot_last_frame or u != slot_last_frame)
                    ]
                    safe_lf = [
                        u
                        for u in raw_safe_lf
                        if not u.startswith("asset://")
                        and u not in slotted_ref_images
                        and (not slot_first_frame or u != slot_first_frame)
                    ]

                    if video_plan.is_minimax_hailuo_23:
                        non_card_hailuo_imgs = list(
                            dict.fromkeys(
                                [
                                    *([slot_first_frame] if slot_first_frame else []),
                                    *safe_ff,
                                    *explicit_vref_imgs,
                                    *[u for u in slotted_ctx.all_edge_images if not u.startswith("asset://")],
                                ]
                            )
                        )
                        has_any_hailuo_lf = bool(
                            slot_last_frame
                            or safe_lf
                            or str(params.get("last_frame_url") or params.get("last_frame") or "").strip()
                        )
                        if has_any_hailuo_lf or len(non_card_hailuo_imgs) > 1:
                            raise ValueError(
                                "海螺 MiniMax-Hailuo-2.3 系列仅支持首帧图生视频，不支持尾帧约束；"
                                "首尾帧过渡请切换至 minimax:MiniMax-H3"
                            )

                    is_edit_or_extend = raw_mode in ("edit", "extend")
                    is_explicit_reference = raw_mode == "reference"
                    is_first_last_mode = raw_mode == "first_last"
                    has_explicit_frame_urls = bool(safe_ff or safe_lf)
                    has_frame_slots = bool(slot_first_frame or slot_last_frame)
                    has_omni_drive_slots = bool(slotted_ctx.has_slot_audio_drive or slotted_ctx.has_slot_video_ref)

                    # Route `reference` or `audio_drive`/`video_ref` slots to omni-reference cleanly.
                    non_asset_char_imgs = [u for u in character_ref_images if not u.startswith("asset://")]
                    has_standalone_char_first_frame = (
                        is_first_last_mode
                        and not has_explicit_frame_urls
                        and not has_frame_slots
                        and not unslotted_edge_images
                        and not explicit_vref_imgs
                        and not slotted_ref_images
                        and not merged_vref_vids
                        and not merged_vref_auds
                        and bool(non_asset_char_imgs)
                    )
                    if is_edit_or_extend or is_explicit_reference:
                        use_frame_roles = False
                    elif has_omni_drive_slots and not (is_first_last_mode and has_frame_slots):
                        use_frame_roles = False
                    else:
                        use_frame_roles = (
                            has_frame_slots
                            or has_explicit_frame_urls
                            or (is_first_last_mode and bool(unslotted_edge_images))
                            or has_standalone_char_first_frame
                        )

                    first_frame = None
                    last_frame = None
                    if use_frame_roles:
                        # Live edge `slot_first_frame` / `slot_last_frame` ALWAYS take priority over
                        # static `params.first_frame_url` / `params.last_frame_url` (`R-07`).
                        if slot_first_frame and not slot_first_frame.startswith("asset://"):
                            first_frame = slot_first_frame
                        elif safe_ff:
                            first_frame = safe_ff[0]
                        elif unslotted_edge_images:
                            first_frame = next(
                                (u for u in unslotted_edge_images if not u.startswith("asset://")),
                                None,
                            )
                        elif has_standalone_char_first_frame:
                            first_frame = non_asset_char_imgs[0]

                        manual_unslotted_images = [
                            u for u in slotted_ctx.manual_unslotted_edge_images if not u.startswith("asset://")
                        ]
                        if slot_last_frame and not slot_last_frame.startswith("asset://"):
                            last_frame = slot_last_frame
                        elif safe_lf:
                            last_frame = safe_lf[0]
                        elif is_first_last_mode:
                            if not slot_first_frame and not safe_ff and len(manual_unslotted_images) > 1:
                                last_frame = manual_unslotted_images[1]
                            elif (
                                (slot_first_frame or safe_ff)
                                and manual_unslotted_images
                                and manual_unslotted_images[0] != first_frame
                            ):
                                last_frame = manual_unslotted_images[0]

                        if first_frame is None and last_frame is None:
                            use_frame_roles = False

                    # Preserve natural deterministic edge order; NEVER inject stale `first_frame_url` in edit/extend!
                    char_entries_for_vid = (
                        character_ref_entries_seedance if is_seedance_provider else character_ref_entries_standard
                    )
                    merged_omni_img_entries = _dedup_labeled_urls(
                        [
                            *((u, lbl, None) for u, lbl in explicit_vref_img_pairs),
                            *((u, lbl, None) for lbl, u in slotted_ctx.edge_image_entries),
                            *char_entries_for_vid,
                        ]
                    )
                    if not is_seedance_provider:
                        merged_omni_img_entries = [
                            (u, nts, cns) for u, nts, cns in merged_omni_img_entries if not u.startswith("asset://")
                        ]
                        if (
                            ark_only_unusable_card_names
                            and not first_frame
                            and not last_frame
                            and not merged_omni_img_entries
                        ):
                            bad_ark_cards = "、".join(dict.fromkeys(ark_only_unusable_card_names))
                            raise ValueError(
                                f"角色卡「{bad_ark_cards}」仅绑定了火山方舟专属资产（asset://），"
                                "当前视频平台无法使用 asset://，"
                                "请先为角色卡补充画布参考图片或切换至火山方舟 Seedance 模型"
                            )

                    # Single-image I2V `@角色` / `reference` promotion on non-omni I2V models
                    # (`kling-v3`, `kling-4.5-preview`, `MiniMax-Hailuo-2.3*`, `wan2.2-s2v`)!
                    is_non_omni_single_i2v = (
                        video_plan.is_kling_v3_std
                        or video_plan.is_kling_45
                        or video_plan.is_minimax_hailuo_23
                        or video_plan.is_wan22_s2v
                    )
                    if video_plan.is_wan22_s2v or video_plan.is_minimax_hailuo_23:
                        last_frame = None
                    if is_non_omni_single_i2v and first_frame is None and merged_omni_img_entries:
                        promo_imgs = [
                            u
                            for u, _, _ in merged_omni_img_entries
                            if not u.startswith("asset://") and (not last_frame or u != last_frame)
                        ]
                        if promo_imgs:
                            first_frame = promo_imgs[0]
                            if (
                                last_frame is None
                                and not video_plan.is_wan22_s2v
                                and not video_plan.is_minimax_hailuo_23
                                and len(promo_imgs) > 1
                            ):
                                last_frame = promo_imgs[1]
                            use_frame_roles = True
                    if (video_plan.is_kling_v3_std or video_plan.is_kling_45) and last_frame and not first_frame:
                        raise ValueError(
                            "可灵 Kling 3.0 / 4.5 使用尾帧（last_frame）时必须同时绑定首帧画面（first_frame），"
                            "请补充首帧或改连至首帧槽位"
                        )

                    # Model-aware reference caps across all 4 platforms
                    final_img_entries = [] if use_frame_roles else merged_omni_img_entries[:max_vid_imgs]
                    final_vid_entries = [] if use_frame_roles else merged_vref_vid_entries[:max_vid_vids]
                    final_aud_entries = (
                        merged_vref_aud_entries[:max_vid_auds]
                        if (video_plan.is_wan22_s2v or not use_frame_roles)
                        else []
                    )

                    ref_images = [u for u, _, _ in final_img_entries]
                    ref_videos = [u for u, _, _ in final_vid_entries]
                    ref_audios = [u for u, _, _ in final_aud_entries]
                    if vid_prov_name == "minimax" and any(
                        str(au or "").strip().lower().startswith("data:") for au in ref_audios
                    ):
                        raise ValueError(_MINIMAX_LOCAL_AUDIO_ERROR)

                    # Wan 2.2 S2V preflight: MUST have 1 image + 1 audio, audio duration <= 20.0s!
                    if video_plan.is_wan22_s2v:
                        has_s2v_img = bool(first_frame or ref_images)
                        has_s2v_aud = bool(ref_audios)
                        if not has_s2v_img or not has_s2v_aud:
                            raise ValueError("万相 Wan 2.2 数字人口型需要同时连接 1 张人像图片与 1 段人声音频")
                        s2v_aud_meta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_audio_meta}
                        known_s2v_aud_dur = 0.0
                        for ra_u in ref_audios:
                            am_s2v = s2v_aud_meta_by_url.get(ra_u)
                            if am_s2v and am_s2v.get("duration") is not None:
                                ad_s2v = _safe_num(am_s2v.get("duration"), 0.0)
                                if ad_s2v > 3600.0:
                                    ad_s2v /= 1000.0
                                known_s2v_aud_dur = max(known_s2v_aud_dur, ad_s2v)
                        if known_s2v_aud_dur <= 0.0 and slotted_ctx.max_audio_drive_duration_sec > 0:
                            known_s2v_aud_dur = float(slotted_ctx.max_audio_drive_duration_sec)
                        if known_s2v_aud_dur > 20.2:
                            raise ValueError(
                                "万相 Wan 2.2 数字人口型单段驱动音频需 ≤ 20 秒，"
                                "请先用音频剪辑切分或改用 Wan 3.0 / HappyWan"
                            )

                    has_any_omni_refs = bool(ref_images or ref_videos or ref_audios)
                    if use_frame_roles:
                        omni_task_type = None
                    elif raw_mode in ("auto", "edit", "extend"):
                        omni_task_type = raw_mode
                    elif raw_mode == "reference":
                        omni_task_type = "reference" if has_any_omni_refs else None
                    elif slotted_ctx.has_slot_video_ref and ref_videos:
                        omni_task_type = "reference"
                    elif has_any_omni_refs and (
                        raw_mode in ("", "reference", "first_last") or slotted_ctx.has_slot_audio_drive
                    ):
                        omni_task_type = "reference"
                    else:
                        omni_task_type = None

                    if video_plan.is_wan22_s2v:
                        min_vid_dur, max_vid_dur = (1, 20)
                    elif video_plan.is_wan3_video:
                        min_vid_dur, max_vid_dur = (2, 30)
                    elif video_plan.is_happywan_provider:
                        min_vid_dur, max_vid_dur = (2, 45)
                    elif video_plan.is_minimax_h3:
                        min_vid_dur, max_vid_dur = (4, 15)
                    elif video_plan.is_minimax_hailuo_23:
                        min_vid_dur, max_vid_dur = (6, 10)
                    elif video_plan.is_kling_45:
                        min_vid_dur, max_vid_dur = (3, 45)
                    elif vid_prov_name == "kling":
                        min_vid_dur, max_vid_dur = (3, 15)
                    elif video_plan.is_seedance_2_0:
                        min_vid_dur, max_vid_dur = (4, 15)
                    else:
                        min_vid_dur, max_vid_dur = (4, 30)

                    has_explicit_duration = (
                        "duration" in params
                        and params.get("duration") is not None
                        and str(params.get("duration")).strip() != ""
                    )
                    if video_plan.is_wan22_s2v:
                        if slotted_ctx.max_audio_drive_duration_sec > 0:
                            duration_sec = max(
                                1,
                                min(20, int(math.ceil(slotted_ctx.max_audio_drive_duration_sec))),
                            )
                        else:
                            duration_sec = 5
                    elif (
                        not has_explicit_duration
                        and not use_frame_roles
                        and slotted_ctx.max_audio_drive_duration_sec > 0
                    ):
                        duration_sec = max(
                            min_vid_dur,
                            min(max_vid_dur, int(math.ceil(slotted_ctx.max_audio_drive_duration_sec))),
                        )
                    else:
                        raw_dur_val = params.get("duration")
                        raw_dur_str = str(raw_dur_val if raw_dur_val is not None else "5").strip().lower()
                        is_auto_dur_req = raw_dur_str in ("-1", "-1s", "auto", "adaptive") or (
                            isinstance(raw_dur_val, (int, float))
                            and not isinstance(raw_dur_val, bool)
                            and int(raw_dur_val) == -1
                        )
                        if is_auto_dur_req:
                            duration_sec = -1 if is_seedance_provider else 5
                        else:
                            dur_m = re.search(r"-?\d+", raw_dur_str)
                            parsed_d = int(dur_m.group(0)) if dur_m else 5
                            if parsed_d == -1:
                                duration_sec = -1 if is_seedance_provider else 5
                            else:
                                duration_sec = max(min_vid_dur, min(max_vid_dur, parsed_d))
                    if video_plan.is_minimax_hailuo_23:
                        if video_plan.resolution.lower() == "1080p":
                            duration_sec = 6
                        else:
                            duration_sec = 10 if duration_sec >= 8 else 6

                    gen_audio = _coerce_bool(
                        params.get("generate_audio")
                        if params.get("generate_audio") is not None
                        else params.get("with_audio"),
                        default=True,
                    )
                    want_last_frame = _coerce_bool(params.get("return_last_frame"), True)
                    is_pure_t2v = not (first_frame or last_frame or ref_images or ref_videos or ref_audios)
                    enable_web_search = bool(
                        is_seedance_provider and is_pure_t2v and _coerce_bool(params.get("web_search"), False)
                    )

                    video_extra_params = {}
                    if vid_prov_name == "dashscope":
                        if coerced_vid_seed is not None:
                            video_extra_params["seed"] = coerced_vid_seed
                        for ds_vid_k in ("prompt_extend", "negative_prompt", "shot_type"):
                            if params.get(ds_vid_k) is not None:
                                video_extra_params[ds_vid_k] = params[ds_vid_k]
                    elif vid_prov_name == "minimax":
                        for mm_vid_k in ("prompt_optimizer", "fast_pretreatment"):
                            if params.get(mm_vid_k) is not None:
                                video_extra_params[mm_vid_k] = params[mm_vid_k]
                    elif vid_prov_name == "kling":
                        if params.get("kling_mode") is not None:
                            video_extra_params["kling_mode"] = params["kling_mode"]
                        raw_kmode = str(params.get("mode") or "").strip().lower()
                        if raw_kmode in ("std", "pro"):
                            video_extra_params["mode"] = raw_kmode
                        for kl_vid_k in (
                            "sound",
                            "negative_prompt",
                            "cfg_scale",
                            "camera_control",
                        ):
                            if params.get(kl_vid_k) is not None:
                                video_extra_params[kl_vid_k] = params[kl_vid_k]
                    else:
                        # Strip legacy/unsupported params (`camera_fixed`, `seed`, `frames`, `prompt_extend`,
                        # non-"default" `service_tier`) from Volcengine Seedance requests.
                        raw_stier = str(params.get("service_tier") or "").strip().lower()
                        if raw_stier == "default":
                            video_extra_params["service_tier"] = "default"

                    _enforce_inline_payload_budget(
                        [first_frame, last_frame, *ref_images, *ref_videos, *ref_audios],
                        limit_bytes=MAX_TOTAL_INLINE_BYTES_SEEDANCE,
                    )

                    # Wan 3.0 reference video duration sum preflight (`sum <= 15s` and `sum + out_dur <= 30s`)
                    if video_plan.is_wan3_video and ref_videos:
                        wan3_vmeta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_video_meta}
                        total_wan3_ref_vid_dur = 0.0
                        for rv_u in ref_videos:
                            vm_w3 = wan3_vmeta_by_url.get(rv_u)
                            if not vm_w3 or vm_w3.get("duration") is None:
                                continue
                            vd_w3 = _safe_num(vm_w3.get("duration"), 0.0)
                            if vd_w3 > 3600.0:
                                vd_w3 /= 1000.0
                            if vd_w3 > 0.0:
                                total_wan3_ref_vid_dur += vd_w3
                        if total_wan3_ref_vid_dur > 15.05:
                            raise ValueError(
                                f"万相 Wan 3.0 参考视频累计时长（{total_wan3_ref_vid_dur:.1f}s）超出 15 秒上限，"
                                "请裁剪或减少参考视频后重试"
                            )
                        if total_wan3_ref_vid_dur > 0.0 and (total_wan3_ref_vid_dur + max(2, duration_sec)) > 30.05:
                            raise ValueError(
                                f"万相 Wan 3.0 参考视频累计时长（{total_wan3_ref_vid_dur:.1f}s）与输出时长"
                                f"（{duration_sec}s）之和超出 30 秒上限，请缩短生成时长或裁剪参考视频"
                            )

                    # Seedance preflight duration validation for known upstream video/audio durations
                    if is_seedance_provider and not use_frame_roles:
                        max_ref_dur_cap = 15.0 if video_plan.is_seedance_2_0 else 30.0
                        vid_meta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_video_meta}
                        aud_meta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_audio_meta}
                        total_ref_vid_dur = 0.0
                        for rv_u in ref_videos:
                            vm = vid_meta_by_url.get(rv_u)
                            if not vm or vm.get("duration") is None:
                                continue
                            vd = _safe_num(vm.get("duration"), 0.0)
                            if vd > 3600.0:
                                vd /= 1000.0
                            if vd > 0.0:
                                if raw_mode == "edit" and not video_plan.is_seedance_2_0 and vd < 4.0:
                                    raise ValueError(
                                        f"Seedance 2.5 视频编辑模式要求参考视频时长不少于 4 秒"
                                        f"（当前「{vm.get('title') or '参考视频'}」为 {vd:.1f}s），"
                                        "请更换视频或改用参考生成模式"
                                    )
                                total_ref_vid_dur += vd
                        if total_ref_vid_dur > max_ref_dur_cap + 0.05:
                            raise ValueError(
                                f"Seedance 参考视频累计时长（{total_ref_vid_dur:.1f}s）超出模型上限"
                                f"（{int(max_ref_dur_cap)}s），请裁剪或减少参考视频后重试"
                            )
                        total_ref_aud_dur = 0.0
                        for ra_u in ref_audios:
                            am = aud_meta_by_url.get(ra_u)
                            if not am or am.get("duration") is None:
                                continue
                            ad = _safe_num(am.get("duration"), 0.0)
                            if ad > 3600.0:
                                ad /= 1000.0
                            if ad > 0.0:
                                total_ref_aud_dur += ad
                        if total_ref_aud_dur > max_ref_dur_cap + 0.05:
                            raise ValueError(
                                f"Seedance 参考音频累计时长（{total_ref_aud_dur:.1f}s）超出模型上限"
                                f"（{int(max_ref_dur_cap)}s），请裁剪或减少参考音频后重试"
                            )

                    # Cross-Vendor Video Prompt Dialect Compiler:
                    # - Volcengine Seedance: `@图片1` / `@视频1` / `@音频1`
                    # - Kling 3.0 Omni: `角色（<<<image_N>>>）` / `<<<image_N>>>` / `<<<video_N>>>`
                    # - Bailian Wan 3.0 & HappyWan: `图N` / `视频N` / `音频N` (without `@`)
                    # - Non-omni I2V & MiniMax-H3: clean character name + brief visual anchor (no `@图片1`)
                    raw_vid_prompt = prompt or ""
                    if not is_seedance_provider and raw_vid_prompt:
                        raw_vid_prompt = _SEEDANCE_CONTROL_BOILERPLATE_RE.sub("", raw_vid_prompt).strip()

                    is_dashscope_omni_dialect = (
                        vid_prov_name == "dashscope" and not video_plan.is_wan22_s2v and not use_frame_roles
                    )
                    is_kling_omni_dialect = video_plan.is_kling_omni and not use_frame_roles

                    def _fmt_vid_img_tag(idx_n: int) -> str:
                        if is_kling_omni_dialect:
                            return f"<<<image_{idx_n}>>>"
                        if is_dashscope_omni_dialect:
                            return f"图{idx_n}"
                        return f"@图片{idx_n}"

                    def _fmt_vid_vid_tag(idx_n: int) -> str:
                        if is_kling_omni_dialect:
                            return f"<<<video_{idx_n}>>>"
                        if is_dashscope_omni_dialect:
                            return f"视频{idx_n}"
                        return f"@视频{idx_n}"

                    def _fmt_vid_aud_tag(idx_n: int) -> str:
                        if is_dashscope_omni_dialect:
                            return f"音频{idx_n}"
                        return f"@音频{idx_n}"

                    char_first_img_idx: dict[str, int] = {}
                    vid_token_map: dict[str, str] = {}
                    vid_char_tokens: set[str] = set()
                    seen_vid_keys_low: set[str] = set()
                    for idx_i, (_u, ntitles, cnames) in enumerate(final_img_entries, start=1):
                        img_tag_i = _fmt_vid_img_tag(idx_i)
                        for nt in ntitles:
                            nt_low = nt.lower()
                            if nt_low not in seen_vid_keys_low:
                                seen_vid_keys_low.add(nt_low)
                                vid_token_map[nt] = img_tag_i
                        for cn in cnames:
                            cn_low = cn.lower()
                            char_first_img_idx.setdefault(cn_low, idx_i)
                            vid_char_tokens.add(cn)
                            if cn_low not in seen_vid_keys_low:
                                seen_vid_keys_low.add(cn_low)
                                vid_token_map[cn] = img_tag_i
                    for idx_v, (_u, ntitles, _cnames) in enumerate(final_vid_entries, start=1):
                        vid_tag_v = _fmt_vid_vid_tag(idx_v)
                        for nt in ntitles:
                            nt_low = nt.lower()
                            if nt_low not in seen_vid_keys_low:
                                seen_vid_keys_low.add(nt_low)
                                vid_token_map[nt] = vid_tag_v
                    if not is_kling_omni_dialect:
                        for idx_a, (_u, ntitles, _cnames) in enumerate(final_aud_entries, start=1):
                            aud_tag_a = _fmt_vid_aud_tag(idx_a)
                            for nt in ntitles:
                                nt_low = nt.lower()
                                if nt_low not in seen_vid_keys_low:
                                    seen_vid_keys_low.add(nt_low)
                                    vid_token_map[nt] = aud_tag_a
                    # Register bound card aliases after primary names & node titles so primary names win
                    for idx_i, (_u, _ntitles, cnames) in enumerate(final_img_entries, start=1):
                        img_tag_i = _fmt_vid_img_tag(idx_i)
                        for cn in cnames:
                            for al in char_aliases_by_name_low.get(cn.lower(), ()):
                                al_low = al.lower()
                                if al_low not in seen_vid_keys_low:
                                    seen_vid_keys_low.add(al_low)
                                    vid_token_map[al] = img_tag_i
                                    vid_char_tokens.add(al)

                    preserve_vid_tokens = [
                        *slotted_ctx.upstream_node_titles,
                        *(str(c.get("name") or "").strip() for c in all_cards if isinstance(c, dict)),
                        *(al for c in all_cards if isinstance(c, dict) for al in _extract_card_clean_aliases(c)),
                    ]
                    if (
                        is_seedance_provider or is_kling_omni_dialect or is_dashscope_omni_dialect
                    ) and not use_frame_roles:
                        vid_prompt_body = (
                            _substitute_at_tokens_in_place(
                                raw_vid_prompt,
                                vid_token_map,
                                preserve_tokens=preserve_vid_tokens,
                                skip_quotes=True,
                                character_tokens=vid_char_tokens,
                                prevent_numeric_adhesion=not is_kling_omni_dialect,
                            )
                            if vid_token_map
                            else raw_vid_prompt
                        )
                        if is_kling_omni_dialect and vid_prompt_body:
                            n_ref_imgs_kl = len(ref_images)
                            n_ref_vids_kl = len(ref_videos)

                            def _repl_kling_img(m: re.Match[str]) -> str:
                                idx_val = int(m.group(1) or m.group(2) or m.group(3) or "0")
                                return f"<<<image_{idx_val}>>>" if 1 <= idx_val <= n_ref_imgs_kl else ""

                            def _repl_kling_vid(m: re.Match[str]) -> str:
                                idx_val = int(m.group(1) or m.group(2) or m.group(3) or "0")
                                return f"<<<video_{idx_val}>>>" if 1 <= idx_val <= n_ref_vids_kl else ""

                            vid_prompt_body = _sub_outside_quotes(r"@音频\s*\d+", "", vid_prompt_body)
                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<image_(\d+)>>>|@?图片\s*(\d+)|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和]))图\s*(\d+)",
                                _repl_kling_img,
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<video_(\d+)>>>|@视频\s*(\d+)|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和]))视频\s*(\d+)",
                                _repl_kling_vid,
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
                            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
                        elif is_dashscope_omni_dialect and vid_prompt_body:
                            n_ref_imgs_ds = len(ref_images)
                            n_ref_vids_ds = len(ref_videos)
                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<image_(\d+)>>>",
                                lambda m: f"图{int(m.group(1))}" if 1 <= int(m.group(1)) <= n_ref_imgs_ds else "",
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<video_(\d+)>>>",
                                lambda m: f"视频{int(m.group(1))}" if 1 <= int(m.group(1)) <= n_ref_vids_ds else "",
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(r"@图片\s*(\d+)", r"图\1", vid_prompt_body)
                            vid_prompt_body = _sub_outside_quotes(r"@视频\s*(\d+)", r"视频\1", vid_prompt_body)
                            vid_prompt_body = _sub_outside_quotes(r"@音频\s*(\d+)", r"音频\1", vid_prompt_body)
                            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
                            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
                        elif is_seedance_provider and vid_prompt_body and "<<<" in vid_prompt_body:
                            n_ref_imgs_sd = len(ref_images)
                            n_ref_vids_sd = len(ref_videos)

                            def _repl_sd_img(m: re.Match[str]) -> str:
                                idx_n = int(m.group(1))
                                if not (1 <= idx_n <= n_ref_imgs_sd):
                                    return ""
                                nxt = m.string[m.end() : m.end() + 1]
                                return (
                                    f"@图片{idx_n} " if (nxt and nxt.isascii() and nxt.isdigit()) else f"@图片{idx_n}"
                                )

                            def _repl_sd_vid(m: re.Match[str]) -> str:
                                idx_n = int(m.group(1))
                                if not (1 <= idx_n <= n_ref_vids_sd):
                                    return ""
                                nxt = m.string[m.end() : m.end() + 1]
                                return (
                                    f"@视频{idx_n} " if (nxt and nxt.isascii() and nxt.isdigit()) else f"@视频{idx_n}"
                                )

                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<image_(\d+)>>>",
                                _repl_sd_img,
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<video_(\d+)>>>",
                                _repl_sd_vid,
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
                            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
                    elif not is_seedance_provider and raw_vid_prompt:
                        # Non-Seedance I2V & MiniMax-H3: rewrite `@角色` -> clean name (no `@图片1` or `<<<image_1>>>`)
                        clean_name_map: dict[str, str] = {}
                        for mc in matched_cards or ():
                            if not isinstance(mc, dict):
                                continue
                            cn_clean = str(mc.get("name") or "").strip().lstrip("@").strip()
                            if cn_clean:
                                clean_name_map[cn_clean] = cn_clean
                                for al in _extract_card_clean_aliases(mc):
                                    clean_name_map.setdefault(al, cn_clean)
                        for nt_up in slotted_ctx.upstream_node_titles:
                            nt_c = str(nt_up or "").strip().lstrip("@").strip()
                            if nt_c:
                                clean_name_map.setdefault(nt_c, nt_c)
                        vid_prompt_body = (
                            _substitute_at_tokens_in_place(
                                raw_vid_prompt,
                                clean_name_map,
                                preserve_tokens=preserve_vid_tokens,
                                skip_quotes=True,
                            )
                            if clean_name_map
                            else raw_vid_prompt
                        )
                        vid_prompt_body = _sub_outside_quotes(
                            r"[（(]\s*(?:参考|见)?\s*(?:@?(?:图片?|视频|音频)\s*\d+|<<<(?:image|video)_\d+>>>)\s*[）)]",
                            "",
                            vid_prompt_body,
                        )
                        vid_prompt_body = _sub_outside_quotes(
                            r"<<<(?:image|video)_\d+>>>"
                            r"|@(?:图片?|视频|音频)\s*\d+"
                            r"|(?:图片|视频|音频)\s*\d+(?![0-9pPkK]|fps)"
                            r"|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和在从按照像把将由对跟向]))图\s*\d+(?![0-9a-zA-Z])",
                            "",
                            vid_prompt_body,
                        )
                        vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
                        vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
                    else:
                        clean_name_map_c: dict[str, str] = {}
                        if raw_vid_prompt:
                            for mc in matched_cards or ():
                                if not isinstance(mc, dict):
                                    continue
                                cn_clean = str(mc.get("name") or "").strip().lstrip("@").strip()
                                if cn_clean:
                                    clean_name_map_c[cn_clean] = cn_clean
                                    for al in _extract_card_clean_aliases(mc):
                                        clean_name_map_c.setdefault(al, cn_clean)
                            for nt_up in slotted_ctx.upstream_node_titles:
                                nt_c = str(nt_up or "").strip().lstrip("@").strip()
                                if nt_c:
                                    clean_name_map_c.setdefault(nt_c, nt_c)
                        vid_prompt_body = (
                            _substitute_at_tokens_in_place(
                                raw_vid_prompt,
                                clean_name_map_c,
                                preserve_tokens=preserve_vid_tokens,
                                skip_quotes=True,
                            )
                            if (raw_vid_prompt and clean_name_map_c)
                            else raw_vid_prompt
                        )
                        if vid_prompt_body:
                            vid_prompt_body = _sub_outside_quotes(
                                r"[（(]\s*(?:参考|见)?\s*<<<(?:image|video)_\d+>>>\s*[）)]",
                                "",
                                vid_prompt_body,
                            )
                            vid_prompt_body = _sub_outside_quotes(
                                r"<<<(?:image|video)_\d+>>>",
                                "",
                                vid_prompt_body,
                            )
                            if not ref_images:
                                vid_prompt_body = _sub_outside_quotes(
                                    r"[（(]\s*(?:参考|见)?\s*@?图片?\s*\d+\s*[）)]",
                                    "",
                                    vid_prompt_body,
                                )
                                vid_prompt_body = _sub_outside_quotes(
                                    r"@图片?\s*\d+|图片\s*\d+(?![0-9pPkK]|fps)"
                                    r"|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和在从按照像把将由对跟向]))图\s*\d+(?![0-9a-zA-Z])",
                                    "",
                                    vid_prompt_body,
                                )
                            if not ref_videos:
                                vid_prompt_body = _sub_outside_quotes(
                                    r"[（(]\s*(?:参考|见)?\s*@?视频\s*\d+\s*[）)]",
                                    "",
                                    vid_prompt_body,
                                )
                                vid_prompt_body = _sub_outside_quotes(
                                    r"@视频\s*\d+|视频\s*\d+(?![0-9pPkK]|fps)",
                                    "",
                                    vid_prompt_body,
                                )
                            if not ref_audios:
                                vid_prompt_body = _sub_outside_quotes(
                                    r"[（(]\s*(?:参考|见)?\s*@?音频\s*\d+\s*[）)]",
                                    "",
                                    vid_prompt_body,
                                )
                                vid_prompt_body = _sub_outside_quotes(
                                    r"@音频\s*\d+",
                                    "",
                                    vid_prompt_body,
                                )
                            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
                            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()

                    is_video_edit_or_extend = raw_mode in ("edit", "extend")
                    suppress_extra_vid_anchors = video_plan.is_wan22_s2v and not vid_prompt_body.strip()
                    anchor_specs_vid: list[tuple[str, str, str, str]] = []
                    if matched_cards and not suppress_extra_vid_anchors:
                        allow_seedance_img_hint = (
                            is_seedance_provider and not use_frame_roles and not is_video_edit_or_extend
                        )
                        for mc in matched_cards:
                            cname = str(mc.get("name") or "").strip().lstrip("@").strip()
                            cdesc = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("description") or "").strip()).strip()
                            cneg = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("negative_prompt") or "").strip()).strip()
                            if not cname or not (cdesc or cneg):
                                continue
                            c_idx = char_first_img_idx.get(cname.lower())
                            if allow_seedance_img_hint and c_idx is not None:
                                already_explicit_img_ref = bool(
                                    re.search(
                                        rf"@?图片\s*{c_idx}(?!\d)|<<<image_{c_idx}>>>",
                                        raw_vid_prompt,
                                        re.IGNORECASE,
                                    )
                                )
                                head = (
                                    f"角色设定锚点 · {cname}"
                                    if already_explicit_img_ref
                                    else f"角色设定锚点 · {cname}，见@图片{c_idx}"
                                )
                            elif is_kling_omni_dialect and c_idx is not None:
                                head = (
                                    f"角色设定锚点 · {cname}"
                                    if f"<<<image_{c_idx}>>>" in vid_prompt_body
                                    else f"角色设定锚点 · {cname}（<<<image_{c_idx}>>>）"
                                )
                            elif is_dashscope_omni_dialect and c_idx is not None:
                                head = (
                                    f"角色设定锚点 · {cname}"
                                    if re.search(rf"图\s*{c_idx}(?!\d)", vid_prompt_body)
                                    else f"角色设定锚点 · {cname}（见图{c_idx}）"
                                )
                            else:
                                head = f"角色设定锚点 · {cname}"
                            anchor_specs_vid.append((head, cdesc, "", cneg))

                    _is_seedance_25_26 = is_seedance_provider and any(
                        tok in (model_id or "").lower() for tok in ("2-5", "2.5", "2-6", "2.6")
                    )
                    _vid_allow_bible = bool(
                        production_bible
                        and not _coerce_bool(params.get("ignore_production_bible"), False)
                        and not is_video_edit_or_extend
                        and not suppress_extra_vid_anchors
                    )
                    _vid_base_master_lock = bool(
                        first_frame or last_frame or ref_videos or (slotted_ctx.has_slot_audio_drive and ref_images)
                    )
                    _vid_uploaded_ref_lock = False
                    if _vid_allow_bible and not _vid_base_master_lock and ref_images:
                        uploaded_prov_by_url: dict[str, bool] = {}
                        for m_up in slotted_ctx.upstream_image_meta:
                            is_up_m = bool(m_up.get("is_uploaded"))
                            for uk_m in (m_up.get("url"), m_up.get("raw_url")):
                                uk_s = str(uk_m or "").strip()
                                if uk_s:
                                    uploaded_prov_by_url[uk_s] = is_up_m

                        need_canvas_prov_scan = any(u not in uploaded_prov_by_url for u in ref_images) or bool(
                            matched_cards
                        )
                        canvas_media_nodes_v: list[CanvasNode] = []
                        if need_canvas_prov_scan:
                            canvas_media_nodes_v = list(
                                (
                                    await db.scalars(
                                        select(CanvasNode).where(
                                            CanvasNode.canvas_id == canvas_id,
                                            CanvasNode.node_type.in_(("image", "video")),
                                        )
                                    )
                                ).all()
                            )
                            await release_readonly_tx(db)

                        canvas_media_by_id_v = {cn.id: cn for cn in canvas_media_nodes_v}
                        canvas_uploaded_by_url: dict[str, bool] = {}
                        canvas_uploaded_by_obj_key: dict[str, bool] = {}
                        canvas_uploaded_by_title_low: dict[str, bool] = {}
                        for cn_v in canvas_media_nodes_v:
                            cn_is_up = _is_uploaded_media_node(cn_v)
                            cn_out = dict(cn_v.output or {})
                            cn_title_s = str(cn_v.title or "").strip().lstrip("@").strip()
                            if cn_title_s:
                                canvas_uploaded_by_title_low.setdefault(cn_title_s.lower(), cn_is_up)
                            for out_uk in ("url", "last_frame_url", "thumbnail_url"):
                                raw_cu = str(cn_out.get(out_uk) or "").strip()
                                if not raw_cu:
                                    continue
                                canvas_uploaded_by_url[raw_cu] = cn_is_up
                                uploaded_prov_by_url.setdefault(raw_cu, cn_is_up)
                                obj_k = extract_storage_object_key(raw_cu, storage=storage)
                                if obj_k:
                                    canvas_uploaded_by_obj_key[obj_k] = cn_is_up

                        def _raw_token_is_uploaded(raw_tok_v: Any) -> bool | None:
                            ts = str(raw_tok_v or "").strip()
                            if not ts:
                                return None
                            if ts in uploaded_prov_by_url:
                                return uploaded_prov_by_url[ts]
                            if ts in canvas_uploaded_by_url:
                                return canvas_uploaded_by_url[ts]
                            obj_kv = extract_storage_object_key(ts, storage=storage)
                            if obj_kv and obj_kv in canvas_uploaded_by_obj_key:
                                return canvas_uploaded_by_obj_key[obj_kv]
                            clean_ts = ts.lstrip("@").strip("[]「」【】").strip()
                            if clean_ts in canvas_media_by_id_v:
                                return _is_uploaded_media_node(canvas_media_by_id_v[clean_ts])
                            if clean_ts.lower() in canvas_uploaded_by_title_low:
                                return canvas_uploaded_by_title_low[clean_ts.lower()]
                            return None

                        if raw_vref_imgs_list and explicit_vref_img_pairs:
                            if len(raw_vref_imgs_list) == len(explicit_vref_img_pairs):
                                for r_tok_v, (enc_v, lbl_v) in zip(
                                    raw_vref_imgs_list, explicit_vref_img_pairs, strict=True
                                ):
                                    if enc_v not in uploaded_prov_by_url:
                                        det_up = _raw_token_is_uploaded(r_tok_v)
                                        if det_up is None and lbl_v:
                                            det_up = _raw_token_is_uploaded(lbl_v)
                                        if det_up is not None:
                                            uploaded_prov_by_url[enc_v] = det_up
                            else:
                                for r_tok_v in raw_vref_imgs_list:
                                    det_up = _raw_token_is_uploaded(r_tok_v)
                                    if det_up is None:
                                        continue
                                    res_one = await _resolve_ref_tokens_to_provider_urls(
                                        [r_tok_v],
                                        db=db,
                                        canvas_id=canvas_id,
                                        context_node=node,
                                        storage=storage,
                                        requester_user_id=owner_user_id,
                                        allow_ark_asset=is_seedance_provider,
                                        allow_tos_uri=False,
                                    )
                                    await release_readonly_tx(db)
                                    if res_one:
                                        uploaded_prov_by_url.setdefault(res_one[0], det_up)

                        has_non_uploaded_visual_char_card = False
                        char_entries_active = (
                            character_ref_entries_seedance if is_seedance_provider else character_ref_entries_standard
                        )
                        card_status_by_name_low: dict[str, bool] = {}
                        for mc_v in matched_cards or ():
                            if not isinstance(mc_v, dict):
                                continue
                            mc_name_low = str(mc_v.get("name") or "").strip().lstrip("@").strip().lower()
                            mc_sids = [
                                str(s or "").strip()
                                for s in list(mc_v.get("source_node_ids") or [])
                                if str(s or "").strip()
                            ]
                            mc_rurls = [
                                str(u or "").strip()
                                for u in list(mc_v.get("reference_image_urls") or [])
                                if str(u or "").strip()
                            ]
                            mc_ark = normalize_ark_asset_id(mc_v.get("ark_asset_id"))
                            has_visual_anchor = bool(
                                mc_sids
                                or [
                                    u
                                    for u in mc_rurls
                                    if is_seedance_provider or not u.startswith(("asset://", "asset-"))
                                ]
                                or (is_seedance_provider and mc_ark)
                            )
                            if not has_visual_anchor:
                                continue
                            src_flags: list[bool] = []
                            for sid_v in mc_sids:
                                snd_v = canvas_media_by_id_v.get(sid_v)
                                if snd_v is not None:
                                    src_flags.append(_is_uploaded_media_node(snd_v))
                            for ru_v in mc_rurls:
                                det_ru = _raw_token_is_uploaded(ru_v)
                                if det_ru is not None:
                                    src_flags.append(det_ru)
                            card_is_uploaded = (
                                bool(src_flags)
                                and all(src_flags)
                                and not (is_seedance_provider and mc_ark and not src_flags)
                            )
                            if mc_name_low:
                                card_status_by_name_low[mc_name_low] = card_is_uploaded
                            if not card_is_uploaded:
                                has_non_uploaded_visual_char_card = True

                        for cu_v, _cnt_v, cc_name_v in char_entries_active:
                            cc_low = str(cc_name_v or "").strip().lstrip("@").strip().lower()
                            if cc_low and cc_low in card_status_by_name_low:
                                uploaded_prov_by_url.setdefault(cu_v, card_status_by_name_low[cc_low])

                        active_ref_uploaded_flags = [bool(uploaded_prov_by_url.get(u, False)) for u in ref_images]
                        _vid_uploaded_ref_lock = bool(
                            any(active_ref_uploaded_flags)
                            and (
                                all(active_ref_uploaded_flags)
                                or (active_ref_uploaded_flags[0] and not has_non_uploaded_visual_char_card)
                            )
                        )

                    _vid_has_master_visual_lock = bool(_vid_base_master_lock or _vid_uploaded_ref_lock)
                    vid_bible_style = (
                        str(production_bible.get("visual_style") or "").strip()
                        if (_vid_allow_bible and not _vid_has_master_visual_lock)
                        else ""
                    )
                    vid_bible_neg = (
                        str(production_bible.get("negative_constraints") or "").strip()
                        if (_vid_allow_bible and not _is_seedance_25_26)
                        else ""
                    )
                    effective_prompt = _assemble_budgeted_media_prompt(
                        body=vid_prompt_body,
                        max_chars=_video_vendor_prompt_max_chars(vid_prov_name, model_id),
                        upstream_context=(
                            capped_upstream_text
                            if (
                                inject_upstream_text
                                and capped_upstream_text
                                and not is_video_edit_or_extend
                                and not suppress_extra_vid_anchors
                            )
                            else ""
                        ),
                        anchor_specs=anchor_specs_vid,
                        bible_style=vid_bible_style,
                        bible_neg=vid_bible_neg,
                    )

                vid_req_kwargs: dict[str, Any] = {
                    "model_id": model_id,
                    "prompt": effective_prompt,
                    "first_frame_url": first_frame,
                    "last_frame_url": last_frame,
                    "reference_image_urls": ref_images,
                    "reference_video_urls": ref_videos,
                    "reference_audio_urls": ref_audios,
                    "ratio": ratio,
                    "duration_seconds": duration_sec,
                    "resolution": video_plan.resolution,
                    "output_format": video_plan.output_format,
                    "omni_reference_task_type": omni_task_type,
                    "generate_audio": gen_audio,
                    "return_last_frame": want_last_frame,
                    "draft": video_plan.draft,
                    "watermark": watermark,
                    "params": video_extra_params,
                }
                _vreq_fields = getattr(VideoGenerationRequest, "__dataclass_fields__", {})
                if "draft_task_id" in _vreq_fields:
                    vid_req_kwargs["draft_task_id"] = draft_task_id_param
                elif draft_task_id_param:
                    video_extra_params["draft_task_id"] = draft_task_id_param
                if "web_search" in _vreq_fields:
                    vid_req_kwargs["web_search"] = enable_web_search
                elif enable_web_search:
                    video_extra_params["web_search"] = True

                if draft_task_id_param:
                    vid_action = "video_draft_upscale"
                elif video_plan.draft:
                    vid_action = "video_draft"
                elif omni_task_type in ("edit", "extend", "reference"):
                    vid_action = f"video_{omni_task_type}"
                elif first_frame or last_frame:
                    vid_action = "video_i2v"
                else:
                    vid_action = "video_t2v"
                vid_audit_kwargs: dict[str, Any] = {
                    "category": "video",
                    "provider": getattr(provider, "provider_name", None),
                    "model_id": model_id,
                    "action": vid_action,
                    "input_summary": prompt or (f"样片升清({video_plan.resolution})" if draft_task_id_param else ""),
                    "input_payload": {
                        "prompt": effective_prompt,
                        "refs": {
                            "first_frame": first_frame,
                            "last_frame": last_frame,
                            "images": ref_images,
                            "videos": ref_videos,
                            "audios": ref_audios,
                        },
                        "draft_task_id": draft_task_id_param,
                    },
                    "params": {
                        "ratio": ratio,
                        "duration": duration_sec,
                        "resolution": video_plan.resolution,
                        "output_format": video_plan.output_format,
                        "omni_reference_task_type": omni_task_type,
                        "generate_audio": gen_audio,
                        "draft": video_plan.draft,
                        "web_search": enable_web_search,
                        "watermark": watermark,
                        "video_input": bool(ref_videos),
                        **video_extra_params,
                    },
                    "parent_vendor_task_id": draft_task_id_param,
                }
                await _abort_if_stopped_before_vendor_call(allow_graceful_resume=bool(resume_provider_task_id))
                if resume_provider_task_id:
                    vid_audit = await resume_audit_by_vendor_task(
                        vendor_task_id=resume_provider_task_id,
                        **vid_audit_kwargs,
                    )
                else:
                    vid_audit = await begin_audit(**vid_audit_kwargs)
                active_audit_handle = vid_audit

                async def _audited_on_task_created(ptid: str) -> None:
                    nonlocal vendor_dispatched
                    vendor_dispatched = True
                    await vid_audit.attach_vendor_ids(vendor_task_id=ptid)
                    if on_provider_task_created is not None:
                        await on_provider_task_created(ptid)

                gen_vid_kwargs: dict[str, Any] = {"on_progress": _report_progress}
                generated_provider_name = getattr(provider, "provider_name", None)
                supports_on_task_created = False
                try:
                    gv_params = inspect.signature(provider.generate_video).parameters
                    gv_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in gv_params.values())
                    if gv_var_kw or "cancel_check" in gv_params:
                        gen_vid_kwargs["cancel_check"] = _is_execution_cancelled
                    supports_on_task_created = bool(gv_var_kw or "on_task_created" in gv_params)
                    if supports_on_task_created:
                        gen_vid_kwargs["on_task_created"] = _audited_on_task_created
                    # **kwargs alone may silently ignore the ID and create another paid task.
                    if "resume_task_id" in gv_params and resume_provider_task_id:
                        gen_vid_kwargs["resume_task_id"] = resume_provider_task_id
                except (TypeError, ValueError):
                    pass

                if resume_provider_task_id and "resume_task_id" not in gen_vid_kwargs:
                    raise ValueError("当前视频提供方无法继续查询原任务，为避免重复生成已停止")
                vendor_dispatched = bool(resume_provider_task_id) or not supports_on_task_created
                await release_readonly_tx(db)
                try:
                    with vid_audit.bind(), generation_attempt.dispatch():
                        res = await provider.generate_video(
                            VideoGenerationRequest(**vid_req_kwargs),
                            **gen_vid_kwargs,
                        )
                    vendor_dispatched = True
                except BaseException as exc:
                    is_cancel = isinstance(exc, (ExecutionCancelledError, asyncio.CancelledError))
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await vid_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            error=exc,
                            parent_vendor_task_id=draft_task_id_param,
                        )
                    raise
                vid_meta = dict(res.metadata or {})
                vid_usage_pre = vid_meta.get("usage") if isinstance(vid_meta.get("usage"), dict) else None
                vid_req_id = getattr(res, "vendor_request_id", None) or vid_meta.get("request_id")
                vid_vtid_pre = (
                    getattr(res, "vendor_task_id", None)
                    or vid_meta.get("vendor_task_id")
                    or vid_meta.get("task_id")
                    or vid_meta.get("id")
                )
                vid_vtid = vid_vtid_pre
                vid_dur_for_audit: float | None = None
                for raw_d_pre in (
                    (vid_usage_pre or {}).get("output_video_duration"),
                    vid_meta.get("duration"),
                    (vid_usage_pre or {}).get("video_duration"),
                    (vid_usage_pre or {}).get("duration"),
                    duration_sec if duration_sec > 0 else None,
                ):
                    if raw_d_pre is not None and not isinstance(raw_d_pre, bool):
                        try:
                            fv_pre = float(raw_d_pre)
                            if math.isfinite(fv_pre) and fv_pre > 0:
                                vid_dur_for_audit = fv_pre
                                break
                        except (TypeError, ValueError):
                            pass
                try:
                    with contextlib.ExitStack() as vid_mirror_stack:
                        shared_local_video_path: Path | None = None
                        if (
                            res.media_url
                            and not str(res.media_url).startswith("data:")
                            and not res.media_bytes
                            and not callable(getattr(storage, "_resolve_safe_path", None))
                            and not vid_meta.get("last_frame_url")
                        ):
                            shared_td = vid_mirror_stack.enter_context(
                                tempfile.TemporaryDirectory(prefix="lumen_vid_mirror_", ignore_cleanup_errors=True)
                            )
                            shared_local_video_path = Path(shared_td) / "mirrored_video.mp4"

                        result_entry = await _call_persist_media_result(
                            db,
                            node,
                            storage,
                            res.media_url,
                            res.media_bytes,
                            res.mime_type,
                            owner_user_id=owner_user_id,
                            prompt=prompt,
                            max_mirror_bytes=MAX_VIDEO_MIRROR_BYTES,
                            pending_assets=pending_assets,
                            local_copy_path=shared_local_video_path,
                        )
                        lf_vendor_url = vid_meta.get("last_frame_url")
                        if isinstance(lf_vendor_url, str) and lf_vendor_url:
                            last_lf_exc: Exception | None = None
                            for _lf_attempt in range(2):
                                try:
                                    if lf_vendor_url.startswith("data:"):
                                        hdr_f, _, b64_f = lf_vendor_url.partition(",")
                                        f_mime = "image/png"
                                        if ";" in hdr_f and hdr_f.startswith("data:"):
                                            parsed_fm = hdr_f[5:].split(";", 1)[0].strip()
                                            if parsed_fm:
                                                f_mime = parsed_fm
                                        f_key = storage.build_object_key(
                                            category=f"canvas/{node.canvas_id}/frames",
                                            content_type=f_mime,
                                        )
                                        stored_frame = await storage.put_bytes(
                                            await _b64decode_async(b64_f),
                                            object_key=f_key,
                                            content_type=f_mime,
                                        )
                                    else:
                                        stored_frame = await storage.mirror_from_url(
                                            lf_vendor_url, category=f"canvas/{node.canvas_id}/frames"
                                        )
                                    result_entry["thumbnail_url"] = stored_frame.public_url
                                    result_entry["last_frame_url"] = stored_frame.public_url
                                    _sync_pending_asset_thumbnail(
                                        pending_assets,
                                        result_entry.get("asset_id"),
                                        stored_frame.public_url,
                                    )
                                    last_lf_exc = None
                                    break
                                except Exception as lf_exc:
                                    last_lf_exc = lf_exc
                                    if _lf_attempt == 0 and not lf_vendor_url.startswith("data:"):
                                        await asyncio.sleep(1.0)
                            if last_lf_exc is not None:
                                logger.warning(
                                    "Failed to mirror video last_frame_url for node %s after retry: %s",
                                    node_id,
                                    last_lf_exc,
                                )
                        if (
                            want_last_frame
                            and not result_entry.get("last_frame_url")
                            and not (use_sandbox and not res.media_bytes)
                        ):
                            await _maybe_extract_video_last_frame(
                                result_entry,
                                storage=storage,
                                canvas_id=node.canvas_id,
                                node_id=node.id,
                                video_bytes=res.media_bytes,
                                local_video_path=shared_local_video_path,
                                cancel_check=_is_execution_cancelled,
                                db=db,
                                node=node,
                                requester_user_id=owner_user_id,
                                pending_assets=pending_assets,
                            )
                        # Real Video Poster (FE-C-P0-4): extract a fast 1st-frame JPEG poster if no
                        # real image `last_frame_url` / thumbnail exists so cards avoid loading `.mp4`!
                        await _maybe_extract_video_poster(
                            result_entry,
                            storage=storage,
                            canvas_id=node.canvas_id,
                            node_id=node.id,
                            video_bytes=res.media_bytes,
                            local_video_path=shared_local_video_path,
                            cancel_check=_is_execution_cancelled,
                            pending_assets=pending_assets,
                        )
                    if vid_meta.get("seed") is not None:
                        meta_vid_seed = _coerce_seed_int(vid_meta["seed"])
                        result_entry["seed"] = meta_vid_seed if meta_vid_seed is not None else vid_meta["seed"]
                    elif video_plan.is_happywan_provider and coerced_vid_seed is not None:
                        result_entry["seed"] = coerced_vid_seed
                    vid_vtid = (
                        vid_meta.get("vendor_task_id")
                        or vid_meta.get("task_id")
                        or vid_meta.get("id")
                        or getattr(res, "vendor_task_id", None)
                    )
                    if vid_vtid:
                        result_entry["vendor_task_id"] = str(vid_vtid)
                    result_entry["model_id"] = model_id
                    reported_ratio = str(vid_meta.get("ratio") or "").strip()
                    if draft_task_id_param:
                        result_entry["ratio"] = (
                            reported_ratio
                            or str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
                            or str(prev_output.get("ratio") or "").strip()
                            or "16:9"
                        )
                    else:
                        result_entry["ratio"] = reported_ratio or ratio
                    result_entry["output_format"] = video_plan.output_format
                    if draft_task_id_param:
                        result_entry["draft_task_id"] = draft_task_id_param
                    usage_obj = vid_meta.get("usage") if isinstance(vid_meta.get("usage"), dict) else {}
                    tool_usage_obj = (
                        usage_obj.get("tool_usage") if isinstance(usage_obj.get("tool_usage"), dict) else {}
                    )
                    raw_ws_calls = vid_meta.get("web_search_calls")
                    if raw_ws_calls is None:
                        raw_ws_calls = tool_usage_obj.get("web_search")
                    if raw_ws_calls is not None and not isinstance(raw_ws_calls, bool):
                        try:
                            ws_calls_int = int(raw_ws_calls)
                            if ws_calls_int >= 0:
                                result_entry["web_search_calls"] = ws_calls_int
                        except (TypeError, ValueError):
                            pass
                    reported_dur_raw = (
                        usage_obj.get("output_video_duration")
                        or usage_obj.get("video_duration")
                        or usage_obj.get("duration")
                        or vid_meta.get("duration")
                    )
                    reported_dur_int = 0
                    if reported_dur_raw is not None and not isinstance(reported_dur_raw, bool):
                        try:
                            parsed_rep = int(round(float(reported_dur_raw)))
                            if parsed_rep > 0:
                                reported_dur_int = parsed_rep
                        except (TypeError, ValueError):
                            reported_dur_int = 0
                    eff_result_dur = duration_sec
                    if reported_dur_int > 0 and (
                        draft_task_id_param
                        or eff_result_dur <= 0
                        or omni_task_type in ("edit", "auto")
                        or video_plan.is_wan22_s2v
                    ):
                        eff_result_dur = reported_dur_int
                    if eff_result_dur <= 0 and draft_task_id_param:
                        prev_dur_raw = prev_output.get("duration")
                        if prev_dur_raw is not None and not isinstance(prev_dur_raw, bool):
                            try:
                                parsed_prev = int(round(float(prev_dur_raw)))
                                if parsed_prev > 0:
                                    eff_result_dur = parsed_prev
                            except (TypeError, ValueError):
                                pass
                    if eff_result_dur <= 0:
                        eff_result_dur = 5
                    result_entry["duration"] = eff_result_dur
                    result_entry["is_draft"] = bool(video_plan.draft)
                    served_res_out = str(usage_obj.get("resolution") or "").strip().lower()
                    result_entry["resolution"] = served_res_out or video_plan.resolution
                    result_entry["watermark"] = watermark
                    for raw_d_cand in (
                        usage_obj.get("output_video_duration"),
                        vid_meta.get("duration"),
                        usage_obj.get("video_duration"),
                        usage_obj.get("duration"),
                        eff_result_dur,
                    ):
                        if raw_d_cand is not None and not isinstance(raw_d_cand, bool):
                            try:
                                fv = float(raw_d_cand)
                                if math.isfinite(fv) and fv > 0:
                                    vid_dur_for_audit = fv
                                    break
                            except (TypeError, ValueError):
                                pass
                    await vid_audit.finish(
                        status="success",
                        usage=usage_obj or None,
                        vendor_task_id=str(vid_vtid) if vid_vtid else None,
                        vendor_request_id=str(vid_req_id) if vid_req_id else None,
                        parent_vendor_task_id=draft_task_id_param,
                        media_count=1,
                        duration_sec=vid_dur_for_audit,
                        output_summary=result_entry.get("url")
                        or (prompt or f"样片升清({video_plan.resolution})")[:120],
                        output_payload={
                            "url": result_entry.get("url"),
                            "thumbnail_url": result_entry.get("thumbnail_url"),
                            "last_frame_url": result_entry.get("last_frame_url"),
                            "duration": eff_result_dur,
                            "resolution": video_plan.resolution,
                            "ratio": result_entry.get("ratio"),
                            "is_draft": bool(video_plan.draft),
                        },
                    )
                except BaseException as post_exc:
                    is_cancel = isinstance(post_exc, (ExecutionCancelledError, asyncio.CancelledError))
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await vid_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            usage=vid_usage_pre,
                            vendor_task_id=str(vid_vtid or vid_vtid_pre) if (vid_vtid or vid_vtid_pre) else None,
                            vendor_request_id=str(vid_req_id) if vid_req_id else None,
                            parent_vendor_task_id=draft_task_id_param,
                            media_count=1,
                            duration_sec=vid_dur_for_audit,
                            error=post_exc,
                        )
                    raise
                node.summary = f"视频 v{next_ver}: {(prompt or f'样片升清({video_plan.resolution})')[:80]}"

            elif node.node_type == "audio":
                if not has_real_key_for_node:
                    assert_registry_can_generate(models, modality="audio", model_spec=model_spec)
                    raise RuntimeError(
                        "未配置可用的音频生成 API Key，请先在「个人设置 → 模型服务」中配置"
                        "火山方舟、豆包语音、阿里云百炼或 MiniMax API Key"
                    )

                provider, model_id = models.resolve_audio(model_spec)
                generated_provider_name = getattr(provider, "provider_name", None)
                aud_prov_name = str(generated_provider_name or "").strip().lower()
                is_minimax_audio = aud_prov_name == "minimax"
                is_minimax_music = is_minimax_audio and "music" in model_id.lower()
                is_minimax_speech = is_minimax_audio and not is_minimax_music
                is_sa15 = is_seed_audio_1_5_model(model_id)
                is_vc_dashscope = aud_prov_name == "dashscope" and is_dashscope_voice_clone_model(model_id)
                is_vc_icl2 = aud_prov_name == "volcengine" and is_seed_icl_2_0_model(model_id)
                is_vc_model = is_vc_dashscope or is_vc_icl2 or is_voice_clone_audio_model(provider, model_id)
                audio_task_type: Any = eff_audio_task_pre
                if not is_sa15 and audio_task_type in ("separate", "dubbing"):
                    raise ValueError(_SEED_AUDIO_1_5_TASK_GATE_ERROR)
                if not is_sa15:
                    audio_task_type = "generate"

                default_aud_fmt = "mp3" if is_minimax_audio else "wav"
                raw_fmt = str(params.get("format") or params.get("audio_format") or default_aud_fmt).strip().lower()
                allowed_aud_fmts = (
                    ("wav", "mp3", "flac", "pcm") if is_minimax_audio else ("wav", "mp3", "pcm", "ogg_opus")
                )
                audio_fmt: Any = raw_fmt if raw_fmt in allowed_aud_fmts else default_aud_fmt
                sample_rate_val = int(round(_safe_num(params.get("sample_rate"), 44100.0)))

                if params.get("speed_ratio") is not None or params.get("speed") is not None:
                    speed_ratio = _safe_num(params.get("speed_ratio", params.get("speed", 1.0)), 1.0)
                    raw_speech_rate = int(round((speed_ratio - 1.0) * 100))
                elif params.get("speech_rate") is not None:
                    raw_speech_rate = int(round(_safe_num(params.get("speech_rate"), 0.0)))
                else:
                    raw_speech_rate = 0
                speech_rate = max(-50, min(100, raw_speech_rate))

                if params.get("volume_ratio") is not None or params.get("volume") is not None:
                    volume_ratio = _safe_num(params.get("volume_ratio", params.get("volume", 1.0)), 1.0)
                    raw_loudness_rate = int(round((volume_ratio - 1.0) * 100))
                elif params.get("loudness_rate") is not None:
                    raw_loudness_rate = int(round(_safe_num(params.get("loudness_rate"), 0.0)))
                else:
                    raw_loudness_rate = 0
                loudness_rate = max(-50, min(100, raw_loudness_rate))

                if params.get("pitch") is not None:
                    raw_pitch_rate = int(round(_safe_num(params.get("pitch"), 0.0)))
                elif params.get("pitch_rate") is not None:
                    raw_pitch_rate = int(round(_safe_num(params.get("pitch_rate"), 0.0)))
                else:
                    raw_pitch_rate = 0
                pitch_rate = max(-12, min(12, raw_pitch_rate))

                enable_subtitle = _coerce_bool(params.get("subtitles"), default=False)
                watermark_cfg = params.get("watermark") if isinstance(params.get("watermark"), dict) else {}

                raw_aref_auds = params.get("reference_audios")
                sa15_aud_max_bytes = (
                    _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES
                    if (is_sa15 and audio_task_type == "separate")
                    else _SEED_AUDIO_1_5_TA2A_MAX_BYTES
                    if is_sa15
                    else None
                )
                explicit_aref_aud_pairs = (
                    await _resolve_ref_tokens_with_labels(
                        raw_aref_auds,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_ark_asset=False,
                        allow_tos_uri=False,
                        max_inline_bytes=sa15_aud_max_bytes,
                        raise_on_too_large=is_sa15,
                        inline_budget=inline_budget,
                    )
                    if isinstance(raw_aref_auds, list) and raw_aref_auds
                    else []
                )
                base_audio_ref_entries: list[tuple[str, str | None, str | None]] = [
                    *((u, lbl, None) for u, lbl in explicit_aref_aud_pairs),
                    *((u, lbl, None) for lbl, u in slotted_ctx.edge_audio_entries),
                ]

                raw_ref_vid_single = str(params.get("reference_video_url") or "").strip()
                raw_aref_vids = (
                    [raw_ref_vid_single]
                    if raw_ref_vid_single
                    else (
                        [v for v in params.get("reference_videos") if str(v or "").strip()]
                        if isinstance(params.get("reference_videos"), list)
                        else []
                    )
                )
                explicit_aref_vids = (
                    await _resolve_ref_tokens_to_provider_urls(
                        raw_aref_vids,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_base64=not is_sa15,
                        allow_ark_asset=False,
                        allow_tos_uri=is_sa15,
                        disallowed_base64_error=(_SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR if is_sa15 else None),
                        inline_budget=inline_budget,
                    )
                    if raw_aref_vids
                    else []
                )
                merged_audio_ref_vids = list(dict.fromkeys([*explicit_aref_vids, *upstream_videos]))
                if is_sa15 and slotted_ctx.dropped_local_video_urls:
                    if not merged_audio_ref_vids or (
                        not explicit_aref_vids
                        and slotted_ctx.raw_upstream_video_urls
                        and slotted_ctx.raw_upstream_video_urls[0] in slotted_ctx.dropped_local_video_urls
                    ):
                        raise ValueError(_SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR)
                ref_video_for_audio = merged_audio_ref_vids[0] if merged_audio_ref_vids else None

                # P1-4 Seed Audio 1.5 upstream video preflight limits
                # (`360p-1080p`, pixels <= 2,086,876, duration 4-360s)
                if is_sa15 and ref_video_for_audio:
                    matched_vmeta = next(
                        (
                            vm
                            for vm in slotted_ctx.upstream_video_meta
                            if vm.get("url") == ref_video_for_audio or vm.get("raw_url") == ref_video_for_audio
                        ),
                        None,
                    )
                    if matched_vmeta is not None:
                        v_res_str = str(matched_vmeta.get("resolution") or "").strip().lower()
                        v_w = _safe_num(matched_vmeta.get("width"), 0.0)
                        v_h = _safe_num(matched_vmeta.get("height"), 0.0)
                        v_px = int(v_w * v_h) if (v_w > 0 and v_h > 0) else 0
                        v_dur_raw = matched_vmeta.get("duration")
                        v_dur_f: float | None = None
                        if v_dur_raw is not None and not isinstance(v_dur_raw, bool):
                            cand_vd = _safe_num(v_dur_raw, -1.0)
                            if cand_vd > 0.0:
                                v_dur_f = cand_vd / 1000.0 if cand_vd > 3600.0 else cand_vd
                        if v_res_str in ("4k", "2160p") or (v_px > _SEED_AUDIO_1_5_MAX_VIDEO_PIXELS):
                            raise ValueError(
                                "Seed Audio 1.5 参考视频/翻配仅支持 360p–1080p 分辨率"
                                f"（总像素不超过 {_SEED_AUDIO_1_5_MAX_VIDEO_PIXELS:,}），"
                                "当前上游视频超出分辨率上限（如 4K），请先转为 1080p 或以下视频后重试"
                            )
                        if v_dur_f is not None and (v_dur_f < 3.95 or v_dur_f > 360.05):
                            raise ValueError(
                                f"Seed Audio 1.5 参考视频/翻配要求视频时长在 4–360 秒之间"
                                f"（当前上游视频为 {v_dur_f:.1f}s），请调整视频时长后重试"
                            )

                raw_aref_img_single = str(params.get("reference_image_url") or "").strip()
                raw_aref_imgs = (
                    [raw_aref_img_single]
                    if raw_aref_img_single
                    else (
                        [img for img in params.get("reference_images") if str(img or "").strip()]
                        if isinstance(params.get("reference_images"), list)
                        else []
                    )
                )
                explicit_aref_imgs = (
                    await _resolve_ref_tokens_to_provider_urls(
                        raw_aref_imgs,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_ark_asset=False,
                        allow_tos_uri=False,
                        max_inline_bytes=(_SEED_AUDIO_1_5_TI2A_MAX_BYTES if is_sa15 else None),
                        raise_on_too_large=is_sa15,
                        inline_budget=inline_budget,
                    )
                    if raw_aref_imgs
                    else []
                )
                merged_audio_ref_imgs = list(dict.fromkeys([*explicit_aref_imgs, *upstream_images]))

                raw_explicit_purpose = str(params.get("purpose") or "").strip().lower()
                has_quoted_dialogue_pre = bool(_SA15_QUOTED_DIALOGUE_RE.search(prompt or "") or "{" in (prompt or ""))
                is_pure_music_or_sfx_pre = raw_explicit_purpose in ("music", "sfx") and not has_quoted_dialogue_pre
                aud_mid_low = str(model_id or "").strip().lower().replace("_", "-")
                is_spoken_only_tts = (
                    aud_prov_name == "deepseek"
                    or "deepseek-tts" in aud_mid_low
                    or is_minimax_speech
                    or aud_mid_low.startswith("speech-2.8")
                )
                if is_vc_model and is_pure_music_or_sfx_pre:
                    raise ValueError(
                        "当前声音复刻模型仅支持人声配音（voice），不支持生成纯音乐或音效，"
                        "请切换为火山 Seed Audio 1.5 / 1.0 或 minimax:music-3.0"
                    )
                if is_spoken_only_tts and is_pure_music_or_sfx_pre:
                    raise ValueError(
                        f"当前语音合成模型（{aud_prov_name}:{model_id}）仅支持人声朗读配音，"
                        "不支持纯音乐（BGM）或音效（SFX）生成（否则会把提示词当作台词朗读）；"
                        "请切换至火山 Seed Audio 1.5 / 1.0 或 MiniMax Music 3.0（minimax:music-3.0）"
                    )

                raw_voice = (
                    None
                    if (is_pure_music_or_sfx_pre and not is_vc_model)
                    else (
                        params.get("voice_id")
                        or params.get("voice_type")
                        or params.get("speaker")
                        or params.get("voice")
                    )
                )
                explicit_voice_id = resolve_voice_preset(raw_voice)
                if explicit_voice_id:
                    explicit_voice_id = VOICE_PRESET_MAP.get(explicit_voice_id, explicit_voice_id)
                if explicit_voice_id and explicit_voice_id.strip().lower().startswith("vcl_"):
                    explicit_voice_id = None
                if is_vc_model and _is_volcengine_preset_voice(explicit_voice_id):
                    explicit_voice_id = None
                explicit_voice_id = _filter_voice_id_for_audio_provider(
                    explicit_voice_id,
                    aud_prov_name,
                    is_voice_clone_model=is_vc_model,
                )

                # TI2A guard: when an upstream/explicit image is connected and the user did NOT
                # manually pick a `voice_id`, do NOT let auto-matched character cards clobber TI2A!
                is_ti2a_image_connected = (
                    bool(merged_audio_ref_imgs)
                    and not base_audio_ref_entries
                    and not ref_video_for_audio
                    and audio_task_type not in ("separate", "dubbing")
                    and not is_vc_model
                )
                voice_id_val: str | None = explicit_voice_id
                voice_id_char_labels: list[str] = []
                audio_char_aliases_by_name_low: dict[str, list[str]] = {}
                audio_ref_entries = list(base_audio_ref_entries)
                card_voice_clone_id = ""
                card_voice_ref_audio_url: str = ""
                card_icl_speaker_id: str = ""

                if (
                    audio_task_type not in ("separate", "dubbing")
                    and matched_cards
                    and (is_vc_model or not is_pure_music_or_sfx_pre)
                    and not (is_ti2a_image_connected and not explicit_voice_id)
                ):
                    char_voices: list[tuple[str, str]] = []
                    bound_vc_card = False
                    for mc in matched_cards:
                        if is_vc_model:
                            if not bound_vc_card:
                                c_vcl = str(mc.get("voice_clone_id") or "").strip()
                                c_vref = str(mc.get("voice_reference_audio_url") or "").strip()
                                c_raw_vid = str(mc.get("voice_id") or "").strip()
                                c_icl_spk = (
                                    c_raw_vid
                                    if (
                                        c_raw_vid
                                        and c_raw_vid.startswith("S_")
                                        and not _is_volcengine_preset_voice(c_raw_vid)
                                    )
                                    else ""
                                )
                                if c_vcl or c_vref or c_icl_spk:
                                    card_voice_clone_id = c_vcl
                                    card_voice_ref_audio_url = c_vref
                                    card_icl_speaker_id = c_icl_spk if is_vc_icl2 else ""
                                    bound_vc_card = True
                            continue
                        c_vcl_non_vc = str(mc.get("voice_clone_id") or "").strip()
                        c_vmodel_non_vc = str(mc.get("voice_model_spec") or "").strip()
                        c_raw_vid_non_vc = str(mc.get("voice_id") or "").strip()
                        is_card_cloned_voice = bool(
                            c_vcl_non_vc
                            or (c_vmodel_non_vc and is_voice_clone_audio_model(c_vmodel_non_vc))
                            or c_raw_vid_non_vc.startswith(("qwen-tts-vc-", "cosyvoice-", "vcl_", "S_"))
                        )
                        if is_card_cloned_voice:
                            if is_sa15:
                                c_vref_non_vc = str(mc.get("voice_reference_audio_url") or "").strip()
                                if c_vref_non_vc and not c_vref_non_vc.startswith(
                                    ("speaker://", "file://", "asset://", "tos://")
                                ):
                                    try:
                                        enc_c_vref = await _encode_url_for_cloud_provider(
                                            c_vref_non_vc,
                                            db=db,
                                            node=node,
                                            storage=storage,
                                            requester_user_id=owner_user_id,
                                            allow_ark_asset=False,
                                            allow_tos_uri=False,
                                            max_inline_bytes=sa15_aud_max_bytes,
                                            raise_on_too_large=False,
                                            inline_budget=inline_budget,
                                        )
                                    except Exception:
                                        enc_c_vref = None
                                    if enc_c_vref:
                                        cname_vc = str(mc.get("name") or "").strip().lstrip("@").strip()
                                        c_aliases_vc = _extract_card_clean_aliases(mc)
                                        if cname_vc and c_aliases_vc:
                                            bucket_aud = audio_char_aliases_by_name_low.setdefault(cname_vc.lower(), [])
                                            seen_ab_low = {a.lower() for a in bucket_aud}
                                            for al in c_aliases_vc:
                                                if al.lower() not in seen_ab_low:
                                                    seen_ab_low.add(al.lower())
                                                    bucket_aud.append(al)
                                        audio_ref_entries.append((enc_c_vref, None, cname_vc or None))
                            continue
                        cand_v = resolve_voice_preset(mc.get("voice_id"))
                        if not cand_v:
                            continue
                        mapped_v = _filter_voice_id_for_audio_provider(
                            VOICE_PRESET_MAP.get(cand_v, cand_v),
                            aud_prov_name,
                            is_voice_clone_model=is_vc_model,
                        )
                        if not mapped_v:
                            continue
                        cname = str(mc.get("name") or "").strip().lstrip("@").strip()
                        c_aliases = _extract_card_clean_aliases(mc)
                        if cname and c_aliases:
                            bucket_aud = audio_char_aliases_by_name_low.setdefault(cname.lower(), [])
                            seen_ab_low = {a.lower() for a in bucket_aud}
                            for al in c_aliases:
                                if al.lower() not in seen_ab_low:
                                    seen_ab_low.add(al.lower())
                                    bucket_aud.append(al)
                        char_voices.append((cname, mapped_v))

                    if char_voices:
                        if not is_sa15:
                            if not voice_id_val:
                                voice_id_val = char_voices[0][1]
                        else:
                            if explicit_voice_id:
                                exp_uri = format_seed_audio_1_5_voice_uri(explicit_voice_id)
                                for cname, mv in char_voices:
                                    mv_uri = format_seed_audio_1_5_voice_uri(mv)
                                    if mv_uri == exp_uri:
                                        if cname and cname not in voice_id_char_labels:
                                            voice_id_char_labels.append(cname)
                                    elif mv_uri:
                                        audio_ref_entries.append((mv_uri, None, cname or None))
                            elif len(char_voices) == 1:
                                voice_id_val = char_voices[0][1]
                                if char_voices[0][0]:
                                    voice_id_char_labels.append(char_voices[0][0])
                            else:
                                # Collect ALL matched character voices in appearance order (up to 6 on 1.5)!
                                voice_id_val = None
                                for cname, mv in char_voices:
                                    mv_uri = format_seed_audio_1_5_voice_uri(mv)
                                    if mv_uri:
                                        audio_ref_entries.append((mv_uri, None, cname or None))

                if audio_task_type in ("separate", "dubbing"):
                    voice_id_val = None
                elif not is_vc_model and voice_id_val and voice_id_val.strip().lower().startswith("vcl_"):
                    voice_id_val = None

                deduped_audio_ref_entries = _dedup_labeled_urls(audio_ref_entries)
                if is_sa15 and audio_task_type == "generate":
                    if voice_id_val:
                        v_uri_cap = format_seed_audio_1_5_voice_uri(voice_id_val)
                        if v_uri_cap and v_uri_cap not in [u for u, _, _ in deduped_audio_ref_entries[:6]]:
                            deduped_audio_ref_entries = deduped_audio_ref_entries[:5]
                        else:
                            deduped_audio_ref_entries = deduped_audio_ref_entries[:6]
                    else:
                        deduped_audio_ref_entries = deduped_audio_ref_entries[:6]
                elif is_sa15 and audio_task_type == "separate":
                    deduped_audio_ref_entries = deduped_audio_ref_entries[:1]
                if is_sa15 and deduped_audio_ref_entries:
                    await release_readonly_tx(db)
                    converted_aud_entries: list[tuple[str, list[str], list[str]]] = []
                    for raw_au, ntitles, cnames in deduped_audio_ref_entries:
                        norm_au = await _ensure_sa15_supported_audio_url(raw_au, max_inline_bytes=sa15_aud_max_bytes)
                        converted_aud_entries.append((norm_au, ntitles, cnames))
                    deduped_audio_ref_entries = converted_aud_entries
                merged_audio_refs = [u for u, _, _ in deduped_audio_ref_entries]

                had_voice_before_clear = bool(voice_id_val)
                if not is_sa15 and not is_vc_model and not is_minimax_speech and merged_audio_refs and voice_id_val:
                    voice_id_val = None

                resolved_voice_clone_id = None
                voice_clone_cache_hit: bool | None = None
                migrated_own_clone = False
                mismatched_own_ds_voice = False
                if is_vc_model:
                    explicit_param_vcl = str(params.get("voice_clone_id") or "").strip()
                    eff_clone_id = explicit_param_vcl or card_voice_clone_id
                    owned_clone: UserVoiceClone | None = None
                    cand_vc: UserVoiceClone | None = None
                    own_mismatched_clone_ref_url = ""
                    if eff_clone_id and owner_user_id:
                        cand_vc = await db.scalar(
                            select(UserVoiceClone)
                            .where(
                                UserVoiceClone.id == eff_clone_id,
                                UserVoiceClone.user_id == owner_user_id,
                                UserVoiceClone.status == "ready",
                            )
                            .execution_options(populate_existing=True)
                        )
                        if (
                            cand_vc is not None
                            and cand_vc.provider == provider.provider_name
                            and cand_vc.target_model == model_id
                            and (cand_vc.vendor_voice_id or "").strip()
                        ):
                            owned_clone = cand_vc
                        elif cand_vc is not None:
                            own_mismatched_clone_ref_url = (cand_vc.source_audio_url or "").strip()

                    # P0-3: Strict Team BYOK isolation — if `eff_clone_id` is non-empty and not owned
                    # by `owner_user_id` (or wrong provider/model), discard ALL shared vendor IDs
                    # derived from that unowned clone so we never leak/hijack another member's slot.
                    unowned_clone_ref = bool(eff_clone_id and owned_clone is None)
                    if unowned_clone_ref:
                        voice_id_val = None
                        card_icl_speaker_id = ""
                    elif voice_id_val and voice_id_val.strip().startswith("vcl_"):
                        voice_id_val = None

                    if is_vc_dashscope and owned_clone is None and voice_id_val:
                        ds_vid_clean = voice_id_val.strip()
                        if ds_vid_clean.startswith(("vcl_", "S_")):
                            voice_id_val = None
                        elif owner_user_id:
                            own_ds_row = await db.scalar(
                                select(UserVoiceClone)
                                .where(
                                    UserVoiceClone.provider == "dashscope",
                                    UserVoiceClone.vendor_voice_id == ds_vid_clean,
                                    UserVoiceClone.user_id == owner_user_id,
                                    UserVoiceClone.status.in_(["ready", "enrolling"]),
                                )
                                .limit(1)
                            )
                            if own_ds_row is not None:
                                if own_ds_row.target_model and own_ds_row.target_model != model_id:
                                    # DashScope voice IDs are bound to their enrolled target_model;
                                    # fall back to re-enrolling from the owner's recorded source audio.
                                    voice_id_val = None
                                    mismatched_own_ds_voice = True
                                    if not own_mismatched_clone_ref_url:
                                        own_mismatched_clone_ref_url = (own_ds_row.source_audio_url or "").strip()
                            else:
                                foreign_ds_row = await db.scalar(
                                    select(UserVoiceClone.id)
                                    .where(
                                        UserVoiceClone.provider == "dashscope",
                                        UserVoiceClone.vendor_voice_id == ds_vid_clean,
                                        UserVoiceClone.user_id != owner_user_id,
                                        UserVoiceClone.status.in_(["ready", "enrolling"]),
                                    )
                                    .limit(1)
                                )
                                if foreign_ds_row is not None:
                                    voice_id_val = None

                    migrated_own_clone = bool((cand_vc is not None and owned_clone is None) or mismatched_own_ds_voice)

                    explicit_icl_spk = ""
                    if is_vc_icl2:
                        if not unowned_clone_ref:
                            cand_icl_spk = (
                                str(params.get("speaker_id") or "").strip()
                                or (voice_id_val or "").strip()
                                or card_icl_speaker_id
                            )
                            if cand_icl_spk and not cand_icl_spk.startswith("vcl_") and cand_icl_spk.startswith("S_"):
                                explicit_icl_spk = cand_icl_spk
                        if explicit_icl_spk and owner_user_id:
                            own_spk_row = await db.scalar(
                                select(UserVoiceClone.id)
                                .where(
                                    UserVoiceClone.provider == "volcengine",
                                    UserVoiceClone.vendor_voice_id == explicit_icl_spk,
                                    UserVoiceClone.user_id == owner_user_id,
                                    UserVoiceClone.status.in_(["ready", "enrolling"]),
                                )
                                .limit(1)
                            )
                            if own_spk_row is None:
                                foreign_spk_row = await db.scalar(
                                    select(UserVoiceClone.id)
                                    .where(
                                        UserVoiceClone.provider == "volcengine",
                                        UserVoiceClone.vendor_voice_id == explicit_icl_spk,
                                        UserVoiceClone.user_id != owner_user_id,
                                        UserVoiceClone.status.in_(["ready", "enrolling"]),
                                    )
                                    .limit(1)
                                )
                                if foreign_spk_row is not None:
                                    logger.info(
                                        "Discarding foreign Volcengine ICL speaker_id %s "
                                        "for requester %s; falling back to default slot",
                                        explicit_icl_spk,
                                        owner_user_id,
                                    )
                                    explicit_icl_spk = ""

                    # P2-7: Release DB readonly transaction after UserVoiceClone lookups and before ref HTTP download
                    await release_readonly_tx(db)

                    param_ref_audio_url = str(params.get("voice_reference_audio_url") or "").strip()
                    explicit_raw_audio_url = ""
                    if isinstance(raw_aref_auds, list) and raw_aref_auds:
                        first_aref_tok = str(raw_aref_auds[0] or "").strip()
                        if first_aref_tok.startswith(("http://", "https://", "/static/")):
                            explicit_raw_audio_url = first_aref_tok
                        elif first_aref_tok and not first_aref_tok.startswith(
                            ("data:", "asset://", "speaker://", "tos://", "file://")
                        ):
                            clean_aref_tok = first_aref_tok.lstrip("@").strip("[]「」【】").strip()
                            if clean_aref_tok.startswith("node://"):
                                clean_aref_tok = clean_aref_tok[7:].strip()
                            if clean_aref_tok:
                                cand_aref_nd = await db.scalar(
                                    select(CanvasNode).where(
                                        CanvasNode.canvas_id == canvas_id,
                                        or_(
                                            CanvasNode.id == clean_aref_tok,
                                            CanvasNode.title == clean_aref_tok,
                                        ),
                                    )
                                )
                                if cand_aref_nd is not None:
                                    cand_aref_u = str((cand_aref_nd.output or {}).get("url") or "").strip()
                                    if cand_aref_u and not cand_aref_u.startswith("data:"):
                                        explicit_raw_audio_url = cand_aref_u
                                await release_readonly_tx(db)
                    upstream_raw_audio_url = (
                        str(slotted_ctx.upstream_audio_meta[0].get("raw_url") or "").strip()
                        if slotted_ctx.upstream_audio_meta
                        else ""
                    )
                    first_merged_raw_audio_url = (
                        explicit_raw_audio_url if explicit_aref_aud_pairs else upstream_raw_audio_url
                    )
                    upstream_raw_video_url = (
                        str(slotted_ctx.raw_upstream_video_urls[0] or "").strip()
                        if slotted_ctx.raw_upstream_video_urls
                        else ""
                    )
                    upstream_video_node_vc = (
                        slotted_ctx.upstream_video_nodes[0] if slotted_ctx.upstream_video_nodes else None
                    )
                    upstream_title_vc = (
                        str(slotted_ctx.upstream_audio_meta[0].get("title") or "").strip()
                        if slotted_ctx.upstream_audio_meta
                        else (
                            (upstream_video_node_vc.title or "").strip() if upstream_video_node_vc is not None else ""
                        )
                    )
                    connected_video_ref_vc = (
                        (ref_video_for_audio or "")
                        if explicit_aref_vids
                        else (upstream_raw_video_url or ref_video_for_audio or "")
                    )
                    connected_ref_audio = merged_audio_refs[0] if merged_audio_refs else connected_video_ref_vc
                    fallback_ref_audio = (
                        (param_ref_audio_url or own_mismatched_clone_ref_url or card_voice_ref_audio_url)
                        if (explicit_param_vcl or mismatched_own_ds_voice)
                        else (param_ref_audio_url or card_voice_ref_audio_url or own_mismatched_clone_ref_url)
                    )

                    async def _load_first_vc_ref_bytes(
                        candidates: list[str],
                    ) -> tuple[bytes, str, str | None, str]:
                        for ref_u in candidates:
                            if not ref_u:
                                continue
                            is_upstream_vid_ref = bool(
                                not merged_audio_refs
                                and upstream_raw_video_url
                                and ref_u == upstream_raw_video_url
                                and upstream_video_node_vc is not None
                            )
                            ctx_node_vc = (
                                upstream_video_node_vc
                                if (is_upstream_vid_ref and upstream_video_node_vc is not None)
                                else node
                            )
                            raw_b = await _load_media_bytes_for_processing(
                                ref_u,
                                db=db,
                                node=ctx_node_vc,
                                storage=storage,
                                requester_user_id=owner_user_id,
                            )
                            if raw_b:
                                default_ext = (
                                    ".mp4"
                                    if (
                                        is_upstream_vid_ref
                                        or (
                                            not merged_audio_refs
                                            and bool(connected_video_ref_vc)
                                            and ref_u == connected_video_ref_vc
                                        )
                                    )
                                    else ".wav"
                                )
                                src_ext = _guess_audio_ext_for_vc(ref_u, fallback=default_ext)
                                rec_url = (
                                    first_merged_raw_audio_url
                                    if (
                                        merged_audio_refs
                                        and ref_u == merged_audio_refs[0]
                                        and first_merged_raw_audio_url
                                    )
                                    else (None if ref_u.startswith("data:") else ref_u)
                                )
                                return raw_b, src_ext, rec_url, ref_u
                        raise ValueError("无法读取声音复刻所需的参考音频，请确认参考音频节点或链接有效且有权访问")

                    if is_vc_dashscope:
                        # Priority (a): explicit/card `voice_clone_id` owned by requester & matching provider/model
                        # (unless it only came from an implicit `@角色` card match while an upstream ref is wired)
                        if owned_clone is not None and not (connected_ref_audio and not explicit_param_vcl):
                            voice_id_val = owned_clone.vendor_voice_id.strip()
                            resolved_voice_clone_id = owned_clone.id
                            resolved_vc_row = owned_clone
                            resolved_vc_source_url = (owned_clone.source_audio_url or "").strip()
                            resolved_vc_model_spec = f"{owned_clone.provider}:{owned_clone.target_model}"
                            voice_clone_cache_hit = True
                        else:
                            # Priority (b): fallback cleanly to `voice_reference_audio_url` / `connected_ref_audio`
                            # and enroll under `requester_user_id`'s own BYOK DashScope account
                            ref_cands = (
                                [connected_ref_audio, fallback_ref_audio]
                                if (
                                    connected_ref_audio
                                    and not explicit_param_vcl
                                    and not param_ref_audio_url
                                    and not mismatched_own_ds_voice
                                )
                                else [fallback_ref_audio, connected_ref_audio]
                            )
                            ref_cands = [u for u in dict.fromkeys(ref_cands) if u]
                            if ref_cands:
                                if not owner_user_id:
                                    raise ValueError("声音复刻需要有效的用户身份以隔离个人音色缓存")
                                await _report_progress(20, "正在预处理参考音频并检查个人复刻音色缓存...")
                                await release_readonly_tx(db)
                                ref_b, ref_ext, rec_url, chosen_ref_u = await _load_first_vc_ref_bytes(ref_cands)
                                if (
                                    chosen_ref_u == connected_ref_audio
                                    and connected_ref_audio != own_mismatched_clone_ref_url
                                ):
                                    migrated_own_clone = False
                                is_video_ref_vc = ref_ext in (".mp4", ".mov", ".mkv", ".webm")
                                enrolled_vc, hit_vc = await resolve_or_enroll_voice_clone(
                                    db=db,
                                    requester_user_id=owner_user_id,
                                    models=models,
                                    provider_name="dashscope",
                                    target_model=model_id,
                                    raw_audio_bytes=ref_b,
                                    source_audio_ext=ref_ext,
                                    name=upstream_title_vc or (node.title or "复刻音色"),
                                    source_audio_url=None if is_video_ref_vc else rec_url,
                                    canvas_id=canvas_id,
                                    node_id=node_id,
                                    storage=storage if is_video_ref_vc else None,
                                    persist_clean_wav_category=(
                                        f"canvas/{canvas_id}/voice_clones" if is_video_ref_vc else None
                                    ),
                                )
                                voice_id_val = enrolled_vc.vendor_voice_id.strip()
                                resolved_voice_clone_id = enrolled_vc.id
                                resolved_vc_row = enrolled_vc
                                resolved_vc_source_url = (enrolled_vc.source_audio_url or "").strip()
                                resolved_vc_model_spec = f"{enrolled_vc.provider}:{enrolled_vc.target_model}"
                                voice_clone_cache_hit = hit_vc
                            elif not voice_id_val:
                                raise ValueError(
                                    "使用阿里云百炼声音复刻模型需要选择已复刻的「我的音色」，"
                                    "或连接 1 段 3~20 秒清晰人声参考音频节点"
                                )
                    elif is_vc_icl2:
                        eff_icl_speaker = (
                            explicit_icl_spk
                            or (owned_clone.vendor_voice_id.strip() if owned_clone is not None else "")
                            or (settings.volcengine_icl_speaker_id or "").strip()
                        )
                        # Priority (a): owned clone & no new connected ref audio -> direct reuse
                        if owned_clone is not None and not connected_ref_audio:
                            voice_id_val = owned_clone.vendor_voice_id.strip()
                            resolved_voice_clone_id = owned_clone.id
                            resolved_vc_row = owned_clone
                            resolved_vc_source_url = (owned_clone.source_audio_url or "").strip()
                            resolved_vc_model_spec = f"{owned_clone.provider}:{owned_clone.target_model}"
                            voice_clone_cache_hit = True
                        else:
                            icl_ref_cands = [
                                u
                                for u in dict.fromkeys(
                                    [
                                        connected_ref_audio,
                                        fallback_ref_audio if owned_clone is None else "",
                                    ]
                                )
                                if u
                            ]
                            if icl_ref_cands:
                                if not owner_user_id:
                                    raise ValueError("火山 ICL 2.0 声音复刻需要有效的用户身份")
                                await _report_progress(20, "正在校验参考音频并检查火山 ICL 2.0 槽位缓存...")
                                await release_readonly_tx(db)
                                ref_b, ref_ext, rec_url, chosen_ref_u = await _load_first_vc_ref_bytes(icl_ref_cands)
                                if (
                                    chosen_ref_u == connected_ref_audio
                                    and connected_ref_audio != own_mismatched_clone_ref_url
                                ):
                                    migrated_own_clone = False
                                is_video_ref_vc = ref_ext in (".mp4", ".mov", ".mkv", ".webm")
                                try:
                                    enrolled_vc, hit_vc = await resolve_or_enroll_voice_clone(
                                        db=db,
                                        requester_user_id=owner_user_id,
                                        models=models,
                                        provider_name="volcengine",
                                        target_model=SEED_ICL_2_0_MODEL_ID,
                                        raw_audio_bytes=ref_b,
                                        source_audio_ext=ref_ext,
                                        name=upstream_title_vc or (node.title or "ICL 2.0 音色"),
                                        source_audio_url=None if is_video_ref_vc else rec_url,
                                        speaker_id=eff_icl_speaker,
                                        require_overwrite_confirm=True,
                                        confirm_overwrite=confirm_overwrite_flag,
                                        canvas_id=canvas_id,
                                        node_id=node_id,
                                        storage=storage if is_video_ref_vc else None,
                                        persist_clean_wav_category=(
                                            f"canvas/{canvas_id}/voice_clones" if is_video_ref_vc else None
                                        ),
                                    )
                                except VoiceCloneOverwriteConfirmRequiredError as ow_exc:
                                    existing_part = (
                                        f"（当前音色「{ow_exc.existing_name}」）" if ow_exc.existing_name else ""
                                    )
                                    raise ValueError(
                                        f"火山 ICL 2.0 音色槽位 `{ow_exc.speaker_id}`{existing_part} 已训练过"
                                        f"（已用 {ow_exc.train_count}/{ow_exc.max_train_count} 次，"
                                        f"剩余 {ow_exc.remaining_train_count} 次覆写额度）。"
                                        "使用新参考音频将覆写该槽位原音色并消耗 1 次训练额度，"
                                        "请在节点参数或审批确认中勾选「确认覆写槽位」（`confirm_overwrite=true`）后重试，"
                                        "或切换至其他空闲 `S_...` 槽位。"
                                    ) from ow_exc
                                voice_id_val = enrolled_vc.vendor_voice_id.strip()
                                resolved_voice_clone_id = enrolled_vc.id
                                resolved_vc_row = enrolled_vc
                                resolved_vc_source_url = (enrolled_vc.source_audio_url or "").strip()
                                resolved_vc_model_spec = f"{enrolled_vc.provider}:{enrolled_vc.target_model}"
                                voice_clone_cache_hit = hit_vc
                            elif eff_icl_speaker:
                                # Mode A: explicit S_... speaker ID with no new ref audio -> direct synthesis
                                voice_id_val = eff_icl_speaker
                            else:
                                raise ValueError(
                                    "使用火山语音 ICL 2.0 需要指定已开通的音色槽位 ID（`S_...`），"
                                    "或在「个人设置 → 模型服务」中配置默认 ICL Speaker ID"
                                )

                raw_purpose_param = str(params.get("purpose") or "").strip().lower()
                if is_vc_model:
                    purpose_val = "voice"
                elif is_minimax_music:
                    purpose_val = raw_purpose_param if raw_purpose_param in ("music", "bgm", "song") else "music"
                elif is_minimax_speech:
                    purpose_val = (
                        raw_purpose_param
                        if raw_purpose_param in ("voice", "tts", "speech", "narration", "dialogue")
                        else "voice"
                    )
                elif raw_purpose_param:
                    purpose_val = raw_purpose_param
                elif is_sa15:
                    purpose_val = _infer_audio_purpose_when_empty(
                        node_title=node.title,
                        prompt_text=prompt,
                        has_voice_signal=bool(
                            voice_id_val or merged_audio_refs or enable_subtitle or has_quoted_dialogue_pre
                        ),
                    )
                else:
                    purpose_val = _infer_audio_purpose_when_empty(
                        node_title=node.title,
                        prompt_text=prompt,
                        has_voice_signal=bool(
                            voice_id_val
                            or had_voice_before_clear
                            or merged_audio_refs
                            or enable_subtitle
                            or has_quoted_dialogue_pre
                            or aud_prov_name == "deepseek"
                        ),
                    )
                if audio_task_type in ("separate", "dubbing"):
                    purpose_val = audio_task_type
                elif not raw_purpose_param:
                    params["purpose"] = purpose_val
                is_voice_purpose = purpose_val in (
                    "voice",
                    "tts",
                    "speech",
                    "narration",
                    "dialogue",
                )

                is_verbatim_voice_tts = is_vc_model or (not is_sa15 and is_voice_purpose)
                has_explicit_lyrics = bool(str(params.get("lyrics") or "").strip())
                is_explicit_vocal = params.get("is_instrumental") is False or (
                    isinstance(params.get("is_instrumental"), str)
                    and params["is_instrumental"].strip().lower() in ("false", "0", "no")
                )
                if is_verbatim_voice_tts:
                    tts_text = _sanitize_verbatim_tts_for_engine(
                        prompt,
                        preserve_paralinguistic_tags=is_minimax_speech,
                    )
                    if matched_cards:
                        tts_text = _strip_leading_verbatim_speaker_tag(tts_text, matched_cards)
                elif (
                    not is_sa15
                    and not is_vc_model
                    and aud_prov_name not in ("deepseek", "minimax")
                    and not has_explicit_lyrics
                    and not is_explicit_vocal
                    and purpose_val == "music"
                    and not voice_id_val
                    and "音乐" not in prompt
                    and "配乐" not in prompt
                ):
                    tts_text = f"[纯音乐氛围配乐] {prompt}"
                else:
                    tts_text = prompt
                # On Seed Audio 1.5 ONLY: deterministic in-place `@<title>` / `@<character>` -> `@音频N`
                # strictly mirroring `audio.py` (`reference_audio_urls` first 1..K, `voice_id` at K+1, cap 6;
                # `separate` uses slot 1). NEVER mutate Seed Audio 1.0 `tts_text` or quoted dialogue!
                if is_sa15 and audio_task_type in ("generate", "separate") and "@" in tts_text:
                    mirrored_slots: list[tuple[str, list[str], list[str]]] = list(deduped_audio_ref_entries)
                    if voice_id_val and audio_task_type == "generate":
                        v_uri_mirror = format_seed_audio_1_5_voice_uri(voice_id_val)
                        if v_uri_mirror:
                            existing_slot = next((item for item in mirrored_slots if item[0] == v_uri_mirror), None)
                            if existing_slot is not None:
                                for cl in voice_id_char_labels:
                                    if cl not in existing_slot[2]:
                                        existing_slot[2].append(cl)
                            else:
                                mirrored_slots.append((v_uri_mirror, [], list(voice_id_char_labels)))
                    mirrored_slots = mirrored_slots[:1] if audio_task_type == "separate" else mirrored_slots[:6]
                    audio_token_map: dict[str, str] = {}
                    audio_char_tokens: set[str] = set()
                    seen_aud_keys_low: set[str] = set()
                    for idx_a, (_u, ntitles, cnames) in enumerate(mirrored_slots, start=1):
                        for nt in ntitles:
                            nt_low = nt.lower()
                            if nt_low not in seen_aud_keys_low:
                                seen_aud_keys_low.add(nt_low)
                                audio_token_map[nt] = f"@音频{idx_a}"
                        for cn in cnames:
                            cn_low = cn.lower()
                            audio_char_tokens.add(cn)
                            if cn_low not in seen_aud_keys_low:
                                seen_aud_keys_low.add(cn_low)
                                audio_token_map[cn] = f"@音频{idx_a}"
                    # Register bound card aliases after primary names & node titles so primary names win
                    for idx_a, (_u, _ntitles, cnames) in enumerate(mirrored_slots, start=1):
                        for cn in cnames:
                            for al in audio_char_aliases_by_name_low.get(cn.lower(), ()):
                                al_low = al.lower()
                                if al_low not in seen_aud_keys_low:
                                    seen_aud_keys_low.add(al_low)
                                    audio_token_map[al] = f"@音频{idx_a}"
                                    audio_char_tokens.add(al)
                    if audio_token_map:
                        preserve_aud_tokens = [
                            *slotted_ctx.upstream_node_titles,
                            *(str(c.get("name") or "").strip() for c in all_cards if isinstance(c, dict)),
                            *(al for c in all_cards if isinstance(c, dict) for al in _extract_card_clean_aliases(c)),
                        ]
                        tts_text = _substitute_at_tokens_in_place(
                            tts_text,
                            audio_token_map,
                            preserve_tokens=preserve_aud_tokens,
                            skip_quotes=True,
                            character_tokens=audio_char_tokens,
                            prevent_numeric_adhesion=True,
                        )

                dubbing_cfg: dict[str, Any] | None = None
                if is_sa15 and audio_task_type == "dubbing":
                    dubbing_cfg = (
                        dict(params["dubbing_config"]) if isinstance(params.get("dubbing_config"), dict) else {}
                    )
                    if isinstance(dubbing_cfg.get("custom_subtitle"), str):
                        cs_nested = dubbing_cfg["custom_subtitle"].strip()
                        if cs_nested:
                            dubbing_cfg["custom_subtitle"] = {"format": "srt", "url": cs_nested}
                        else:
                            dubbing_cfg.pop("custom_subtitle", None)
                    if params.get("target_language") is not None and str(params.get("target_language")).strip():
                        dubbing_cfg["target_language"] = str(params["target_language"]).strip()
                    if (
                        params.get("dialogue_enhancement") is not None
                        and str(params.get("dialogue_enhancement")).strip()
                    ):
                        dubbing_cfg["dialogue_enhancement"] = str(params["dialogue_enhancement"]).strip()
                    top_nonempty_glossaries = (
                        "glossaries" in params
                        and isinstance(params.get("glossaries"), list)
                        and len(params["glossaries"]) > 0
                    )
                    top_nonempty_custom_sub = False
                    if "glossaries" in params and isinstance(params.get("glossaries"), list):
                        dubbing_cfg["glossaries"] = list(params["glossaries"])
                    if "custom_subtitle" in params and params.get("custom_subtitle") is not None:
                        raw_top_cs = params["custom_subtitle"]
                        if isinstance(raw_top_cs, str):
                            cs_s = raw_top_cs.strip()
                            if cs_s:
                                dubbing_cfg["custom_subtitle"] = {"format": "srt", "url": cs_s}
                                top_nonempty_custom_sub = True
                            else:
                                dubbing_cfg.pop("custom_subtitle", None)
                        elif isinstance(raw_top_cs, dict):
                            cs_u = str(raw_top_cs.get("url") or "").strip()
                            if cs_u:
                                dubbing_cfg["custom_subtitle"] = {
                                    **raw_top_cs,
                                    "format": str(raw_top_cs.get("format") or "srt").strip().lower() or "srt",
                                    "url": cs_u,
                                }
                                top_nonempty_custom_sub = True
                            else:
                                dubbing_cfg.pop("custom_subtitle", None)
                    if top_nonempty_custom_sub:
                        dubbing_cfg.pop("glossaries", None)
                    elif top_nonempty_glossaries:
                        dubbing_cfg.pop("custom_subtitle", None)
                    dubbing_cfg.setdefault("target_language", "en")

                has_dubbing_custom_sub = bool(
                    isinstance(dubbing_cfg, dict)
                    and isinstance(dubbing_cfg.get("custom_subtitle"), dict)
                    and str(dubbing_cfg["custom_subtitle"].get("url") or "").strip()
                )
                has_quoted_dialogue = bool(_SA15_QUOTED_DIALOGUE_RE.search(prompt or "") or "{" in (prompt or ""))
                is_pure_music_or_sfx = purpose_val in ("music", "sfx") and not has_quoted_dialogue
                suppress_subtitle_req = audio_task_type == "separate" or (
                    audio_task_type == "dubbing" and has_dubbing_custom_sub
                )
                suppress_audio_subtitle_fallback = (
                    suppress_subtitle_req or (is_sa15 and audio_task_type == "dubbing") or is_pure_music_or_sfx
                )
                effective_enable_subtitle = False if suppress_subtitle_req else enable_subtitle

                include_video_flag = (
                    _coerce_bool(params.get("include_video"), audio_task_type == "dubbing")
                    if is_sa15 and (audio_task_type == "dubbing" or ref_video_for_audio)
                    else False
                )
                final_audio_ref_image = (
                    None
                    if (
                        merged_audio_refs
                        or voice_id_val
                        or (is_sa15 and ref_video_for_audio)
                        or audio_task_type in ("separate", "dubbing")
                    )
                    else (merged_audio_ref_imgs[0] if merged_audio_ref_imgs else None)
                )
                _enforce_inline_payload_budget(
                    [*merged_audio_refs, ref_video_for_audio, final_audio_ref_image],
                    limit_bytes=(
                        MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE
                        if (is_sa15 and audio_task_type == "separate")
                        else MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5
                        if is_sa15
                        else MAX_TOTAL_INLINE_BYTES_SEEDANCE
                    ),
                )
                audio_req_params: dict[str, Any] = {"watermark": watermark_cfg}
                if is_vc_model and params.get("language_type"):
                    audio_req_params["language_type"] = str(params.get("language_type")).strip()
                for aud_extra_k in (
                    "lyrics",
                    "is_instrumental",
                    "emotion",
                    "language_boost",
                    "bitrate",
                    "instruction",
                ):
                    if params.get(aud_extra_k) is not None:
                        audio_req_params[aud_extra_k] = params[aud_extra_k]
                audio_req = AudioGenerationRequest(
                    model_id=model_id,
                    text=tts_text,
                    voice_id=voice_id_val,
                    reference_audio_urls=merged_audio_refs,
                    reference_image_url=final_audio_ref_image,
                    reference_video_url=ref_video_for_audio if is_sa15 else None,
                    audio_task_type=audio_task_type if is_sa15 else None,
                    dubbing_config=dubbing_cfg,
                    include_video=include_video_flag,
                    audio_format=audio_fmt,
                    sample_rate=sample_rate_val,
                    speech_rate=speech_rate,
                    loudness_rate=loudness_rate,
                    pitch_rate=pitch_rate,
                    enable_subtitle=effective_enable_subtitle,
                    watermark=watermark,
                    params=audio_req_params,
                )
                if is_sa15 and audio_task_type == "dubbing":
                    aud_action = "tts_dub"
                elif is_sa15 and audio_task_type == "separate":
                    aud_action = "audio_separate"
                elif is_voice_purpose:
                    aud_action = "tts_generate"
                else:
                    aud_action = f"audio_{purpose_val or 'generate'}"
                await _abort_if_stopped_before_vendor_call()
                aud_audit = await begin_audit(
                    category="audio",
                    provider=getattr(provider, "provider_name", None),
                    model_id=model_id,
                    action=aud_action,
                    input_summary=prompt or purpose_val,
                    input_payload={
                        "prompt": tts_text,
                        "refs": {
                            "audios": merged_audio_refs,
                            "video": ref_video_for_audio if is_sa15 else None,
                            "image": final_audio_ref_image,
                        },
                    },
                    params={
                        "audio_task_type": audio_task_type if is_sa15 else None,
                        "purpose": purpose_val,
                        "voice_id": voice_id_val,
                        "audio_format": audio_fmt,
                        "sample_rate": sample_rate_val,
                        "enable_subtitle": effective_enable_subtitle,
                        "include_video": include_video_flag,
                        "dubbing_config": dubbing_cfg,
                        "watermark": watermark,
                    },
                )
                active_audit_handle = aud_audit
                vendor_dispatched = True
                await release_readonly_tx(db)
                try:
                    with aud_audit.bind(), generation_attempt.dispatch():
                        res = await provider.generate_audio(
                            audio_req,
                            on_progress=_report_progress,
                        )
                except BaseException as exc:
                    is_cancel = isinstance(exc, (ExecutionCancelledError, asyncio.CancelledError))
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await aud_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            error=exc,
                        )
                    raise
                res_meta = dict(res.metadata or {})
                aud_usage = res_meta.get("usage") if isinstance(res_meta.get("usage"), dict) else None
                aud_vtid = getattr(res, "vendor_task_id", None) or res_meta.get("vendor_task_id") or res_meta.get("id")
                aud_req_id = (
                    getattr(res, "vendor_request_id", None) or res_meta.get("request_id") or res_meta.get("log_id")
                )
                raw_audio_subtitle = res_meta.get("subtitle")
                srt_tgt = str(res_meta.get("subtitle_srt") or "").strip()
                srt_src = str(res_meta.get("subtitle_source_srt") or "").strip()
                if srt_tgt and srt_src:
                    raw_audio_subtitle_srt = (
                        f"# 翻配双语字幕 (SRT)\n\n## 目标语言字幕\n\n{srt_tgt}\n\n## 源语言字幕\n\n{srt_src}\n"
                    )
                elif srt_tgt:
                    raw_audio_subtitle_srt = f"# 音频字幕 (SRT 时间轴)\n\n{srt_tgt}\n"
                elif srt_src:
                    raw_audio_subtitle_srt = f"# 音频源语言字幕 (SRT 时间轴)\n\n{srt_src}\n"
                vendor_audio_duration = res_meta.get("duration")
                aud_media_count = 1 + len(list(getattr(res, "extra_media_urls", None) or []))
                vendor_dur_for_audit: float | None = None
                for raw_ad_pre in (
                    res_meta.get("duration"),
                    res_meta.get("original_duration"),
                ):
                    if raw_ad_pre is not None and not isinstance(raw_ad_pre, bool):
                        try:
                            afv_pre = float(raw_ad_pre)
                            if math.isfinite(afv_pre) and afv_pre > 0:
                                vendor_dur_for_audit = (
                                    round(afv_pre / 1000.0, 2) if afv_pre > 3600.0 else round(afv_pre, 2)
                                )
                                break
                        except (TypeError, ValueError):
                            pass
                aud_dur_for_audit: float | None = vendor_dur_for_audit
                eff_aud_usage: dict[str, Any] | None = aud_usage
                if not eff_aud_usage and vendor_dur_for_audit is not None and vendor_dur_for_audit > 0:
                    eff_aud_usage = {"duration": vendor_dur_for_audit}
                try:
                    result_entry = await _call_persist_media_result(
                        db,
                        node,
                        storage,
                        res.media_url,
                        res.media_bytes,
                        res.mime_type,
                        owner_user_id=owner_user_id,
                        prompt=prompt,
                        max_mirror_bytes=MAX_VIDEO_MIRROR_BYTES,
                        pending_assets=pending_assets,
                    )
                    vendor_transcript = str(res_meta.get("transcript") or "").strip()
                    if is_voice_purpose:
                        result_entry["transcript"] = vendor_transcript or (
                            tts_text if is_verbatim_voice_tts else prompt
                        )
                    result_entry["purpose"] = purpose_val
                    result_entry["watermark"] = watermark
                    result_entry["model_id"] = res.model_id or model_id
                    if resolved_voice_clone_id:
                        result_entry["voice_clone_id"] = resolved_voice_clone_id
                    if voice_clone_cache_hit is not None:
                        result_entry["voice_clone_cache_hit"] = voice_clone_cache_hit
                    if srt_tgt:
                        srt_tgt_stored, srt_tgt_url = await _maybe_offload_large_srt(
                            srt_tgt,
                            storage=storage,
                            canvas_id=node.canvas_id,
                            node_id=node.id,
                            suffix="subtitle",
                        )
                        result_entry["subtitle_srt"] = srt_tgt_stored
                        if srt_tgt_url:
                            result_entry["subtitle_srt_url"] = srt_tgt_url
                    if srt_src:
                        srt_src_stored, srt_src_url = await _maybe_offload_large_srt(
                            srt_src,
                            storage=storage,
                            canvas_id=node.canvas_id,
                            node_id=node.id,
                            suffix="source_subtitle",
                        )
                        result_entry["subtitle_source_srt"] = srt_src_stored
                        if srt_src_url:
                            result_entry["subtitle_source_srt_url"] = srt_src_url
                    compact_sub = _compact_audio_subtitle_payload(raw_audio_subtitle)
                    if compact_sub:
                        result_entry["subtitle"] = compact_sub
                    if res_meta.get("track_type"):
                        result_entry["track_type"] = res_meta["track_type"]
                    if res_meta.get("track_description"):
                        result_entry["track_description"] = res_meta["track_description"]
                    main_aud_preauth = {str(result_entry["object_key"])} if result_entry.get("object_key") else None
                    await release_readonly_tx(db)
                    aud_dur_sec, aud_dur_source = await _resolve_audio_duration_with_source(
                        vendor_audio_duration,
                        audio_bytes=res.media_bytes,
                        audio_url=result_entry.get("url") or res.media_url,
                        mime_type=res.mime_type or f"audio/{audio_fmt}",
                        prompt=tts_text if is_verbatim_voice_tts else prompt,
                        db=None if main_aud_preauth else db,
                        node=node,
                        storage=storage,
                        owner_user_id=owner_user_id,
                        preauthorized_keys=main_aud_preauth,
                    )
                    raw_audio_duration = aud_dur_sec
                    result_entry["duration"] = aud_dur_sec
                    if (
                        aud_dur_for_audit is None
                        and aud_dur_source in ("vendor", "probed")
                        and aud_dur_sec is not None
                        and not isinstance(aud_dur_sec, bool)
                    ):
                        try:
                            afv_res = float(aud_dur_sec)
                            if math.isfinite(afv_res) and afv_res > 0:
                                aud_dur_for_audit = (
                                    round(afv_res / 1000.0, 2) if afv_res > 3600.0 else round(afv_res, 2)
                                )
                        except (TypeError, ValueError):
                            pass

                    # Mirror extra separated audio stems (#2..#6) from Seed Audio 1.5
                    await release_readonly_tx(db)
                    stem_purpose_map = {
                        "speaker": "voice",
                        "bgm": "music",
                        "sfx": "sfx",
                    }
                    partial_stem_errors: list[str] = []
                    for stem_idx_raw, stem_item in enumerate(list(res_meta.get("extra_audios") or [])[:5], start=2):
                        if not isinstance(stem_item, dict):
                            continue
                        s_url = str(stem_item.get("url") or "").strip()
                        if not s_url:
                            continue
                        try:
                            s_entry = await _call_persist_media_result(
                                db,
                                node,
                                storage,
                                s_url,
                                None,
                                res.mime_type,
                                owner_user_id=owner_user_id,
                                prompt=prompt,
                                pending_assets=pending_assets,
                            )
                            s_track_type = str(stem_item.get("type") or "").strip()
                            s_entry["purpose"] = stem_purpose_map.get(s_track_type.lower(), "voice")
                            s_entry["audio_task_type"] = "generate"
                            s_entry["model_id"] = res.model_id or model_id
                            s_entry["watermark"] = watermark
                            s_entry["track_type"] = s_track_type
                            s_entry["track_description"] = str(stem_item.get("description") or "").strip()

                            stem_dur = aud_dur_sec
                            s_persisted_url = str(s_entry.get("url") or "").strip()
                            if s_persisted_url and (
                                s_persisted_url.startswith("data:")
                                or _is_local_storage_backed(s_entry, s_persisted_url, storage)
                                or is_internal_storage_url(s_persisted_url, storage=storage)
                                or bool(s_entry.get("object_key"))
                            ):
                                s_preauth = {str(s_entry["object_key"])} if s_entry.get("object_key") else None
                                stem_bytes = await _load_media_bytes_for_processing(
                                    s_persisted_url,
                                    db=None if s_preauth else db,
                                    node=node,
                                    storage=storage,
                                    requester_user_id=owner_user_id,
                                    preauthorized_keys=s_preauth,
                                )
                                if stem_bytes:
                                    stem_dur = await _resolve_audio_duration_seconds(
                                        None,
                                        audio_bytes=stem_bytes,
                                        audio_url=None,
                                        mime_type=str(
                                            s_entry.get("mime_type") or res.mime_type or f"audio/{audio_fmt}"
                                        ),
                                        prompt="",
                                        db=None,
                                        node=node,
                                        storage=storage,
                                        owner_user_id=owner_user_id,
                                        fallback_duration=aud_dur_sec,
                                    )
                            s_entry["duration"] = stem_dur
                            extra_audio_stem_entries.append(s_entry)
                        except Exception as stem_exc:
                            logger.warning(
                                "Failed to mirror Seed Audio 1.5 extra stem #%d for node %s: %s",
                                stem_idx_raw,
                                node_id,
                                stem_exc,
                            )
                            partial_stem_errors.append(f"分轨 #{stem_idx_raw} 转存失败: {stem_exc}")
                    if partial_stem_errors:
                        result_entry["partial_stem_errors"] = partial_stem_errors

                    # Mirror dubbed / re-voiced output video from Seed Audio 1.5 (dubbing / TV2A / TAV2A)
                    out_dub_vid_url = str(res_meta.get("video_url") or "").strip()
                    if out_dub_vid_url:
                        try:
                            clean_vid_path = out_dub_vid_url.split("?", 1)[0].strip().lower()
                            dub_vid_mime = "video/quicktime" if clean_vid_path.endswith(".mov") else "video/mp4"
                            dub_vid_prompt = prompt or f"翻配视频 ({(dubbing_cfg or {}).get('target_language', '')})"
                            dubbed_video_entry = await _call_persist_media_result(
                                db,
                                node,
                                storage,
                                out_dub_vid_url,
                                None,
                                dub_vid_mime,
                                owner_user_id=owner_user_id,
                                prompt=dub_vid_prompt,
                                media_type_override="video",
                                max_mirror_bytes=512 * 1024 * 1024,
                                pending_assets=pending_assets,
                            )
                            await _maybe_extract_video_poster(
                                dubbed_video_entry,
                                storage=storage,
                                canvas_id=node.canvas_id,
                                node_id=node.id,
                                pending_assets=pending_assets,
                            )
                            dubbed_video_entry["model_id"] = res.model_id or model_id
                            dubbed_video_entry["duration"] = aud_dur_sec
                            dubbed_video_entry["watermark"] = watermark
                            if audio_task_type == "dubbing" and dubbing_cfg:
                                dubbed_video_title_suffix = f"翻配视频 ({dubbing_cfg.get('target_language', 'en')})"
                            else:
                                dubbed_video_title_suffix = "配音视频"
                        except Exception as vid_exc:
                            logger.warning(
                                "Failed to mirror Seed Audio 1.5 dubbed video for node %s: %s",
                                node_id,
                                vid_exc,
                            )
                            dubbed_video_entry = None
                            result_entry["dubbed_video_error"] = f"翻配/配音视频转存失败: {vid_exc}"
                    await aud_audit.finish(
                        status="success",
                        usage=eff_aud_usage,
                        vendor_task_id=str(aud_vtid) if aud_vtid else None,
                        vendor_request_id=str(aud_req_id) if aud_req_id else None,
                        media_count=aud_media_count,
                        duration_sec=aud_dur_for_audit,
                        output_summary=result_entry.get("url") or (prompt or purpose_val)[:120],
                        output_payload={
                            "url": result_entry.get("url"),
                            "duration": aud_dur_sec,
                            "extra_stems": len(extra_audio_stem_entries),
                            "dubbed_video_url": (
                                dubbed_video_entry.get("url") if dubbed_video_entry is not None else None
                            ),
                        },
                    )
                except BaseException as post_exc:
                    is_cancel = isinstance(post_exc, (ExecutionCancelledError, asyncio.CancelledError))
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await aud_audit.finish(
                            status="cancelled" if is_cancel else "failed",
                            usage=eff_aud_usage,
                            vendor_task_id=str(aud_vtid) if aud_vtid else None,
                            vendor_request_id=str(aud_req_id) if aud_req_id else None,
                            media_count=aud_media_count,
                            duration_sec=aud_dur_for_audit,
                            error=post_exc,
                        )
                    raise
                node.summary = f"音频 v{next_ver}: {(prompt or purpose_val)[:80]}"
            else:
                raise ValueError(f"Unsupported node_type: {node.node_type}")

        if lock_lost.is_set():
            raise NodeLockLostError(f"Node {node_id} lock expired during generation; aborting commit.")

        if await _is_execution_cancelled():
            raise ExecutionCancelledError("任务已取消，放弃写入结果")

        if run_id or task_id:
            if task_id:
                from app.core.redis import is_task_cancelled
                from app.models.task import TaskItem

                if await is_task_cancelled(task_id):
                    raise ExecutionCancelledError("任务已取消，放弃写入结果")
                with db.no_autoflush:
                    cur_t_row = (
                        await db.execute(
                            select(TaskItem.status, TaskItem.result_payload)
                            .where(TaskItem.id == task_id)
                            .execution_options(populate_existing=True)
                        )
                    ).first()
                cur_t_status = cur_t_row[0] if cur_t_row is not None else None
                cur_t_pl = cur_t_row[1] if cur_t_row is not None else None
                if cur_t_status == "cancelled":
                    raise ExecutionCancelledError("任务已取消，放弃写入结果")
                if cur_t_status == "running" and isinstance(cur_t_pl, dict) and cur_t_pl.get("stop_after_land"):
                    graceful_landing_active = True
            if run_id:
                from app.core.redis import is_run_cancelled

                if await is_run_cancelled(run_id):
                    if not await _check_task_graceful_landing():
                        raise ExecutionCancelledError("任务已被停止或撤销，放弃写入结果")

        pending_summary = str(node.summary or "")
        old_next_ver = next_ver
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
        node = fresh_node
        for _pa in pending_assets:
            db.add(_pa)

        fresh_output = dict(node.output or {})
        fresh_versions: list[dict[str, Any]] = [
            dict(v) for v in list(fresh_output.get("versions") or []) if isinstance(v, dict)
        ]
        has_fresh_prior = bool(fresh_versions or fresh_output.get("url") or fresh_output.get("text"))
        next_ver = (
            max(
                int(node.version or 0) if has_fresh_prior else 0,
                *(int(v.get("version") or 0) for v in fresh_versions),
                0,
            )
            + 1
        )
        if pending_summary:
            if next_ver != old_next_ver and f" v{old_next_ver}:" in pending_summary:
                pending_summary = pending_summary.replace(f" v{old_next_ver}:", f" v{next_ver}:", 1)
            node.summary = pending_summary

        if node.node_type in ("image", "video", "audio"):
            result_entry["source"] = "generated"
            if generated_provider_name:
                result_entry["generation_provider"] = generated_provider_name

        fresh_cfg = dict(node.config or {})
        cfg_cleaned = False
        if "is_uploaded" in fresh_cfg or "source" in fresh_cfg:
            fresh_cfg.pop("is_uploaded", None)
            fresh_cfg.pop("source", None)
            cfg_cleaned = True
        if "last_skip_reason" in fresh_cfg:
            fresh_cfg.pop("last_skip_reason", None)
            cfg_cleaned = True
        fresh_params = dict(fresh_cfg["params"]) if isinstance(fresh_cfg.get("params"), dict) else {}
        params_mutated = False
        if (
            "is_uploaded" in fresh_params
            or "source" in fresh_params
            or "confirm_overwrite" in fresh_params
            or "last_skip_reason" in fresh_params
        ):
            fresh_params.pop("is_uploaded", None)
            fresh_params.pop("source", None)
            fresh_params.pop("confirm_overwrite", None)
            fresh_params.pop("last_skip_reason", None)
            params_mutated = True
        if node.node_type == "audio" and params.get("purpose") and not str(fresh_params.get("purpose") or "").strip():
            fresh_params["purpose"] = str(params["purpose"])
            params_mutated = True
        if is_vc_model and resolved_voice_clone_id:
            cur_param_vcl = str(fresh_params.get("voice_clone_id") or "").strip()
            if migrated_own_clone or (not cur_param_vcl and not card_voice_clone_id and not connected_ref_audio):
                if cur_param_vcl != resolved_voice_clone_id:
                    fresh_params["voice_clone_id"] = resolved_voice_clone_id
                    params_mutated = True
                if migrated_own_clone:
                    for stale_vk in ("voice_id", "voice"):
                        if stale_vk in fresh_params and (
                            mismatched_own_ds_voice
                            or is_vc_dashscope
                            or not str(fresh_params.get(stale_vk) or "").strip().startswith("S_")
                        ):
                            fresh_params.pop(stale_vk, None)
                            params_mutated = True
        if params_mutated and (isinstance(fresh_cfg.get("params"), dict) or fresh_params):
            fresh_cfg["params"] = fresh_params
            cfg_cleaned = True
        if cfg_cleaned:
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
        prev_derived_vid_ptr = str(
            prev_output.get("derived_dubbed_video_node_id") or fresh_output.get("derived_dubbed_video_node_id") or ""
        ).strip()
        if prev_derived_vid_ptr and node.node_type == "audio":
            merged_output["derived_dubbed_video_node_id"] = prev_derived_vid_ptr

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
        if node.node_type == "audio" and (
            bool(raw_audio_subtitle_srt)
            or (_coerce_bool(params.get("subtitles"), default=False) and not suppress_audio_subtitle_fallback)
        ):
            node = await stage_subtitle(
                db=db,
                node=node,
                changes=changes,
                merged_output=merged_output,
                prompt=prompt,
                result_entry=result_entry,
                raw_audio_subtitle_srt=raw_audio_subtitle_srt,
                raw_audio_subtitle=raw_audio_subtitle,
                raw_audio_duration=raw_audio_duration,
                is_ark_audio_15=is_ark_audio_15,
            )
        if node.node_type == "image" and extra_layer_entries:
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
                ratio=ratio,
                transparent_bg=transparent_bg,
                generated_provider_name=generated_provider_name,
                extra_layer_entries=extra_layer_entries,
            )
        if node.node_type == "audio" and (extra_audio_stem_entries or dubbed_video_entry):
            node = await stage_audio_outputs(
                db=db,
                node=node,
                changes=changes,
                merged_output=merged_output,
                canvas_id=canvas_id,
                node_id=node_id,
                execution_mode=execution_mode,
                prompt=prompt,
                prev_output=prev_output,
                fresh_output=fresh_output,
                generated_provider_name=generated_provider_name,
                extra_audio_stem_entries=extra_audio_stem_entries,
                dubbed_video_entry=dubbed_video_entry,
                dubbed_video_title_suffix=dubbed_video_title_suffix,
            )

        node_summary = str(node.summary or "")
        node_title = str(node.title or "")
        backfilled_canvas_cards_sse: list[dict[str, Any]] | None = None
        backfilled_folder_cards_sse: tuple[str, list[dict[str, Any]], list[str]] | None = None
        if is_vc_model and resolved_voice_clone_id:
            backfilled_canvas_cards_sse, backfilled_folder_cards_sse = await stage_voice_backfill(
                db=db,
                storage=storage,
                canvas_id=canvas_id,
                node_title=node_title,
                owner_user_id=owner_user_id,
                requester_user_id=requester_user_id,
                matched_cards=matched_cards,
                resolved_voice_clone_id=resolved_voice_clone_id,
                resolved_vc_row=resolved_vc_row,
                resolved_vc_source_url=resolved_vc_source_url,
                resolved_vc_model_spec=resolved_vc_model_spec,
                explicit_raw_audio_url=explicit_raw_audio_url,
                param_ref_audio_url=param_ref_audio_url,
                upstream_raw_audio_url=upstream_raw_audio_url,
                upstream_title_vc=upstream_title_vc,
            )
        if cancel_check is not None and not run_id and not task_id:
            if await cancel_check():
                raise ExecutionCancelledError("任务已取消，放弃写入结果")
        pending_sync = reserve_sync(db, canvas_id)
        try:
            await db.commit()
        except StaleDataError as stale_exc:
            await db.rollback()
            if run_id or task_id:
                raise ExecutionCancelledError("目标节点在提交前已被删除，放弃写入结果") from stale_exc
            return {"status": "cancelled", "deleted": True}

        delivered = await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.output",
                canvas_id=canvas_id,
                node_id=node_id,
                data={
                    "status": "done",
                    "progress": 100,
                    "output": merged_output,
                    "summary": node_summary,
                    "version": next_ver,
                    "prompt": fresh_cfg.get("prompt") or "",
                    **(
                        {
                            "graceful_landed": True,
                            "node_title": node_title,
                        }
                        if graceful_landing_active
                        else {}
                    ),
                },
            ),
        )

        if backfilled_canvas_cards_sse is not None:
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    data={"scope": "canvas", "items": backfilled_canvas_cards_sse},
                ),
            )
        if backfilled_folder_cards_sse is not None:
            bf_folder_id, bf_folder_items, bf_target_cids = backfilled_folder_cards_sse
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

            for sn in [
                *([changes.spawned_sub_node] if changes.spawned_sub_node is not None else []),
                *changes.spawned_layer_nodes,
                *changes.spawned_audio_derived_nodes,
                *([changes.updated_dubbed_video_node] if changes.updated_dubbed_video_node is not None else []),
                *([changes.updated_group_for_sub] if changes.updated_group_for_sub is not None else []),
                *([changes.updated_group_for_layers] if changes.updated_group_for_layers is not None else []),
                *(
                    [changes.updated_group_for_audio_derived]
                    if changes.updated_group_for_audio_derived is not None
                    else []
                ),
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
        if delivered:
            await acknowledge_sync(db, pending_sync)

        if candidate_cover_url:
            is_pg_cov = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            try:
                if is_pg_cov:
                    import app.orchestration.agent_runner as _ar

                    async with _ar.get_session_factory()() as cov_db:
                        await cov_db.execute(
                            update(Canvas)
                            .where(
                                Canvas.id == canvas_id,
                                or_(Canvas.cover_url.is_(None), Canvas.cover_url == ""),
                            )
                            .values(cover_url=candidate_cover_url)
                        )
                        await cov_db.commit()
                else:
                    await db.execute(
                        update(Canvas)
                        .where(
                            Canvas.id == canvas_id,
                            or_(Canvas.cover_url.is_(None), Canvas.cover_url == ""),
                        )
                        .values(cover_url=candidate_cover_url)
                    )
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

        if (
            changes.updated_layer_group_before is not None
            or changes.updated_subtitle_group_before is not None
            or changes.updated_audio_derived_group_before is not None
        ):
            ret_out = dict(merged_output)
            if changes.updated_layer_group_before is not None:
                ret_out["_updated_layer_group_before"] = changes.updated_layer_group_before
            if changes.updated_subtitle_group_before is not None:
                ret_out["_updated_subtitle_group_before"] = changes.updated_subtitle_group_before
            if changes.updated_audio_derived_group_before is not None:
                ret_out["_updated_audio_derived_group_before"] = changes.updated_audio_derived_group_before
            return ret_out

        return merged_output

    except (NodeLockBusyError, NodeLockLostError) as lock_exc:
        if active_audit_handle is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await active_audit_handle.finish(status="failed", error=lock_exc)
        try:
            await db.rollback()
        except Exception:
            pass
        raise

    except ExecutionCancelledError as exc:
        restored_status: str | None = None
        try:
            await db.rollback()
            fresh_node = await db.scalar(
                select(CanvasNode).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
            )
            if fresh_node is not None and fresh_node.status in (
                "generating",
                "queued",
                "needs_review",
            ):
                restored_status = _reset_cancelled_node_status(fresh_node)
                fresh_node.status = restored_status
                await db.commit()
        except Exception:
            pass
        if restored_status is not None:
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="node.status",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    node_id=node_id,
                    data={
                        "status": restored_status,
                        "progress": 0,
                        "message": str(exc) or "任务已停止",
                    },
                ),
            )
        if active_audit_handle is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await active_audit_handle.finish(status="cancelled", error=exc)
        raise

    except asyncio.CancelledError as c_exc:
        if active_audit_handle is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await active_audit_handle.finish(status="cancelled", error=c_exc)
        updated_failed_cancel = False
        try:
            await db.rollback()
            fresh_node = await db.scalar(
                select(CanvasNode).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
            )
            if fresh_node is not None and fresh_node.status in ("generating", "queued"):
                fresh_node.status = "failed"
                fresh_node.output = {**dict(fresh_node.output or {}), "error": "任务执行超时或被系统取消"}
                flag_modified(fresh_node, "output")
                await db.commit()
                updated_failed_cancel = True
        except Exception:
            pass
        if updated_failed_cancel:
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="node.status",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    node_id=node_id,
                    data={"status": "failed", "error": "任务执行超时或被系统取消"},
                ),
            )
        raise

    except Exception as exc:
        if active_audit_handle is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await active_audit_handle.finish(status="failed", error=exc)
        updated_failed_exc = False
        try:
            await db.rollback()
            fresh_node = await db.scalar(
                select(CanvasNode).where(CanvasNode.id == node_id).execution_options(populate_existing=True)
            )
            if fresh_node is not None and fresh_node.status in ("generating", "queued"):
                fresh_node.status = "failed"
                err_out = {**dict(fresh_node.output or {}), "error": str(exc)}
                fresh_node.output = err_out
                flag_modified(fresh_node, "output")
                await db.commit()
                updated_failed_exc = True
        except Exception:
            pass
        if updated_failed_exc:
            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="node.status",
                    canvas_id=canvas_id,
                    run_id=run_id,
                    node_id=node_id,
                    data={"status": "failed", "error": str(exc)},
                ),
            )
        raise
    finally:
        unwinding_exc = sys.exc_info()[0] is not None
        with contextlib.suppress(Exception):
            audit_stack.close()
        stop_renew.set()
        renew_task.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await renew_task

        async def _release_lock_safe() -> None:
            try:
                await asyncio.wait_for(release_node_lock(node_id, lock_token), timeout=5.0)
            except Exception:
                pass

        cancelled_in_finally: asyncio.CancelledError | None = None
        try:
            await asyncio.shield(_release_lock_safe())
        except asyncio.CancelledError as c_fin:
            cancelled_in_finally = c_fin
        except Exception:
            pass
        if cancelled_in_finally is not None and not unwinding_exc:
            raise cancelled_in_finally


async def _persist_media_result(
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
    max_mirror_bytes: int | None = None,
    pending_assets: list[Asset] | None = None,
    local_copy_path: Path | None = None,
) -> dict[str, Any]:
    """Always mirror vendor/generated media into our configured StorageProvider so URLs never expire."""
    if media_url and media_url.startswith("data:"):
        header, _, b64_payload = media_url.partition(",")
        data_mime = mime_type
        if ";" in header and header.startswith("data:"):
            parsed_m = header[5:].split(";", 1)[0].strip()
            if parsed_m:
                data_mime = parsed_m
        raw_data = await _b64decode_async(b64_payload)
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            content_type=data_mime,
        )
        stored = await upload_media_bytes(storage, raw_data, object_key=key, content_type=data_mime)
    elif media_url:
        mirror_kwargs: dict[str, Any] = {
            "category": f"canvas/{node.canvas_id}",
            "fallback_content_type": (mime_type if mime_type and mime_type != "application/octet-stream" else None),
        }
        if max_mirror_bytes is not None:
            mirror_kwargs["max_bytes"] = max_mirror_bytes
        if local_copy_path is not None:
            mirror_sig = inspect.signature(storage.mirror_from_url).parameters
            if "local_copy_path" in mirror_sig or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in mirror_sig.values()
            ):
                mirror_kwargs["local_copy_path"] = local_copy_path
        stored = await storage.mirror_from_url(media_url, **mirror_kwargs)
    elif media_bytes is not None:
        ext = ".svg" if mime_type == "image/svg+xml" else ".wav" if mime_type == "audio/wav" else None
        filename = f"{node.id}{ext}" if ext else None
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            filename=filename,
            content_type=mime_type,
        )
        stored = await upload_media_bytes(storage, media_bytes, object_key=key, content_type=mime_type)
    else:
        raise RuntimeError("Provider returned neither media_url nor media_bytes.")

    eff_media_type = (media_type_override or node.node_type or "image").strip()
    asset_id = generate_id("ast")
    asset = Asset(
        id=asset_id,
        canvas_id=node.canvas_id,
        media_type=eff_media_type,
        storage_provider=stored.provider,
        object_key=stored.object_key,
        public_url=stored.public_url,
        thumbnail_url=stored.thumbnail_url or stored.public_url,
        mime_type=stored.content_type,
        file_size=stored.size,
        meta={
            "user_id": owner_user_id,
            "source_node_id": node.id,
            "title": node.title or eff_media_type,
            "prompt": prompt[:500],
            "saved": False,
        },
    )
    if pending_assets is not None:
        # Defer `db.add` until the final commit transaction AFTER `fresh_node is None` check
        # so zero PG transactions remain open during vendor downloads/mirroring.
        pending_assets.append(asset)
    else:
        db.add(asset)
        await db.flush()
    return {
        "url": stored.public_url,
        "thumbnail_url": stored.thumbnail_url or stored.public_url,
        "object_key": stored.object_key,
        "mime_type": stored.content_type,
        "size_bytes": stored.size,
        "asset_id": asset_id,
    }
