"""Canvas write guards and compatible exports for model rules and graph snapshots."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    scrub_cross_user_character_cards as scrub_cross_user_character_cards,
)
from app.agents.character_cards import (
    scrub_cross_user_output as scrub_cross_user_output,
)
from app.agents.character_cards import (
    scrub_cross_user_params as scrub_cross_user_params,
)
from app.agents.character_cards import (
    scrub_cross_user_private_bindings as scrub_cross_user_private_bindings,
)
from app.agents.deps import AgentDeps
from app.agents.model_hints import _ANCHOR_ASSET_KEYWORDS as _ANCHOR_ASSET_KEYWORDS
from app.agents.model_hints import _AUDIO_DURATION_MIN_RE as _AUDIO_DURATION_MIN_RE
from app.agents.model_hints import _AUDIO_DURATION_SEC_RE as _AUDIO_DURATION_SEC_RE
from app.agents.model_hints import _CANDIDATE_EXPLORATION_KEYWORDS as _CANDIDATE_EXPLORATION_KEYWORDS
from app.agents.model_hints import _EXPLICIT_BARE_AUDIO_1_0_RE as _EXPLICIT_BARE_AUDIO_1_0_RE
from app.agents.model_hints import _IMAGE_CUSTOM_SIZE_RE as _IMAGE_CUSTOM_SIZE_RE
from app.agents.model_hints import _IMAGE_CUTOUT_HINT_KEYWORDS as _IMAGE_CUTOUT_HINT_KEYWORDS
from app.agents.model_hints import _NEGATED_AUDIO_1_0_RE as _NEGATED_AUDIO_1_0_RE
from app.agents.model_hints import _NEGATED_AUDIO_1_5_RE as _NEGATED_AUDIO_1_5_RE
from app.agents.model_hints import _NEGATED_ECONOMY_RE as _NEGATED_ECONOMY_RE
from app.agents.model_hints import _NEGATED_HAPPYWAN_RE as _NEGATED_HAPPYWAN_RE
from app.agents.model_hints import _NEGATED_SPOKEN_DIALOGUE_RE as _NEGATED_SPOKEN_DIALOGUE_RE
from app.agents.model_hints import _NEGATED_VOICE_CLONE_MODEL_RE as _NEGATED_VOICE_CLONE_MODEL_RE
from app.agents.model_hints import _PURE_INSTRUMENTAL_OR_SFX_KEYWORDS as _PURE_INSTRUMENTAL_OR_SFX_KEYWORDS
from app.agents.model_hints import _PURE_MUSIC_SFX_NODE_KEYWORDS as _PURE_MUSIC_SFX_NODE_KEYWORDS
from app.agents.model_hints import _QUOTED_DIALOGUE_RE as _QUOTED_DIALOGUE_RE
from app.agents.model_hints import _SEEDREAM_5_0_MAX_PIXELS as _SEEDREAM_5_0_MAX_PIXELS
from app.agents.model_hints import _SPOKEN_DIALOGUE_CUES as _SPOKEN_DIALOGUE_CUES
from app.agents.model_hints import _USER_ECONOMY_KEYWORDS as _USER_ECONOMY_KEYWORDS
from app.agents.model_hints import _USER_QUALITY_KEYWORDS as _USER_QUALITY_KEYWORDS
from app.agents.model_hints import _VIDEO_AUDIO_SYNC_KEYWORDS as _VIDEO_AUDIO_SYNC_KEYWORDS
from app.agents.model_hints import USER_TURN_DELIMITER as USER_TURN_DELIMITER
from app.agents.model_hints import _extract_audio_duration_hint_sec as _extract_audio_duration_hint_sec
from app.agents.model_hints import _extract_duration_int as _extract_duration_int
from app.agents.model_hints import _extract_latest_turn_text as _extract_latest_turn_text
from app.agents.model_hints import append_user_turn_text as append_user_turn_text
from app.agents.model_hints import user_explicitly_named_flagship_model as user_explicitly_named_flagship_model
from app.agents.model_policy import can_downgrade_audio_model as can_downgrade_audio_model
from app.agents.model_policy import can_downgrade_image_model as can_downgrade_image_model
from app.agents.model_policy import can_downgrade_video_model as can_downgrade_video_model
from app.agents.model_policy import clamp_video_params_for_model as clamp_video_params_for_model
from app.agents.model_policy import enforce_economy_tier_model_guard as enforce_economy_tier_model_guard
from app.agents.model_policy import is_voice_clone_audio_model as is_voice_clone_audio_model
from app.agents.model_policy import resolve_seed_audio_1_5_task as resolve_seed_audio_1_5_task
from app.agents.model_policy import sync_video_mode_params as sync_video_mode_params
from app.agents.model_policy import vcl_row_matches_target_audio_model as vcl_row_matches_target_audio_model
from app.agents.model_selection import _POSTER_TYPOGRAPHY_CUES as _POSTER_TYPOGRAPHY_CUES
from app.agents.model_selection import _VOCAL_SONG_LYRICS_CUES as _VOCAL_SONG_LYRICS_CUES
from app.agents.model_selection import resolve_audio_smart_default_with_cards as resolve_audio_smart_default_with_cards
from app.agents.model_selection import resolve_smart_default_node_model as resolve_smart_default_node_model
from app.agents.ops.edge_rules import (
    EDGE_SLOT_SYNONYMS as EDGE_SLOT_SYNONYMS,
)
from app.agents.ops.edge_rules import (
    VALID_EDGE_SLOTS as VALID_EDGE_SLOTS,
)
from app.agents.ops.edge_rules import (
    _is_derived_provenance_edge as _is_derived_provenance_edge,
)
from app.agents.ops.edge_rules import (
    normalize_edge_slot as normalize_edge_slot,
)
from app.agents.ops.event_snapshots import _edge_snapshot as _edge_snapshot
from app.agents.ops.event_snapshots import _node_snapshot as _node_snapshot
from app.agents.ops.event_snapshots import serialize_edge_for_sse as serialize_edge_for_sse
from app.agents.ops.event_snapshots import serialize_node_for_sse as serialize_node_for_sse
from app.core.canvas_values import _as_str_list as _as_str_list
from app.core.canvas_values import _safe_float as _safe_float
from app.core.canvas_values import _safe_int as _safe_int
from app.core.canvas_values import _safe_opt_float as _safe_opt_float
from app.core.events import CanvasEvent
from app.core.model_catalog import _ALL_MODEL_LABELS as _ALL_MODEL_LABELS
from app.core.model_catalog import _ALLOWED_PROVIDER_PREFIXES_BY_MODALITY as _ALLOWED_PROVIDER_PREFIXES_BY_MODALITY
from app.core.model_catalog import _KLING_RATIO_CLAMP_MAP as _KLING_RATIO_CLAMP_MAP
from app.core.model_catalog import _MINIMAX_VOICE_PRESET_IDS as _MINIMAX_VOICE_PRESET_IDS
from app.core.model_catalog import _MODALITY_MODEL_ALIASES as _MODALITY_MODEL_ALIASES
from app.core.model_catalog import _VOLCENGINE_VOICE_PRESET_IDS as _VOLCENGINE_VOICE_PRESET_IDS
from app.core.model_catalog import AUTO_FLAGSHIP_VIDEO_MODEL as AUTO_FLAGSHIP_VIDEO_MODEL
from app.core.model_catalog import DEFAULT_NODE_MODELS as DEFAULT_NODE_MODELS
from app.core.model_catalog import ECONOMY_NODE_MODELS as ECONOMY_NODE_MODELS
from app.core.model_catalog import KLING_ALLOWED_VIDEO_RATIOS as KLING_ALLOWED_VIDEO_RATIOS
from app.core.model_catalog import MEDIA_QUALITY_TIERS as MEDIA_QUALITY_TIERS
from app.core.model_catalog import NODE_MODEL_CATALOG as NODE_MODEL_CATALOG
from app.core.model_catalog import QUALITY_NODE_MODELS as QUALITY_NODE_MODELS
from app.core.model_catalog import VALID_VIDEO_RESOLUTIONS as VALID_VIDEO_RESOLUTIONS
from app.core.model_catalog import format_node_model_label as format_node_model_label
from app.core.model_catalog import get_default_node_model_spec as get_default_node_model_spec
from app.core.model_catalog import get_voice_preset_provider as get_voice_preset_provider
from app.core.model_catalog import normalize_media_tier as normalize_media_tier
from app.core.model_catalog import normalize_node_model_spec as normalize_node_model_spec
from app.core.model_params import is_enabled_param
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.library import WorkflowTemplate

_coerce_param_bool = is_enabled_param

MODALITY_BADGES: dict[str, dict[str, str]] = {
    "text": {"name": "Agent", "role_label": "文案分镜", "color": "#3B82F6"},
    "image": {"name": "Agent", "role_label": "视觉图像", "color": "#F25F6D"},
    "video": {"name": "Agent", "role_label": "动态影像", "color": "#787AF6"},
    "audio": {"name": "Agent", "role_label": "声音设计", "color": "#19B890"},
}

VALID_MODALITIES = ("text", "image", "video", "audio")
VALID_GROUP_COLORS = ("slate", "blue", "emerald", "amber", "violet", "rose")
VALID_PIN_COLORS = ("emerald", "amber", "blue", "purple", "rose")
PIN_COLOR_SYNONYMS: dict[str, str] = {
    "green": "emerald",
    "绿": "emerald",
    "绿色": "emerald",
    "已确认": "emerald",
    "通过": "emerald",
    "yellow": "amber",
    "orange": "amber",
    "黄": "amber",
    "黄色": "amber",
    "橙": "amber",
    "橙色": "amber",
    "待确认": "amber",
    "待定": "amber",
    "cyan": "blue",
    "sky": "blue",
    "蓝": "blue",
    "蓝色": "blue",
    "青": "blue",
    "青色": "blue",
    "参考": "blue",
    "候选": "blue",
    "violet": "purple",
    "magenta": "purple",
    "紫": "purple",
    "紫色": "purple",
    "精选": "purple",
    "重点参考": "purple",
    "red": "rose",
    "pink": "rose",
    "红": "rose",
    "红色": "rose",
    "粉": "rose",
    "粉色": "rose",
    "需修改": "rose",
    "待修改": "rose",
    "待返工": "rose",
    "作废": "rose",
}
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
    "size_bytes",
    "seed",
    "vendor_task_id",
    "is_draft",
    "track_type",
    "track_description",
    "dubbed_video_url",
    "subtitle",
    "subtitle_srt",
    "subtitle_source_srt",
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
)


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


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> bool:
    import app.agents.canvas_ops as _ops_facade

    try:
        await _ops_facade.publish_canvas_event(canvas_id, event)
        return True
    except Exception:
        return False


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
        return (
            f"节点「{node.title or node.id}」已锁定，拒绝修改"
            "（Agent 无权解锁，严禁在 suggest_replies 中提议解锁该节点；"
            "请提示用户自行在节点右键菜单解锁，或新建派生节点修改）"
        )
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
    accessible_team_ids: set[str] | None = None,
) -> bool:
    meta = dict(asset.meta or {})
    if meta.get("deleted_from_library"):
        return False
    if asset.canvas_id and asset.canvas_id == canvas.id:
        return True
    if asset.canvas_id and authorized_canvas_ids and asset.canvas_id in authorized_canvas_ids:
        return True
    owner = meta.get("user_id")
    if requester_user_id and owner == requester_user_id:
        # Match `is_asset_owner`: if `asset.canvas_id` points to a different existing canvas,
        # require current access to `asset_canvas` (prevents revoked team members from pulling
        # team-canvas assets onto a personal canvas).
        if asset.canvas_id and asset_canvas is not None:
            if asset_canvas.space_type == "team":
                if asset_canvas.team_id:
                    if accessible_team_ids is not None:
                        return str(asset_canvas.team_id) in accessible_team_ids
                    return bool(
                        canvas.space_type == "team"
                        and canvas.team_id
                        and str(canvas.team_id) == str(asset_canvas.team_id)
                    )
                return asset_canvas.user_id == requester_user_id
            return asset_canvas.user_id == requester_user_id
        return True
    if (
        asset_canvas is not None
        and canvas.folder_id
        and asset_canvas.folder_id == canvas.folder_id
        and asset_canvas.space_type == canvas.space_type
        and asset_canvas.team_id == canvas.team_id
    ):
        if canvas.space_type == "team":
            if not canvas.team_id:
                return False
            if accessible_team_ids is not None and str(canvas.team_id) not in accessible_team_ids:
                return False
        return True
    if (
        canvas.space_type == "team"
        and bool(canvas.team_id)
        and meta.get("space_type") == "team"
        and bool(meta.get("saved"))
    ):
        if accessible_team_ids is not None and str(canvas.team_id) not in accessible_team_ids:
            return False
        eff_tid = str(meta.get("team_id") or "").strip() or (
            str(asset_canvas.team_id).strip()
            if (asset_canvas is not None and asset_canvas.space_type == "team" and asset_canvas.team_id)
            else ""
        )
        return bool(eff_tid) and str(eff_tid) == str(canvas.team_id)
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
            canvas.space_type == "team" and not canvas.team_id and canvas.user_id and tpl.user_id == canvas.user_id
        )
    return bool(requester_user_id and tpl.user_id == requester_user_id)
