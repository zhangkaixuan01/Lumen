"""Volcengine Ark Video Generation provider (Seedance 2.5 / 2.5 flash / 2.0) via `AsyncArk`.

Implements Seedance 2.5 multimodal reference, edit, extend, first/last frame generation,
and enforces documented parameter constraints upfront to avoid async task rejections.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.core.config import Settings
from app.providers.base import (
    MediaGenerationResult,
    ProgressCallback,
    VideoGenerationRequest,
    VideoGenProvider,
)
from app.providers.volcengine.client import (
    build_volcengine_ark_client,
    translate_volcengine_error,
)


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("false", "0", "no", "off", "none", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
        return bool(s)
    return bool(val)


class VolcengineVideoProvider(VideoGenProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ark = build_volcengine_ark_client(settings)

    def build_create_kwargs(self, req: VideoGenerationRequest) -> dict[str, Any]:
        """Build `AsyncArk.content_generation.tasks.create` kwargs with Seedance 2.5 guardrails."""
        content: list[dict[str, Any]] = [{"type": "text", "text": req.prompt}]

        has_frame_roles = bool(req.first_frame_url or req.last_frame_url)
        if req.first_frame_url:
            content.append(
                {
                    "type": "image_url",
                    "role": "first_frame",
                    "image_url": {"url": req.first_frame_url},
                }
            )
        if req.last_frame_url:
            content.append(
                {
                    "type": "image_url",
                    "role": "last_frame",
                    "image_url": {"url": req.last_frame_url},
                }
            )

        if not has_frame_roles:
            for img_url in req.reference_image_urls:
                content.append(
                    {
                        "type": "image_url",
                        "role": "reference_image",
                        "image_url": {"url": img_url},
                    }
                )
            for vid_url in req.reference_video_urls:
                content.append(
                    {
                        "type": "video_url",
                        "role": "reference_video",
                        "video_url": {"url": vid_url},
                    }
                )
            for aud_url in req.reference_audio_urls:
                content.append(
                    {
                        "type": "audio_url",
                        "role": "reference_audio",
                        "audio_url": {"url": aud_url},
                    }
                )

        ratio = req.ratio
        duration = req.duration_seconds
        task_type = req.omni_reference_task_type
        has_any_refs = bool(
            req.reference_image_urls or req.reference_video_urls or req.reference_audio_urls
        )

        # Seedance 2.5 mandatory parameter guardrails (prevents InvalidParameter.TaskTypeConstraint)
        if has_frame_roles:
            ratio = "adaptive"
            task_type = None
        elif task_type == "edit":
            if not req.reference_video_urls:
                raise ValueError("Seedance video edit requires at least one reference_video URL.")
            ratio = "adaptive"
            duration = -1
        elif task_type == "extend":
            if not req.reference_video_urls:
                raise ValueError("Seedance video extend requires at least one reference_video URL.")
            ratio = "adaptive"
        elif task_type == "auto" and has_any_refs:
            # Official doc recommendation for omni-reference auto mode
            ratio = "adaptive"
            duration = -1
        elif task_type == "reference" and not has_any_refs:
            # Never emit `omni_reference_task_type="reference"` on pure text-to-video (causes 400 InvalidParameter)
            task_type = None

        extra_body: dict[str, Any] = dict(req.params.get("extra_body", {}))
        if task_type is not None:
            extra_body["omni_reference_task_type"] = task_type
        if req.output_format:
            extra_body["output_format"] = req.output_format

        kwargs: dict[str, Any] = {
            "model": req.model_id,
            "content": content,
            "ratio": ratio,
            "duration": duration,
            "generate_audio": req.generate_audio,
            "return_last_frame": req.return_last_frame,
            "watermark": _parse_bool(req.watermark),
        }
        if req.resolution:
            kwargs["resolution"] = req.resolution
        if req.draft:
            kwargs["draft"] = True
        if extra_body:
            kwargs["extra_body"] = extra_body

        # Forward any other supported SDK kwargs (seed, callback_url, service_tier, tools, etc.)
        for k, v in req.params.items():
            if k == "extra_body":
                continue
            if k == "watermark":
                if v is not None:
                    kwargs["watermark"] = _parse_bool(v)
            else:
                kwargs[k] = v

        return kwargs

    async def generate_video(
        self,
        req: VideoGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
        poll_interval_seconds: float = 10.0,
        timeout_seconds: float = 1800.0,
    ) -> MediaGenerationResult:
        if not self.settings.volcengine_ark_api_key:
            raise RuntimeError("VOLCENGINE_ARK_API_KEY is not configured.")

        if on_progress:
            await on_progress(8, f"正在提交火山方舟 {req.model_id} 视频异步任务...")

        create_kwargs = self.build_create_kwargs(req)
        try:
            created = await self._ark.content_generation.tasks.create(**create_kwargs)
        except Exception as exc:
            friendly = translate_volcengine_error(exc, model_id=req.model_id)
            if friendly is not None:
                raise friendly from exc
            raise
        task_id = str(created.id)

        deadline = time.monotonic() + timeout_seconds
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            await asyncio.sleep(poll_interval_seconds)
            task = None
            for poll_try in range(3):
                try:
                    task = await self._ark.content_generation.tasks.get(task_id=task_id)
                    break
                except Exception:
                    if poll_try == 2:
                        raise
                    await asyncio.sleep(2)
            status = str(getattr(task, "status", ""))

            if status == "succeeded":
                task_content = getattr(task, "content", None)
                video_url = getattr(task_content, "video_url", None) if task_content else None
                if not video_url:
                    raise RuntimeError("Volcengine video task succeeded without video_url")
                if on_progress:
                    await on_progress(90, "视频生成完成，正在转存至对象存储...")
                last_frame_url = (
                    getattr(task_content, "last_frame_url", None) if task_content else None
                )
                mime = "video/quicktime" if req.output_format == "mov" else "video/mp4"
                raw_meta = task.model_dump() if hasattr(task, "model_dump") else {}
                if last_frame_url:
                    raw_meta["last_frame_url"] = last_frame_url
                return MediaGenerationResult(
                    provider=self.provider_name,
                    model_id=req.model_id,
                    media_url=video_url,
                    mime_type=mime,
                    vendor_task_id=task_id,
                    extra_media_urls=[last_frame_url] if last_frame_url else [],
                    metadata=raw_meta,
                )

            if status in ("failed", "cancelled", "expired"):
                err = getattr(task, "error", None) or status
                raise RuntimeError(f"Volcengine video task {task_id} ended with {err}")

            if on_progress:
                est_progress = min(85, 12 + attempt * 3)
                await on_progress(est_progress, f"视频生成中 ({status})...")

        raise TimeoutError(f"Volcengine video task {task_id} timed out after {timeout_seconds}s.")
