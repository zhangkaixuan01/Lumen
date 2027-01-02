"""Fields that may leave the author's canvas through a link or another user's copy.

Run after private binding cleanup and media remapping. Unknown JSON fields
stay with their owner, including fields on older versions of a media node.
"""

from typing import Any

from app.services.timeline_spec import (
    TimelineBgmSpec,
    TimelineSfxClip,
    TimelineSpec,
    TimelineSubtitleCue,
    TimelineSubtitleSpec,
    TimelineTransition,
    TimelineVideoClip,
    TimelineVoiceClip,
)


def _fields(names: str = "", **children: Any) -> dict:
    return dict.fromkeys(names.split()) | children


def _project(value: Any, fields: dict) -> dict:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, item in value.items():
        if key not in fields:
            continue
        child = fields[key]
        if item is None:
            result[key] = None
        elif isinstance(child, list):
            if isinstance(item, list):
                result[key] = [_project(entry, child[0]) for entry in item if isinstance(entry, dict)]
        elif child is not None:
            if isinstance(item, dict):
                result[key] = _project(item, child)
        elif isinstance(item, list):
            result[key] = [v for v in item if not isinstance(v, (dict, list))]
        elif not isinstance(item, dict):
            result[key] = item
    return result


# Select schema fields without normalizing old projects, changing revision
# numbers, filling in defaults or rejecting an entire partially edited timeline.
_TIMELINE = {
    **dict.fromkeys(TimelineSpec.model_fields),
    "video_clips": [
        {
            **dict.fromkeys(TimelineVideoClip.model_fields),
            "transition_in": dict.fromkeys(TimelineTransition.model_fields),
        }
    ],
    "voice_clips": [dict.fromkeys(TimelineVoiceClip.model_fields)],
    "sfx_clips": [dict.fromkeys(TimelineSfxClip.model_fields)],
    "bgm": dict.fromkeys(TimelineBgmSpec.model_fields),
    "subtitle": {
        **dict.fromkeys(TimelineSubtitleSpec.model_fields),
        "cues": [dict.fromkeys(TimelineSubtitleCue.model_fields)],
    },
}

