"""Small, URL-free metadata for querying a paid video without rebuilding its input media."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from app.orchestration.video_plan import VideoPlan
from app.providers import VideoGenerationRequest, VideoGenProvider
from app.services.direct_jobs import digest


@dataclass(frozen=True, slots=True, kw_only=True)
class VideoSubmission:
    provider: VideoGenProvider
    request: VideoGenerationRequest
    audit: dict[str, Any]
    video: VideoPlan
    seed: int | None
    draft_id: str | None


# No prompt, inline media, signed URLs, credentials or arbitrary provider parameters.
_FIELDS = (
    "ratio",
    "duration_seconds",
    "resolution",
    "output_format",
    "omni_reference_task_type",
    "generate_audio",
    "return_last_frame",
    "draft",
    "draft_task_id",
    "web_search",
    "watermark",
)
_EXTRA = ("kling_mode", "mode", "sound", "seed", "service_tier")


def snapshot_for(plan: VideoSubmission, task_id: str, prompt: str) -> dict[str, Any]:
    req = plan.request
    return {
        "version": 1,
        "task_id": task_id.strip(),
        "provider": plan.provider.provider_name,
        "model_id": req.model_id,
        "action": plan.audit["action"],
        "prompt_digest": digest(prompt),
        "request": {key: getattr(req, key) for key in _FIELDS},
        "params": {k: v for k, v in req.params.items() if k in _EXTRA and isinstance(v, (str, int, bool))},
        "video_input": bool(req.reference_video_urls),
        "seed": plan.seed,
    }


async def notify_created(
    callback: Callable[..., Awaitable[None]], plan: VideoSubmission, task_id: str, prompt: str
) -> None:
    # Preserve legacy callbacks and fake providers with a one-argument contract.
    try:
        accepts_snapshot = "snapshot" in inspect.signature(callback).parameters
    except (TypeError, ValueError):
        accepts_snapshot = False
    if accepts_snapshot:
        await callback(task_id, snapshot=snapshot_for(plan, task_id, prompt))
    else:
        await callback(task_id)


def poll_inputs(snapshot: dict[str, Any], task_id: str, prompt: str) -> tuple[str, str, dict[str, Any]]:
    if not isinstance(snapshot, dict) or not task_id.strip() or snapshot.get("task_id") != task_id:
        raise ValueError("原视频任务编号不匹配，已停止续查")
    request = snapshot.get("request")
    if (
        snapshot.get("version") != 1
        or not isinstance(request, dict)
        or set(request) != set(_FIELDS)
        or not snapshot.get("provider")
        or not snapshot.get("model_id")
    ):
        raise ValueError("原视频任务信息不完整，已停止续查")
    spec = f"{snapshot['provider']}:{snapshot['model_id']}"
    params = {
        **{k: v for k, v in (snapshot.get("params") or {}).items() if k in _EXTRA},
        **request,
        "duration": request["duration_seconds"],
    }
    # A user's edits made while waiting belong to the next request. Never
    # label a recovered version with those edits or replace the current draft.
    return spec, prompt if digest(prompt) == snapshot.get("prompt_digest") else "", params


def restore_submission(plan: VideoPlan, snapshot: dict[str, Any], prompt: str) -> VideoSubmission:
    provider = plan.provider
    if provider is None or provider.provider_name != snapshot["provider"] or plan.model_id != snapshot["model_id"]:
        raise ValueError("原视频任务所属模型不可用，已停止续查")
    extras = {k: v for k, v in (snapshot.get("params") or {}).items() if k in _EXTRA}
    req = VideoGenerationRequest(model_id=plan.model_id, prompt=prompt, **snapshot["request"], params=extras)
    audit = {
        "category": "video",
        "provider": provider.provider_name,
        "model_id": plan.model_id,
        "action": snapshot["action"],
        "parent_vendor_task_id": req.draft_task_id,
        "params": {
            **extras,
            "duration": req.duration_seconds,
            "ratio": req.ratio,
            "resolution": req.resolution,
            "output_format": req.output_format,
            "generate_audio": req.generate_audio,
            "draft": req.draft,
            "omni_reference_task_type": req.omni_reference_task_type,
            "video_input": bool(snapshot.get("video_input")),
            "watermark": req.watermark,
            "web_search": req.web_search,
        },
    }
    return VideoSubmission(
        provider=provider,
        request=req,
        audit=audit,
        seed=snapshot.get("seed"),
        draft_id=req.draft_task_id,
        video=replace(
            plan,
            resolution=req.resolution or plan.resolution,
            ratio=req.ratio,
            draft=req.draft,
            output_format=req.output_format,
        ),
    )
