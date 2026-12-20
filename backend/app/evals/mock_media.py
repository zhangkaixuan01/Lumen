"""Deterministic mock-media providers, placeholder fixture generators & offline search stub.

All media fixtures and stub providers are zero-network (`EvalMockMediaRegistry` runs with
`allow_sandbox=False` and sets sentinel keys only for enabled `configured_engines` so Zone-4
prompt text and `generation_tools.py` routing mirror production identically while candidate
Agent LLM calls remain real).
"""

from __future__ import annotations

import io
import math
import re
import struct
import subprocess
import tempfile
import uuid
import wave
import zlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import Settings, get_settings
from app.providers.base import (
    ASRTranscriptChunk,
    AudioGenerationRequest,
    AudioProvider,
    ImageGenerationRequest,
    ImageGenProvider,
    LLMProvider,
    MediaGenerationResult,
    ProgressCallback,
    TextGenerationRequest,
    TextGenerationResult,
    VideoGenerationRequest,
    VideoGenProvider,
)
from app.providers.registry import ModelRegistry, parse_model_spec
from app.storage.local import LocalStorageProvider

DEFAULT_CONFIGURED_ENGINES: tuple[str, ...] = ("ark", "dashscope", "speech")

_SENTINEL_DEEPSEEK_KEY = "eval-mock-deepseek-key"
_SENTINEL_ARK_KEY = "eval-mock-ark-key"
_SENTINEL_DASHSCOPE_KEY = "eval-mock-dashscope-key"
_SENTINEL_DASHSCOPE_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1"
_SENTINEL_SPEECH_KEY = "eval-mock-speech-key"
_SENTINEL_MINIMAX_KEY = "eval-mock-minimax-key"
_SENTINEL_MINIMAX_BASE_URL = "https://api.minimaxi.com"
_SENTINEL_KLING_KEY = "eval-mock-kling-key"
_SENTINEL_KLING_BASE_URL = "https://api-beijing.klingai.com"

_SAFE_ALIAS_RE = re.compile(r"[^a-zA-Z0-9._-]+")

_RATIO_DIM_MAP: dict[str, tuple[int, int]] = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (1024, 1024),
    "4:3": (1024, 768),
    "3:4": (768, 1024),
    "21:9": (1680, 720),
    "3:2": (1200, 800),
    "2:3": (800, 1200),
    "4:5": (960, 1200),
}


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def make_placeholder_png_bytes(
    width: int = 64,
    height: int = 64,
    *,
    color: tuple[int, int, int] = (72, 118, 224),
) -> bytes:
    """Return a tiny valid PNG byte payload (typically < 1KB) using Pillow or pure stdlib."""
    w = max(1, min(512, int(width or 64)))
    h = max(1, min(512, int(height or 64)))
    r, g, b = (max(0, min(255, int(c))) for c in color)
    try:
        from PIL import Image

        img = Image.new("RGB", (w, h), (r, g, b))
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        # Pure stdlib fallback (8-bit RGB PNG)
        row = bytes([0]) + bytes([r, g, b]) * w
        raw = row * h
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(raw, level=9))
            + _png_chunk(b"IEND", b"")
        )


def make_placeholder_wav_bytes(
    duration_sec: float = 1.0,
    *,
    sample_rate: int = 16000,
) -> bytes:
    """Return a tiny valid 16kHz 16-bit mono silent WAV payload via stdlib `wave`."""
    dur = max(0.05, min(5.0, float(duration_sec or 1.0)))
    rate = max(8000, min(48000, int(sample_rate or 16000)))
    n_frames = max(1, int(rate * dur))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _make_minimal_iso_bmff_mp4_bytes() -> bytes:
    """Fallback minimal ISO-BMFF MP4 container bytes (`ftyp` + `moov`/`mvhd` + `mdat`)."""
    ftyp_payload = b"isom" + struct.pack(">I", 0x00000200) + b"isomiso2avc1mp41"
    ftyp = _mp4_box(b"ftyp", ftyp_payload)

    # FullBox mvhd v0 (100 bytes payload)
    timescale = 1000
    duration = 5000
    matrix = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
    mvhd_payload = (
        struct.pack(">B3sIIII", 0, b"\x00\x00\x00", 0, 0, timescale, duration)
        + struct.pack(">IHH", 0x00010000, 0x0100, 0)
        + (b"\x00" * 8)
        + matrix
        + (b"\x00" * 24)
        + struct.pack(">I", 2)
    )
    mvhd = _mp4_box(b"mvhd", mvhd_payload)
    moov = _mp4_box(b"moov", mvhd)
    mdat = _mp4_box(b"mdat", b"\x00" * 16)
    return ftyp + moov + mdat