_SETTINGS = _fields(
    "shared_public agent_appearance agent_sound generation_mode snap_to_grid allow_node_lock media_tier",
    production_bible=_fields(
        "default_ratio fallback_default_ratio visual_style negative_constraints audio_pacing color_palette "
        "lighting camera_language "
        "safe_zones composition typography texture motion editing_rhythm sound_design medium_anchor "
        "safe_zones_and_specs preset_style_id preset_format_id preset_managed_keys created_at updated_at"
    ),
    character_cards=[
        _fields(
            "id name aliases role_tag description reference_image_urls source_node_ids avatar_url voice_id "
            "voice_model_spec voice_reference_audio_url negative_prompt created_at updated_at"
        )
    ],
)
_PARAMS = _fields(
    "prompt model provider purpose character_ids mode source is_uploaded mime_type source_mime_type source_purpose "
    "ratio aspect_ratio size resolution width height seed duration duration_sec duration_seconds fps n image_count "
    "image_process_mode negative_prompt transparent_bg background cutout prompt_extend prompt_optimizer "
    "optimize_prompt enable_sequential sequential_count sequential_image_generation "
    "layer_decomposition text_recognition "
    "reference_image_urls reference_images reference_videos reference_video_urls reference_audios reference_audio_urls "
    "reference_image_url reference_video_url reference_audio_url first_frame_url last_frame_url first_frame last_frame "
    "return_last_frame video_mode video_input kling_mode omni_reference_task_type reference_video_duration "
    "audio_drive_duration cfg_scale shot_type generate_audio with_audio sound motion watermark draft is_draft "
    "audio_format audio_task_type voice_id voice_type voice speaker voice_reference_audio_url voice_model_spec "
    "text language language_type language_boost emotion speed speed_ratio speech_rate pitch pitch_rate "
    "volume volume_ratio vol loudness_rate sample_rate format output_format lyrics is_instrumental "
    "subtitles custom_subtitle target_language dialogue_enhancement fast_pretreatment studio_action studio_mode "
    "ignore_production_bible web_search thinking_effort reasoning_effort max_tokens max_output_tokens "
    "service_tier media_tier",
    sequential_image_generation_options=_fields("max_images"),
    optimize_prompt_options=_fields("mode"),
    layer_decomposition_options=_fields("layers count max_images text_recognition"),
    timeline_spec=_TIMELINE,
)
_CONFIG = _fields(
    "prompt model model_source source source_node_id purpose is_uploaded character_ids locked pin_color pin_colors "
    "card_color agent_name agent_role agent_color is_group group_color member_node_ids stacked_node_ids "
    "is_playlist is_stack",
    params=_PARAMS,
    timeline_spec=_TIMELINE,
    playlist_clips=[_fields("id title source_node_id url thumbnail_url duration in_sec out_sec width height")],
)
_TIMING = _fields("text word start end start_time begin_time end_time")
_BOX = _fields("absolute relative normalized x y width height")
_OCR = _fields(
    lines=[
        _fields(
            "rotation_angle text",
            unrotated_bounding_box=_BOX,
            runs=[_fields("text", style=_fields("font_size font_family font_weight letter_spacing color"))],
        )
    ]
)
_LAYER = _fields("url name description z_index size", bounding_box=_BOX, text_recognition=_OCR)
_MEDIA = _fields(
    "id version prompt created_at text transcript subtitle_srt subtitle_srt_url url thumbnail_url poster_url "
    "first_frame_url last_frame_url extra_image_urls duration duration_ms duration_sec duration_unit mime_type "
    "model_id seed source is_uploaded is_draft resolution ratio aspect_ratio width height size_bytes fps "
    "has_audio has_audio_signal audio_mismatch "
    "generation_provider purpose operation track_type track_description dubbed_video_url "
    "origin_node_id origin_version origin_unavailable ancestor_node_id ancestor_version ancestor_unavailable "
    "derived_dubbed_video_node_id updated_dubbed_video_node_id derived_from_audio_node_id spawned_subtitle_node_id "
    "spawned_subtitle_edge_id updated_subtitle_group_id updated_layer_group_id updated_audio_derived_group_id "
    "spawned_layer_node_ids spawned_layer_edge_ids spawned_audio_derived_node_ids spawned_audio_derived_edge_ids "
    "has_timeline_spec rendered_revision subtitle_position subtitle_source_srt subtitle_text subtitle_source_srt_url "
    "audio_clip_processed transcript_reference web_search_calls z_index layer_name layer_description output_format",
    subtitle=_fields("timing_error", sentences=[_TIMING], segments=[_TIMING], utterances=[_TIMING]),
    bounding_box=_BOX,
    text_recognition=_OCR,
    layers_manifest=[_LAYER],
    frame_sample=_fields("frame_index pts time_base presentation_sec"),
    frame_request=_fields("which timestamp_sec exact"),
    pause_edit=_fields("original_sec new_sec delta_sec at_sec threshold_db minimum_sec"),
    image_revision=_fields(
        "id version version_id protected_outside", difference=_fields("comparable changed_fraction")
    ),
)
_COPY_MEDIA = _MEDIA | _fields("storage_provider object_key asset_id")
_ACTIVE = _fields("active_version active_version_id versions_count versions_max_version versions_trimmed")
_PUBLIC_OUTPUT = _MEDIA | _ACTIVE | {"versions": [_MEDIA]}
_COPY_OUTPUT = _COPY_MEDIA | _ACTIVE | {"versions": [_COPY_MEDIA | {"timeline_spec": _TIMELINE}]}


def shared_settings(settings: dict) -> dict:
    return _project(settings, _SETTINGS)


def shared_config(config: dict) -> dict:
    result = _project(config, _CONFIG)
    # Only the legacy boolean is public. Audio references can contain private data.
    params = config.get("params") if isinstance(config, dict) else None
    if isinstance(params, dict) and isinstance(params.get("audio"), bool):
        result.setdefault("params", {})["audio"] = params["audio"]
    return result


def shared_output(output: dict, *, clone: bool = False) -> dict:
    return _project(output, _COPY_OUTPUT if clone else _PUBLIC_OUTPUT)


def shared_viewport(viewport: dict) -> dict:
    return _project(viewport, _fields("x y zoom"))


def shared_edge(meta: dict) -> dict:
    return _project(meta, _fields("slot relation auto_dependency"))
