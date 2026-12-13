"""Volcengine Ark Image Generation provider (Seedream 5.5 / 5.0 pro / 5.0 flash) via `AsyncArk`.

Supports:
- Text-to-image, single-image editing, and multi-reference generation (up to 10 images)
- Native RGBA transparent background (`background="transparent"`, `output_format="png"`)
- Fine layer decomposition (up to 99 layers + rich text OCR on Seedream 5.5)
"""

from __future__ import annotations

import contextlib
import inspect
import re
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
    build_volcengine_http_client,
    translate_volcengine_error,
)

SEEDREAM_MIN_PIXELS = 1280 * 720  # 921_600
SEEDREAM_5_0_MAX_PIXELS = 4_624_220
SEEDREAM_5_5_MAX_PIXELS = 2880 * 2880  # 8_294_400
SEEDREAM_4_MAX_PIXELS = 4096 * 4096  # 16_777_216

_ARK_IMAGE_WIRE_MODEL_ALIASES: dict[str, str] = {
    "doubao-seedream-5-0-pro": "doubao-seedream-5-0-pro-260628",
    "doubao-seedream-5-0-flash": "doubao-seedream-5-0-flash-260915",
}

_WXH_RE = re.compile(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$")

SEEDREAM_SIZE_BY_TIER_AND_RATIO: dict[str, dict[str, str]] = {
    "1K": {
        "1:1": "1024x1024",
        "16:9": "1424x800",
        "9:16": "800x1424",
        "4:3": "1152x864",
        "3:4": "864x1152",
        "3:2": "1248x832",
        "2:3": "832x1248",
        "4:5": "928x1152",
        "21:9": "1568x672",
    },
    "1.5K": {
        "1:1": "1536x1536",
        "16:9": "2048x1152",
        "9:16": "1152x2048",
        "4:3": "1792x1344",
        "3:4": "1344x1792",
        "3:2": "1872x1248",
        "2:3": "1248x1872",
        "4:5": "1376x1728",
        "21:9": "2352x1008",
    },
    "2K": {
        "1:1": "2048x2048",
        "16:9": "2816x1584",
        "9:16": "1584x2816",
        "4:3": "2368x1776",
        "3:4": "1776x2368",
        "3:2": "2496x1664",
        "2:3": "1664x2496",
        "4:5": "1856x2304",
        "21:9": "3136x1344",
    },
    # Seedream 5.5 ONLY: every entry strictly <= 8,294,400 px and 16-aligned
    "4K": {
        "1:1": "2880x2880",
        "16:9": "3840x2160",
        "9:16": "2160x3840",
        "4:3": "3264x2448",
        "3:4": "2448x3264",
        "3:2": "3504x2336",
        "2:3": "2336x3504",
        "4:5": "2560x3200",
        "21:9": "4368x1872",
    },
}


def _normalize_image_model_bare(model_id: str | None) -> str:
    raw = (model_id or "").strip()
    if not raw:
        return ""
    return raw.split(":", 1)[1].strip() if ":" in raw else raw


def _resolve_ark_image_model_id(model_id: str) -> str:
    """Resolve bare Seedream 5.0 aliases to versioned Ark Model IDs on the wire."""
    bare = _normalize_image_model_bare(model_id)
    if not bare:
        return bare
    return _ARK_IMAGE_WIRE_MODEL_ALIASES.get(bare.lower(), bare)


def is_seedream_5_5_model(model_id: str | None) -> bool:
    """Identify Seedream 5.5 model IDs and shorthands."""
    bare = _normalize_image_model_bare(model_id).lower().replace("_", "-").replace(".", "-")
    if not bare:
        return False
    return "seedream-5-5" in bare or "seedream5-5" in bare or "5-5-261028" in bare


_is_seedream_5_5_model = is_seedream_5_5_model


def is_seedream_5_0_pro_model(model_id: str | None) -> bool:
    """Identify Seedream 5.0 Pro model IDs."""
    bare = _normalize_image_model_bare(model_id).lower().replace("_", "-").replace(".", "-")
    if not bare:
        return False
    return "seedream-5-0-pro" in bare or "5-0-pro" in bare


def is_seedream_5_0_model(model_id: str | None) -> bool:
    """Identify Seedream 5.0 family model IDs (5.0 Pro / 5.0 Flash / 5.0 Lite)."""
    bare = _normalize_image_model_bare(model_id).lower().replace("_", "-").replace(".", "-")
    if not bare:
        return False
    return (
        "seedream-5-0" in bare
        or "seedream5-0" in bare
        or "5-0-pro" in bare
        or "5-0-flash" in bare
    )


def _is_seedream_4_model(model_id: str | None) -> bool:
    bare = _normalize_image_model_bare(model_id).lower().replace("_", "-").replace(".", "-")
    return "seedream-4" in bare or "seedream4" in bare


def _is_custom_endpoint_model(model_id: str | None) -> bool:
    bare = _normalize_image_model_bare(model_id).lower()
    return bare.startswith("ep-") and len(bare) > 3


def resolve_seedream_pixel_size(
    size: str | None,
    ratio: str | None,
    *,
    model_id: str | None = None,
) -> str:
    """Resolve `(size_tier, aspect_ratio)` into validated Seedream pixel `"WxH"` or tier string.

    - Explicit `"WxH"` strings are validated against model pixel bounds and `[1/16, 16]` aspect ratio.
    - `"4K"` is clamped to `"2K"` on Seedream 5.0 models and resolved to `"2880x2880"` when `ratio`
      is omitted on Seedream 5.5 (Ark Method 1 only accepts `"1K" | "1.5K" | "2K"`).
    """
    raw_size = (size or "2K").strip()
    is_5_0 = is_seedream_5_0_model(model_id)
    is_4_x = _is_seedream_4_model(model_id)

    m_wxh = _WXH_RE.match(raw_size)
    if m_wxh:
        w = int(m_wxh.group(1))
        h = int(m_wxh.group(2))
        if w <= 0 or h <= 0:
            raise ValueError("自定义图片尺寸宽高必须为正整数（格式如 2048x2048）。")
        if w * 16 < h or h * 16 < w:
            raise ValueError(
                f"自定义图片尺寸 {w}x{h} 的宽高比超出 Seedream 支持范围（1/16 至 16）。"
            )
        px = w * h
        if is_4_x:
            max_px = SEEDREAM_4_MAX_PIXELS
            model_hint = "Seedream 4.x（上限 16,777,216 px / 4096×4096）"
        elif is_5_0:
            max_px = SEEDREAM_5_0_MAX_PIXELS
            model_hint = "Seedream 5.0（上限 4,624,220 px / 2K）"
        else:
            max_px = SEEDREAM_5_5_MAX_PIXELS
            model_hint = "Seedream 5.5（上限 8,294,400 px / 2880×2880）"
        if px < SEEDREAM_MIN_PIXELS or px > max_px:
            raise ValueError(
                f"自定义图片尺寸 {w}x{h}（总像素 {px:,}）超出 {model_hint} 允许范围"
                f" [{SEEDREAM_MIN_PIXELS:,}, {max_px:,}]。"
            )
        return f"{w}x{h}"

    tier = raw_size.upper()
    if tier in ("720P", "1080P"):
        tier = "1K" if tier == "720P" else "2K"
    if tier == "4K" and is_5_0:
        tier = "2K"

    clean_ratio = (ratio or "").strip()
    if not clean_ratio or clean_ratio.lower() == "auto":
        if tier == "4K":
            return "4K" if is_4_x else "2880x2880"
        if tier in ("1K", "1.5K", "2K"):
            return tier
        return "2K"

    if tier not in SEEDREAM_SIZE_BY_TIER_AND_RATIO:
        tier = "2K"
    fallback = "2880x2880" if tier == "4K" else tier
    return SEEDREAM_SIZE_BY_TIER_AND_RATIO[tier].get(clean_ratio, fallback)


def _normalize_layer_decomposition_size(size: str | None) -> str:
    raw = (size or "").strip()
    if not raw or raw.lower() == "auto":
        return "auto"
    upper = raw.upper()
    if upper in ("1K", "1.5K", "2K"):
        return upper
    if upper in ("4K", "1080P"):
        return "2K"
    if upper == "720P":
        return "1K"
    return "auto"


def _to_plain_value(val: Any) -> Any:
    if hasattr(val, "model_dump"):
        return val.model_dump()
    if isinstance(val, list):
        return [_to_plain_value(x) for x in val]
    if isinstance(val, dict):
        return {k: _to_plain_value(v) for k, v in val.items()}
    return val


def _extract_item_field(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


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


def _extract_ark_error_code(err: Any) -> str | None:
    raw_code = err.get("code") if isinstance(err, dict) else getattr(err, "code", None)
    if isinstance(raw_code, (str, int)) and not isinstance(raw_code, bool):
        clean = str(raw_code).strip()
        if clean:
            return clean
    return None


def _extract_ark_response_request_id(
    response: Any,
    raw_meta: dict[str, Any] | None = None,
) -> str | None:
    raw_req_id: Any = None
    if isinstance(raw_meta, dict):
        raw_req_id = raw_meta.get("request_id") or raw_meta.get("id")
    if not raw_req_id:
        raw_req_id = (
            response.get("request_id") or response.get("id")
            if isinstance(response, dict)
            else (
                getattr(response, "request_id", None)
                or getattr(response, "id", None)
                or getattr(response, "_request_id", None)
            )
        )
    if not raw_req_id:
        resp_headers = getattr(response, "headers", None)
        if resp_headers is None:
            http_resp = getattr(response, "response", None)
            resp_headers = getattr(http_resp, "headers", None) if http_resp is not None else None
        if resp_headers is not None and hasattr(resp_headers, "get"):
            for hdr in ("x-request-id", "X-Request-Id", "x-tt-logid", "X-Tt-Logid"):
                cand = resp_headers.get(hdr)
                if cand:
                    raw_req_id = cand
                    break
    if isinstance(raw_req_id, (str, int)) and not isinstance(raw_req_id, bool):
        clean = str(raw_req_id).strip()
        if clean:
            return clean
    return None


def _parse_layer_z_index(raw_z: Any) -> int | None:
    if raw_z is None or isinstance(raw_z, bool):
        return None
    try:
        return int(raw_z)
    except (TypeError, ValueError):
        return None


def sort_seedream_layer_items[T](items: list[T]) -> list[T]:
    """Deterministically sort Seedream layer decomposition items by valid integer `z_index`."""
    indexed = list(enumerate(items))
    if any(
        _parse_layer_z_index(_extract_item_field(item, "z_index")) is not None
        for _, item in indexed
    ):
        indexed.sort(
            key=lambda pair: (
                (z_val := _parse_layer_z_index(_extract_item_field(pair[1], "z_index"))) is None,
                z_val or 0,
                pair[0],
            )
        )
    return [item for _, item in indexed]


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
        self._ark: Any = None
        self._ark_http_client: Any = None

    def _get_ark(self) -> Any:
        if self._ark is None:
            self._ark_http_client = build_volcengine_http_client()
            self._ark = build_volcengine_ark_client(
                self.settings, http_client=self._ark_http_client
            )
        return self._ark

    async def aclose(self) -> None:
        ark = self._ark
        ark_http = self._ark_http_client
        self._ark = None
        self._ark_http_client = None
        for cli in (ark, ark_http):
            if cli is None:
                continue
            for mname in ("aclose", "close"):
                fn = getattr(cli, mname, None)
                if callable(fn):
                    with contextlib.suppress(Exception):
                        res = fn()
                        if inspect.isawaitable(res):
                            await res
                    break

    def build_request_kwargs(self, req: ImageGenerationRequest) -> dict[str, Any]:
        """Build strictly validated kwargs for `AsyncArk.images.generate`."""
        wire_model_id = _resolve_ark_image_model_id(req.model_id)
        is_5_5 = is_seedream_5_5_model(req.model_id)
        is_5_0_pro = is_seedream_5_0_pro_model(req.model_id)
        is_5_0 = is_seedream_5_0_model(req.model_id)
        is_4_x = _is_seedream_4_model(req.model_id)
        is_ep = _is_custom_endpoint_model(req.model_id)
        params = req.params or {}

        watermark = (
            _parse_bool(params["watermark"])
            if "watermark" in params and params["watermark"] is not None
            else _parse_bool(req.watermark)
        )
        raw_fmt = params.get("output_format") or req.output_format or "png"
        fmt_low = str(raw_fmt).strip().lower()
        if fmt_low == "jpg":
            fmt_low = "jpeg"
        output_format = fmt_low if fmt_low in ("png", "jpeg") else "png"

        raw_sid = params.get("safety_identifier")
        safety_identifier = str(raw_sid).strip()[:64] if raw_sid is not None else ""

        # --- Branch 1: Layer Decomposition Mode ---
        if req.layer_decomposition:
            ref_urls = [str(u).strip() for u in req.reference_image_urls if str(u or "").strip()]
            if len(ref_urls) != 1:
                raise ValueError(
                    f"图层拆解模式（layer_decomposition）需要且仅支持 1 张 PNG/JPEG 参考图，当前传入了 {len(ref_urls)} 张。"
                )
            kwargs: dict[str, Any] = {
                "model": wire_model_id,
                "image": ref_urls[0],
                "size": _normalize_layer_decomposition_size(req.size),
                "output_format": output_format,
                "response_format": "url",
                "watermark": watermark,
                "layer_decomposition": True,
            }
            clean_prompt = (req.prompt or "").strip()
            if clean_prompt:
                kwargs["prompt"] = clean_prompt

            # Only Seedream 5.5 (or custom ep- endpoint) accepts layer_decomposition_options
            if is_5_5 or is_ep:
                raw_ldo = (
                    req.layer_decomposition_options
                    if isinstance(req.layer_decomposition_options, dict)
                    else params.get("layer_decomposition_options")
                )
                if isinstance(raw_ldo, dict):
                    clean_ldo: dict[str, Any] = {}
                    if "max_images" in raw_ldo and raw_ldo["max_images"] is not None:
                        try:
                            clean_ldo["max_images"] = max(2, min(100, int(raw_ldo["max_images"])))
                        except (TypeError, ValueError):
                            pass
                    if "text_recognition" in raw_ldo and raw_ldo["text_recognition"] is not None:
                        clean_ldo["text_recognition"] = _parse_bool(raw_ldo["text_recognition"])
                    if clean_ldo:
                        kwargs["layer_decomposition_options"] = clean_ldo

            if safety_identifier:
                kwargs["safety_identifier"] = safety_identifier
            return kwargs

        # --- Branch 2: Normal Generation / Editing Mode ---
        effective_size = resolve_seedream_pixel_size(
            req.size,
            req.ratio,
            model_id=req.model_id,
        )
        ref_urls = [str(u).strip() for u in req.reference_image_urls if str(u or "").strip()]
        clean_mask_url = str(req.mask_image_url or "").strip()
        if clean_mask_url:
            ref_urls = [u for u in ref_urls if u != clean_mask_url]
            if len(ref_urls) >= 10:
                raise ValueError(
                    "Seedream supports at most 10 reference images (including mask image)."
                )
            if ref_urls:
                ref_urls.insert(1, clean_mask_url)
            else:
                ref_urls.append(clean_mask_url)
        if len(ref_urls) > 10:
            raise ValueError("Seedream supports at most 10 reference images.")

        raw_bg = params.get("background") if params.get("background") is not None else req.background
        bg_low = str(raw_bg or "auto").strip().lower()
        if bg_low not in ("auto", "transparent", "opaque"):
            bg_low = "auto"

        if is_5_0:
            if bg_low == "auto":
                bg_low = "opaque"
            elif bg_low == "transparent" and len(ref_urls) != 1:
                raise ValueError(
                    "Seedream 5.0 仅支持单张带透明通道 PNG 的透明底图生图；文生透明底或多图抠图请切换 Seedream 5.5。"
                )

        kwargs = {
            "model": wire_model_id,
            "prompt": req.prompt,
            "size": effective_size,
            "response_format": "url",
            "watermark": watermark,
        }
        if not is_4_x:
            kwargs["output_format"] = output_format
            kwargs["background"] = bg_low
        if ref_urls:
            kwargs["image"] = ref_urls[0] if len(ref_urls) == 1 else ref_urls

        # Strict whitelist of supported extra parameters on Seedream 5.x (4.x allows legacy group/stream)
        raw_opt = params.get("optimize_prompt_options")
        if isinstance(raw_opt, dict):
            opt_mode = str(raw_opt.get("mode") or "").strip().lower()
            if opt_mode == "fast":
                kwargs["optimize_prompt_options"] = {
                    "mode": "fast" if (is_5_0_pro or is_4_x) else "standard"
                }
            elif opt_mode == "standard":
                kwargs["optimize_prompt_options"] = {"mode": "standard"}

        if safety_identifier:
            kwargs["safety_identifier"] = safety_identifier

        if is_4_x:
            for legacy_k in (
                "sequential_image_generation",
                "sequential_image_generation_options",
                "stream",
            ):
                if legacy_k in params and params[legacy_k] is not None:
                    kwargs[legacy_k] = params[legacy_k]

        # Enforce PNG output whenever transparent RGBA is requested (MUST run after all param handling)
        if kwargs.get("background") == "transparent":
            kwargs["output_format"] = "png"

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
            response = await self._get_ark().images.generate(**kwargs)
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

        structured_entries: list[dict[str, Any]] = []
        for item in items:
            url = _extract_item_field(item, "url")
            if not url:
                continue
            entry: dict[str, Any] = {"url": str(url)}
            for fld in (
                "z_index",
                "name",
                "description",
                "bounding_box",
                "text_recognition",
                "size",
                "output_format",
                "background",
            ):
                val = _extract_item_field(item, fld)
                if val is not None:
                    entry[fld] = _to_plain_value(val)
            structured_entries.append(entry)

        sorted_layers = (
            sort_seedream_layer_items(structured_entries)
            if req.layer_decomposition
            else structured_entries
        )
        urls = [entry["url"] for entry in sorted_layers]
        primary_url = urls[0] if urls else None
        extra_urls = urls[1:] if len(urls) > 1 else []

        if primary_url is None:
            err_details: list[str] = []
            err_code: str | None = None
            resp_err = (
                response.get("error")
                if isinstance(response, dict)
                else getattr(response, "error", None)
            )
            if resp_err:
                err_details.append(_format_ark_error(resp_err))
                err_code = err_code or _extract_ark_error_code(resp_err)
            for item in items:
                item_err = (
                    item.get("error") if isinstance(item, dict) else getattr(item, "error", None)
                )
                if item_err:
                    err_details.append(_format_ark_error(item_err))
                    err_code = err_code or _extract_ark_error_code(item_err)
            raw_err = (
                f"Volcengine image generation failed: {'; '.join(err_details)}"
                if err_details
                else "Volcengine image generation succeeded without image URL."
            )
            friendly = translate_volcengine_error(RuntimeError(raw_err), model_id=req.model_id)
            err: Exception = friendly if friendly is not None else RuntimeError(raw_err)
            err_req_id = _extract_ark_response_request_id(response)
            if err_req_id:
                try:
                    err.vendor_request_id = err_req_id  # type: ignore[attr-defined]
                except Exception:
                    pass
            if err_code:
                try:
                    err.code = err_code  # type: ignore[attr-defined]
                except Exception:
                    pass
            raise err

        if on_progress:
            await on_progress(85, "图片生成完成，正在转存至对象存储...")

        mime = "image/jpeg" if kwargs.get("output_format") == "jpeg" else "image/png"
        if hasattr(response, "model_dump"):
            raw_meta: dict[str, Any] = response.model_dump()
        elif isinstance(response, dict):
            raw_meta = dict(response)
        else:
            raw_meta = {}
        clean_req_id: str | None = _extract_ark_response_request_id(response, raw_meta)
        if clean_req_id:
            raw_meta["request_id"] = clean_req_id
        if sorted_layers:
            raw_meta["layers"] = sorted_layers

        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            media_url=primary_url,
            mime_type=mime,
            extra_media_urls=extra_urls,
            metadata=raw_meta,
            vendor_request_id=clean_req_id,
        )
