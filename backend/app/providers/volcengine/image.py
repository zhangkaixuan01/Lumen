"""Volcengine Ark Image Generation provider (Seedream 5.5 / 5.0 pro / 5.0 flash) via `AsyncArk`.

Supports:
- Text-to-image, single-image editing, and multi-reference generation (up to 10 images)
- Native RGBA transparent background (`background="transparent"`, `output_format="png"`)
- Fine layer decomposition (up to 99 layers + rich text OCR on Seedream 5.5)
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.providers.base import (
    ImageGenerationRequest,
    ImageGenProvider,
    MediaGenerationResult,
    ProgressCallback,
)
from app.providers.volcengine.client import (
    build_volcengine_ark_client,
    translate_volcengine_error,
)

SEEDREAM_SIZE_BY_TIER_AND_RATIO: dict[str, dict[str, str]] = {
    "1K": {
        "1:1": "1024x1024",
        "16:9": "1280x720",
        "9:16": "720x1280",
        "4:3": "1152x864",
        "3:4": "864x1152",
        "3:2": "1248x832",
        "2:3": "832x1248",
        "4:5": "928x1152",
        "21:9": "1512x648",
    },
    "2K": {
        "1:1": "2048x2048",
        "16:9": "2560x1440",
        "9:16": "1440x2560",
        "4:3": "2304x1728",
        "3:4": "1728x2304",
        "3:2": "2496x1664",
        "2:3": "1664x2496",
        "4:5": "1856x2304",
        "21:9": "3024x1296",
    },
    "4K": {
        "1:1": "4096x4096",
        "16:9": "5120x2880",
        "9:16": "2880x5120",
        "4:3": "4608x3456",
        "3:4": "3456x4608",
        "3:2": "4992x3328",
        "2:3": "3328x4992",
        "4:5": "3712x4608",
        "21:9": "6048x2592",
    },
}


def resolve_seedream_pixel_size(size: str | None, ratio: str | None) -> str:
    """Resolve `(size_tier, aspect_ratio)` into Seedream pixel `"WxH"` dimensions.
    Preserves explicit `"WxH"` strings and preserves bare `"2K"` when `ratio` is omitted.
    """
    raw_size = (size or "2K").strip()
    if "x" in raw_size.lower() and any(ch.isdigit() for ch in raw_size):
        return raw_size
    if not ratio:
        return raw_size
    clean_ratio = ratio.strip()
    tier = raw_size.upper()
    if tier in ("720P", "1080P"):
        tier = "1K" if tier == "720P" else "2K"
    if tier not in SEEDREAM_SIZE_BY_TIER_AND_RATIO:
        tier = "2K"
    return SEEDREAM_SIZE_BY_TIER_AND_RATIO[tier].get(clean_ratio, raw_size)


def _format_ark_error(err: Any) -> str:
    if isinstance(err, dict):
        code = str(err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        return f"{code}: {msg}".strip(": ") or str(err)
    code = str(getattr(err, "code", None) or "").strip()
    msg = str(getattr(err, "message", None) or "").strip()
    if code or msg:
        return f"{code}: {msg}".strip(": ")
    return str(err)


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


class VolcengineImageProvider(ImageGenProvider):
    provider_name = "volcengine"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ark = build_volcengine_ark_client(settings)

    def build_request_kwargs(self, req: ImageGenerationRequest) -> dict[str, Any]:
        """Build validated kwargs for `AsyncArk.images.generate`."""
        effective_size = resolve_seedream_pixel_size(req.size, req.ratio)
        kwargs: dict[str, Any] = {
            "model": req.model_id,
            "prompt": req.prompt,
            "size": effective_size,
            "output_format": req.output_format,
            "background": req.background,
            "response_format": "url",
            "watermark": _parse_bool(req.watermark),
        }
        ref_urls = list(req.reference_image_urls)
        if req.mask_image_url:
            if req.mask_image_url in ref_urls:
                ref_urls.remove(req.mask_image_url)
            if len(ref_urls) < 10:
                if ref_urls:
                    ref_urls.insert(1, req.mask_image_url)
                else:
                    ref_urls.append(req.mask_image_url)
        if ref_urls:
            if len(ref_urls) > 10:
                raise ValueError("Seedream supports at most 10 reference images.")
            kwargs["image"] = ref_urls[0] if len(ref_urls) == 1 else ref_urls

        # Transparent RGBA requires PNG output format per Seedream 5.5 docs
        if req.background == "transparent":
            kwargs["output_format"] = "png"

        if req.layer_decomposition:
            kwargs["layer_decomposition"] = True
            if req.layer_decomposition_options:
                kwargs["layer_decomposition_options"] = req.layer_decomposition_options

        # Forward additional model options (seed, optimize_prompt_options, sequential_image_generation, etc.)
        for k, v in req.params.items():
            if k == "watermark":
                if v is not None:
                    kwargs["watermark"] = _parse_bool(v)
            else:
                kwargs[k] = v
        return kwargs

    async def generate_image(
        self,
        req: ImageGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        if not self.settings.volcengine_ark_api_key:
            raise RuntimeError("VOLCENGINE_ARK_API_KEY is not configured.")

        if on_progress:
            await on_progress(15, f"正在调用火山方舟 {req.model_id} 生图...")

        kwargs = self.build_request_kwargs(req)
        try:
            response = await self._ark.images.generate(**kwargs)
        except Exception as exc:
            friendly = translate_volcengine_error(exc, model_id=req.model_id)
            if friendly is not None:
                raise friendly from exc
            raise

        items = (
            response.get("data")
            if isinstance(response, dict)
            else getattr(response, "data", None)
        ) or []
        urls = [
            (item.get("url") if isinstance(item, dict) else getattr(item, "url", None))
            for item in items
        ]
        urls = [u for u in urls if u]
        primary_url = urls[0] if urls else None
        extra_urls = urls[1:] if len(urls) > 1 else []

        if primary_url is None:
            err_details: list[str] = []
            resp_err = (
                response.get("error")
                if isinstance(response, dict)
                else getattr(response, "error", None)
            )
            if resp_err:
                err_details.append(_format_ark_error(resp_err))
            for item in items:
                item_err = (
                    item.get("error") if isinstance(item, dict) else getattr(item, "error", None)
                )
                if item_err:
                    err_details.append(_format_ark_error(item_err))
            if err_details:
                raw_err = f"Volcengine image generation failed: {'; '.join(err_details)}"
                friendly = translate_volcengine_error(RuntimeError(raw_err), model_id=req.model_id)
                if friendly is not None:
                    raise friendly
                raise RuntimeError(raw_err)

        if on_progress:
            await on_progress(85, "图片生成完成，正在转存至对象存储...")

        mime = "image/jpeg" if kwargs.get("output_format") == "jpeg" else "image/png"
        raw_meta = response.model_dump() if hasattr(response, "model_dump") else {}

        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            media_url=primary_url,
            mime_type=mime,
            extra_media_urls=extra_urls,
            metadata=raw_meta,
        )