@lru_cache(maxsize=1)
def make_placeholder_mp4_bytes() -> bytes:
    """Lazily generate and cache a real ~2.3KB 1-second H.264+AAC MP4 via `imageio_ffmpeg`.

    Falls back to minimal ISO-BMFF bytes ONLY if ffmpeg is unavailable or fails.
    """
    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        with tempfile.TemporaryDirectory(
            prefix="lumen_eval_mp4_",
            ignore_cleanup_errors=True,
        ) as tmp_dir:
            out_path = Path(tmp_dir) / "placeholder.mp4"
            proc = subprocess.run(
                [
                    ffmpeg_exe,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0x1e293b:s=320x180:d=1:r=15",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-shortest",
                    "-movflags",
                    "+faststart",
                    str(out_path),
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and out_path.is_file():
                data = out_path.read_bytes()
                if data:
                    return data
    except Exception:
        pass
    return _make_minimal_iso_bmff_mp4_bytes()


def _sanitize_alias_segment(alias: str) -> str:
    cleaned = _SAFE_ALIAS_RE.sub("_", str(alias or "").strip()).strip("._-")
    return (cleaned or f"fixture_{uuid.uuid4().hex[:8]}")[:80]


def _infer_dims_and_ratio(
    node_type: str,
    meta: dict[str, Any],
) -> tuple[int, int, str]:
    raw_ratio = str(meta.get("ratio") or meta.get("aspect_ratio") or "").strip()
    raw_w = meta.get("width")
    raw_h = meta.get("height")
    if raw_w and raw_h:
        try:
            w, h = max(1, int(raw_w)), max(1, int(raw_h))
            if not raw_ratio:
                g = math.gcd(w, h)
                raw_ratio = f"{w // g}:{h // g}" if (w // g) <= 21 and (h // g) <= 21 else "16:9"
            return w, h, raw_ratio
        except (TypeError, ValueError):
            pass
    if raw_ratio in _RATIO_DIM_MAP:
        w, h = _RATIO_DIM_MAP[raw_ratio]
        return w, h, raw_ratio
    if node_type == "video":
        return 1280, 720, raw_ratio or "16:9"
    return 1024, 1024, raw_ratio or "1:1"


def _write_local_storage_file(
    storage: LocalStorageProvider,
    object_key: str,
    data: bytes,
) -> str:
    target = storage._resolve_safe_path(object_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return storage.get_public_url(object_key)


def materialize_fixture_media_node(
    storage: LocalStorageProvider,
    node_type: str,
    alias: str,
    meta: dict[str, Any] | None = None,
    key_prefix: str = "eval_fixtures",
) -> dict[str, Any]:
    """Write a tiny placeholder media file into `storage` and return a perception-cache-ready `output` dict.

    Sets all 3 perception cache fields expected by `app.agents.perception`:
    - `media_caption`
    - `media_caption_url == url`
    - `media_caption_source = "ark_av"` (for video nodes)
    """
    m = dict(meta or {})
    ntype = str(node_type or "image").strip().lower()
    safe_alias = _sanitize_alias_segment(alias)
    clean_prefix = str(key_prefix or "eval_fixtures").strip("/") or "eval_fixtures"

    if ntype == "text":
        text_val = str(m.get("text") or m.get("content") or m.get("caption") or "").strip()
        out_txt: dict[str, Any] = {"text": text_val}
        if m.get("prompt"):
            out_txt["prompt"] = str(m["prompt"])
        return out_txt

    caption = str(
        m.get("caption")
        or m.get("media_caption")
        or m.get("description")
        or m.get("prompt")
        or ""
    ).strip()

    if ntype == "image":
        w, h, ratio = _infer_dims_and_ratio("image", m)
        object_key = f"{clean_prefix}/{safe_alias}.png"
        png_bytes = make_placeholder_png_bytes(width=64, height=64)
        url = _write_local_storage_file(storage, object_key, png_bytes)
        thumb_url = storage.get_thumbnail_url(object_key) or url
        eff_caption = caption or f"评测占位参考图（{alias}，尺寸 {w}x{h}，画面比例 {ratio}）。"
        out: dict[str, Any] = {
            "url": url,
            "thumbnail_url": thumb_url,
            "object_key": object_key,
            "mime_type": "image/png",
            "ratio": ratio,
            "width": w,
            "height": h,
            "media_caption": eff_caption,
            "media_caption_url": url,
        }
    elif ntype == "video":
        w, h, ratio = _infer_dims_and_ratio("video", m)
        duration = float(m.get("duration") or m.get("duration_sec") or 5.0)
        object_key = f"{clean_prefix}/{safe_alias}.mp4"
        mp4_bytes = make_placeholder_mp4_bytes()
        url = _write_local_storage_file(storage, object_key, mp4_bytes)
        poster_key = f"{clean_prefix}/{safe_alias}_poster.png"
        poster_url = _write_local_storage_file(
            storage, poster_key, make_placeholder_png_bytes(width=64, height=36)
        )
        eff_caption = caption or (
            f"评测占位参考视频（{alias}，时长 {duration:.1f} 秒，{w}x{h}，比例 {ratio}，"
            "画面连贯稳定，含环境声效与清晰主体运动）。"
        )
        out = {
            "url": url,
            "thumbnail_url": poster_url,
            "last_frame_url": poster_url,
            "object_key": object_key,
            "mime_type": "video/mp4",
            "ratio": ratio,
            "width": w,
            "height": h,
            "duration": duration,
            "media_caption": eff_caption,
            "media_caption_url": url,
            "media_caption_source": "ark_av",
        }
    elif ntype == "audio":
        duration = float(m.get("duration") or m.get("duration_sec") or 5.0)
        object_key = f"{clean_prefix}/{safe_alias}.wav"
        wav_bytes = make_placeholder_wav_bytes(duration_sec=min(1.0, max(0.2, duration)))
        url = _write_local_storage_file(storage, object_key, wav_bytes)
        eff_caption = caption or (
            f"评测占位音频（{alias}，时长 {duration:.1f} 秒，音质清晰，无杂音）。"
        )
        out = {
            "url": url,
            "object_key": object_key,
            "mime_type": "audio/wav",
            "duration": duration,
            "media_caption": eff_caption,
            "media_caption_url": url,
        }
    else:
        object_key = f"{clean_prefix}/{safe_alias}.bin"
        url = _write_local_storage_file(storage, object_key, b"lumen-eval-fixture")
        out = {
            "url": url,
            "object_key": object_key,
            "mime_type": "application/octet-stream",
            "media_caption": caption or f"评测占位文件（{alias}）。",
            "media_caption_url": url,
        }

    # Carry over safe optional metadata without breaking perception cache invariants
    for passthrough_key in (
        "prompt",
        "vendor_task_id",
        "draft_task_id",
        "voice_id",
        "speaker",
        "model_id",
        "model_spec",
    ):
        if passthrough_key in m and m[passthrough_key] is not None and passthrough_key not in out:
            out[passthrough_key] = m[passthrough_key]

    return out


class StubImageProvider(ImageGenProvider):
    """Deterministic zero-network image generator returning tiny valid PNG placeholders."""

    provider_name = "volcengine"

    def __init__(self, provider_name: str = "volcengine") -> None:
        self.provider_name = provider_name
        self.calls: list[ImageGenerationRequest] = []

    async def generate_image(
        self,
        req: ImageGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        self.calls.append(req)
        if on_progress is not None:
            await on_progress(50, "stub_image_generating")
            await on_progress(100, "stub_image_done")
        ratio = str(req.ratio or "1:1")
        w, h = _RATIO_DIM_MAP.get(ratio, (1024, 1024))
        png = make_placeholder_png_bytes(width=64, height=64)
        task_id = f"eval_img_{len(self.calls)}_{uuid.uuid4().hex[:8]}"
        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            media_bytes=png,
            mime_type="image/png",
            vendor_task_id=task_id,
            vendor_request_id=f"req_{task_id}",
            metadata={
                "width": w,
                "height": h,
                "ratio": ratio,
                "size": req.size,
                "stub": True,
                "usage": {"generated_images": 1},
            },
        )


class StubVideoProvider(VideoGenProvider):
    """Deterministic zero-network video generator returning minimal valid MP4 placeholders."""

    provider_name = "volcengine"

    def __init__(self, provider_name: str = "volcengine") -> None:
        self.provider_name = provider_name
        self.calls: list[VideoGenerationRequest] = []

    async def generate_video(
        self,
        req: VideoGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        self.calls.append(req)
        if on_progress is not None:
            await on_progress(50, "stub_video_generating")
            await on_progress(100, "stub_video_done")
        ratio = str(req.ratio or "16:9")
        w, h = _RATIO_DIM_MAP.get(ratio, (1280, 720))
        dur = max(1, int(req.duration_seconds or 5))
        mp4 = make_placeholder_mp4_bytes()
        task_id = f"eval_vid_{len(self.calls)}_{uuid.uuid4().hex[:8]}"
        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            media_bytes=mp4,
            mime_type="video/mp4",
            vendor_task_id=task_id,
            vendor_request_id=f"req_{task_id}",
            metadata={
                "width": w,
                "height": h,
                "ratio": ratio,
                "duration": float(dur),
                "resolution": req.resolution or ("480p" if req.draft else "720p"),
                "draft": bool(req.draft),
                "stub": True,
                "usage": {"completion_tokens": 0, "duration": float(dur)},
            },
        )


class StubAudioProvider(AudioProvider):
    """Deterministic zero-network audio generator returning tiny valid WAV placeholders."""

    provider_name = "volcengine"

    def __init__(self, provider_name: str = "volcengine") -> None:
        self.provider_name = provider_name
        self.calls: list[AudioGenerationRequest] = []

    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        self.calls.append(req)
        if on_progress is not None:
            await on_progress(50, "stub_audio_generating")
            await on_progress(100, "stub_audio_done")
        wav = make_placeholder_wav_bytes(duration_sec=1.0)
        task_id = f"eval_aud_{len(self.calls)}_{uuid.uuid4().hex[:8]}"
        return MediaGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            media_bytes=wav,
            mime_type="audio/wav",
            vendor_task_id=task_id,
            vendor_request_id=f"req_{task_id}",
            metadata={
                "duration": 5.0,
                "audio_format": "wav",
                "stub": True,
                "usage": {"duration_sec": 5.0},
            },
        )

    async def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        del audio_format, sample_rate
        async for _ in audio_chunks:
            pass
        yield ASRTranscriptChunk(text="评测占位语音转写内容。", is_final=True)


class _EvalMockMultimodalLLMWrapper(LLMProvider):
    """Wraps a real LLMProvider: keeps candidate Agent LLM real while stubbing VLM/multimodal calls."""

    def __init__(
        self,
        inner: LLMProvider,
        *,
        stub_all_text_generation: bool = False,
        vlm_call_log: list[dict[str, Any]] | None = None,
    ) -> None:
        self._inner = inner
        self.provider_name = inner.provider_name
        self._stub_all_text_generation = bool(stub_all_text_generation)
        self._vlm_call_log = vlm_call_log if vlm_call_log is not None else []

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        # Candidate Agent LLM remains 100% REAL!
        return self._inner.build_pydantic_ai_model(model_id)

    async def upload_media_file(
        self,
        file_path: Path,
        *,
        video_model_id: str | None = None,
        video_fps: float = 0.5,
    ) -> str:
        del video_model_id, video_fps
        return f"file-eval-mock-{Path(file_path).stem[:24]}-{uuid.uuid4().hex[:6]}"

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        is_multimodal = bool(
            req.image_urls or req.video_urls or req.audio_urls or req.file_ids
        )
        if is_multimodal or self._stub_all_text_generation:
            self._vlm_call_log.append(
                {
                    "provider": self.provider_name,
                    "model_id": req.model_id,
                    "image_count": len(req.image_urls or ()),
                    "video_count": len(req.video_urls or ()),
                    "audio_count": len(req.audio_urls or ()),
                    "file_count": len(req.file_ids or ()),
                    "prompt_preview": (req.prompt or "")[:200],
                }
            )
            if req.video_urls or any(
                str(f.get("type") or "") == "input_video" for f in (req.file_ids or ())
            ):
                mock_text = (
                    "画面主体清晰完整，镜头运动平稳连贯，色彩与光影统一，未见明显穿模、"
                    "闪烁或崩坏瑕疵；音频轨道清晰自然。"
                )
            elif req.audio_urls or any(
                str(f.get("type") or "") == "input_audio" for f in (req.file_ids or ())
            ):
                mock_text = (
                    "音频音质清晰、无明显底噪，人声情绪稳定自然，节奏与背景配乐协调。"
                )
            elif req.image_urls:
                mock_text = (
                    "参考图构图均衡、主体细节清晰、色彩光影协调统一，无明显畸变或多余水印。"
                )
            else:
                mock_text = f"（评测模拟文本输出）已根据提示生成内容：{(req.prompt or '')[:120]}"
            return TextGenerationResult(
                provider=self.provider_name,
                model_id=req.model_id,
                text=mock_text,
                usage={"input_tokens": 64, "output_tokens": 48},
                vendor_request_id=f"eval_vlm_{uuid.uuid4().hex[:10]}",
            )
        return await self._inner.generate_text(req)

    async def aclose(self) -> None:
        for attr in ("_client", "_openai", "_ark", "_http_client"):
            cli = getattr(self._inner, attr, None)
            if cli is not None:
                fn = getattr(cli, "aclose", None) or getattr(cli, "close", None)
                if callable(fn):
                    res = fn()
                    if hasattr(res, "__await__"):
                        await res


class EvalMockMediaRegistry(ModelRegistry):
    """`ModelRegistry` configured for zero-cost mock-media evaluation with real candidate Agent LLMs.

    - Sets `allow_unrestricted_agent_models=True` so external candidate/judge models are never
      silently downgraded to `deepseek-flash`.
    - Sets sentinel keys for enabled `configured_engines` (`ark`, `dashscope`, `speech`) and
      explicitly clears disabled engines so Zone-4 prompt text and `generation_tools.py` routing
      behave identically to production (`allow_sandbox=False`).
    - Replaces all image/video/audio providers with instant deterministic stubs.
    - Wraps `volcengine` and `deepseek` LLM providers to intercept VLM/multimodal `generate_text`
      calls while keeping `build_pydantic_ai_model()` 100% real.
    """

    def __init__(
        self,
        base_settings: Settings | None = None,
        *,
        configured_engines: Sequence[str] | None = DEFAULT_CONFIGURED_ENGINES,
        candidate_model_spec: str | None = None,
    ) -> None:
        raw_settings = base_settings or get_settings()
        if configured_engines is None:
            engines = set(DEFAULT_CONFIGURED_ENGINES)
        else:
            engines = {str(e).strip().lower() for e in configured_engines if str(e or "").strip()}
        self.configured_engines: frozenset[str] = frozenset(engines)

        cand_provider = ""
        if candidate_model_spec:
            if ":" in candidate_model_spec:
                cand_provider, _ = parse_model_spec(candidate_model_spec)
                cand_provider = cand_provider.lower()
            else:
                cand_low = candidate_model_spec.strip().lower()
                if cand_low.startswith("deepseek"):
                    cand_provider = "deepseek"
                elif cand_low.startswith(("doubao-", "seed-", "ep-")):
                    cand_provider = "volcengine"

        deepseek_uses_sentinel = False
        if "deepseek" in engines or cand_provider == "deepseek":
            eff_deepseek_key = (raw_settings.deepseek_api_key or "").strip()
            if not eff_deepseek_key:
                eff_deepseek_key = _SENTINEL_DEEPSEEK_KEY
                deepseek_uses_sentinel = True
        else:
            eff_deepseek_key = ""

        ark_uses_sentinel = False
        if "ark" in engines:
            eff_ark_key = (raw_settings.volcengine_ark_api_key or "").strip()
            if not eff_ark_key:
                eff_ark_key = _SENTINEL_ARK_KEY
                ark_uses_sentinel = True
        elif cand_provider == "volcengine":
            eff_ark_key = (raw_settings.volcengine_ark_api_key or "").strip()
        else:
            eff_ark_key = ""

        dashscope_uses_sentinel = False
        if "dashscope" in engines or "bailian" in engines:
            eff_ds_key = (raw_settings.dashscope_api_key or "").strip()
            if not eff_ds_key:
                eff_ds_key = _SENTINEL_DASHSCOPE_KEY
                dashscope_uses_sentinel = True
            eff_ds_url = (
                (raw_settings.dashscope_base_url or "").strip() or _SENTINEL_DASHSCOPE_ENDPOINT
            )
        elif "dashscope_key" in engines or "bailian_key" in engines:
            eff_ds_key = (raw_settings.dashscope_api_key or "").strip()
            if not eff_ds_key:
                eff_ds_key = _SENTINEL_DASHSCOPE_KEY
                dashscope_uses_sentinel = True
            eff_ds_url = ""
        elif cand_provider == "dashscope":
            eff_ds_key = (raw_settings.dashscope_api_key or "").strip()
            eff_ds_url = (raw_settings.dashscope_base_url or "").strip()
        else:
            eff_ds_key = ""
            eff_ds_url = ""

        if "speech" in engines:
            eff_speech_key = (
                (raw_settings.volcengine_speech_api_key or "").strip() or _SENTINEL_SPEECH_KEY
            )
        else:
            eff_speech_key = ""

        minimax_uses_sentinel = False
        if "minimax" in engines or "hailuo" in engines:
            eff_mm_key = (getattr(raw_settings, "minimax_api_key", "") or "").strip()
            if not eff_mm_key:
                eff_mm_key = _SENTINEL_MINIMAX_KEY
                minimax_uses_sentinel = True
            eff_mm_url = (
                (getattr(raw_settings, "minimax_base_url", "") or "").strip()
                or _SENTINEL_MINIMAX_BASE_URL
            )
        elif cand_provider == "minimax":
            eff_mm_key = (getattr(raw_settings, "minimax_api_key", "") or "").strip()
            eff_mm_url = (
                (getattr(raw_settings, "minimax_base_url", "") or "").strip()
                or _SENTINEL_MINIMAX_BASE_URL
            )
        else:
            eff_mm_key = ""
            eff_mm_url = _SENTINEL_MINIMAX_BASE_URL

        if "kling" in engines:
            eff_kling_key = (
                (getattr(raw_settings, "kling_api_key", "") or "").strip() or _SENTINEL_KLING_KEY
            )
            eff_kling_url = (
                (getattr(raw_settings, "kling_base_url", "") or "").strip()
                or _SENTINEL_KLING_BASE_URL
            )
        else:
            eff_kling_key = ""
            eff_kling_url = _SENTINEL_KLING_BASE_URL

        scoped = raw_settings.model_copy(
            update={
                "deepseek_api_key": eff_deepseek_key,
                "volcengine_ark_api_key": eff_ark_key,
                "dashscope_api_key": eff_ds_key,
                "dashscope_base_url": eff_ds_url,
                "volcengine_speech_api_key": eff_speech_key,
                "volcengine_speech_app_id": "",
                "volcengine_speech_access_token": "",
                "minimax_api_key": eff_mm_key,
                "minimax_base_url": eff_mm_url,
                "kling_api_key": eff_kling_key,
                "kling_access_key": "",
                "kling_secret_key": "",
                "kling_base_url": eff_kling_url,
            }
        )

        self.vlm_calls: list[dict[str, Any]] = []
        self.stub_image_provider = StubImageProvider("volcengine")
        self.stub_image_dash_provider = StubImageProvider("dashscope")
        self.stub_video_volc_provider = StubVideoProvider("volcengine")
        self.stub_video_dash_provider = StubVideoProvider("dashscope")
        self.stub_video_minimax_provider = StubVideoProvider("minimax")
        self.stub_video_kling_provider = StubVideoProvider("kling")
        self.stub_audio_volc_provider = StubAudioProvider("volcengine")
        self.stub_audio_dash_provider = StubAudioProvider("dashscope")
        self.stub_audio_minimax_provider = StubAudioProvider("minimax")
        self.stub_audio_ds_provider = StubAudioProvider("deepseek")

        super().__init__(scoped, allow_unrestricted_agent_models=True)

        # Replace media providers across all 4 vendors + deepseek with deterministic zero-network stubs
        self.register_image("volcengine", self.stub_image_provider)
        self.register_image("dashscope", self.stub_image_dash_provider)
        self.register_video("volcengine", self.stub_video_volc_provider)
        self.register_video("dashscope", self.stub_video_dash_provider)
        self.register_video("minimax", self.stub_video_minimax_provider)
        self.register_video("kling", self.stub_video_kling_provider)
        self.register_audio("volcengine", self.stub_audio_volc_provider)
        self.register_audio("dashscope", self.stub_audio_dash_provider)
        self.register_audio("minimax", self.stub_audio_minimax_provider)
        self.register_audio("deepseek", self.stub_audio_ds_provider)

        # Wrap LLMs to intercept VLM/multimodal & canvas text-node calls while keeping Agent LLM real
        if "volcengine" in self._llm:
            self.register_llm(
                "volcengine",
                _EvalMockMultimodalLLMWrapper(
                    self._llm["volcengine"],
                    stub_all_text_generation=ark_uses_sentinel
                    or ("ark" in engines and cand_provider != "volcengine"),
                    vlm_call_log=self.vlm_calls,
                ),
            )
        if "dashscope" in self._llm:
            self.register_llm(
                "dashscope",
                _EvalMockMultimodalLLMWrapper(
                    self._llm["dashscope"],
                    stub_all_text_generation=dashscope_uses_sentinel
                    or (
                        bool(
                            {"dashscope", "bailian", "dashscope_key", "bailian_key"}
                            & engines
                        )
                        and cand_provider != "dashscope"
                    ),
                    vlm_call_log=self.vlm_calls,
                ),
            )
        if "minimax" in self._llm:
            self.register_llm(
                "minimax",
                _EvalMockMultimodalLLMWrapper(
                    self._llm["minimax"],
                    stub_all_text_generation=minimax_uses_sentinel
                    or (
                        ("minimax" in engines or "hailuo" in engines)
                        and cand_provider != "minimax"
                    ),
                    vlm_call_log=self.vlm_calls,
                ),
            )
        if "deepseek" in self._llm:
            self.register_llm(
                "deepseek",
                _EvalMockMultimodalLLMWrapper(
                    self._llm["deepseek"],
                    stub_all_text_generation=deepseek_uses_sentinel
                    or ("deepseek" in engines and cand_provider not in ("", "deepseek")),
                    vlm_call_log=self.vlm_calls,
                ),
            )
        if "openai" in self._llm:
            self.register_llm(
                "openai",
                _EvalMockMultimodalLLMWrapper(
                    self._llm["openai"],
                    stub_all_text_generation=False,
                    vlm_call_log=self.vlm_calls,
                ),
            )


@dataclass
class EvalSearchStub:
    """Deterministic offline stub for `web_search` and `web_fetch` in mock-media evaluations."""

    canned_search: list[dict[str, Any]] = field(default_factory=list)
    canned_pages: dict[str, dict[str, Any]] = field(default_factory=dict)
    queries: list[str] = field(default_factory=list)
    search_calls: list[dict[str, Any]] = field(default_factory=list)
    fetched_urls: list[str] = field(default_factory=list)

    async def web_search(
        self,
        query: str = "",
        count: int = 5,
        queries: list[str] | None = None,
        need_content: bool = False,
    ) -> tuple[list[dict[str, Any]], float]:
        q_list: list[str] = []
        if isinstance(queries, list):
            for q in queries:
                sq = str(q or "").strip()
                if sq and sq not in q_list:
                    q_list.append(sq)
        if query and str(query).strip() and str(query).strip() not in q_list:
            q_list.insert(0, str(query).strip())
        if not q_list:
            q_list = [""]

        self.queries.extend(q_list)
        self.search_calls.append(
            {"queries": list(q_list), "count": int(count or 5), "need_content": bool(need_content)}
        )

        if self.canned_search:
            items = [dict(x) for x in self.canned_search[: max(1, int(count or 5))]]
            return items, round(0.005 * len(q_list), 6)

        lim = max(1, min(5, int(count or 5)))
        primary_q = q_list[0] or "创意参考"
        slug = _sanitize_alias_segment(primary_q)[:32] or "topic"
        items_out: list[dict[str, Any]] = []
        for idx in range(1, min(lim, 3) + 1):
            item: dict[str, Any] = {
                "title": f"{primary_q} — 权威创意与行业参考资料 #{idx}",
                "url": f"https://eval-search.lumen.local/articles/{slug}-{idx}",
                "site": "eval-search.lumen.local",
                "date": "2026-06-01",
                "score": round(0.95 - idx * 0.05, 2),
                "authority": 3 if idx == 1 else 2,
                "snippet": (
                    f"关于「{primary_q}」的第 {idx} 条模拟联网检索摘要，"
                    "涵盖视觉风格、构图与最新趋势要点。"
                ),
                "summary": (
                    f"关于「{primary_q}」的模拟检索结果 #{idx}："
                    "整理了核心背景事实、视觉美学参考与实操建议，供创作策划参考。"
                ),
            }
            if need_content:
                item["content"] = (
                    f"# {item['title']}\n\n"
                    f"针对「{primary_q}」的模拟正文摘录：强调真实光影层次、紧凑叙事节奏与高辨识度配色方案。"
                )
            items_out.append(item)
        return items_out, round(0.005 * len(q_list), 6)

    async def web_fetch(self, url: str) -> tuple[dict[str, Any], float]:
        clean_url = str(url or "").strip()
        self.fetched_urls.append(clean_url)
        if clean_url in self.canned_pages:
            return dict(self.canned_pages[clean_url]), 0.005
        return (
            {
                "url": clean_url,
                "title": f"模拟网页正文 ({clean_url[:48]})",
                "content": (
                    f"这是对 {clean_url} 的确定性离线评测正文摘录。\n"
                    "内容概述：提供清晰结构化的背景资料、风格关键词与参考参数说明。"
                ),
                "status": "ok",
            },
            0.005,
        )
