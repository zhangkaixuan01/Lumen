"""Pluggable multi-vendor model provider interfaces (LLM / Multimodal Understanding / Image / Video / Audio)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

ProgressCallback = Callable[[int, str], Awaitable[None]]


class VendorPollingTimeoutError(TimeoutError):
    """Raised when an async vendor generation job exhausts its full polling deadline.

    Distinct from transient HTTP/network `TimeoutError` so workers do NOT auto-retry
    a long-running job (risking double-billing or queue starvation) while preserving
    `vendor_task_id` for diagnostics or manual resume.
    """

    def __init__(
        self,
        message: str,
        *,
        vendor_task_id: str | None = None,
        elapsed_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.vendor_task_id = vendor_task_id
        self.elapsed_seconds = elapsed_seconds


def coerce_enum_str(val: Any) -> str:
    """Safely coerce Enum (including Python 3.11+ `class X(str, Enum)`) or arbitrary value to stripped str."""
    if isinstance(val, Enum):
        raw = val.value
        return str("" if raw is None else raw).strip()
    return str(val or "").strip()


@dataclass(frozen=True)
class TextGenerationRequest:
    model_id: str
    prompt: str
    system_prompt: str | None = None
    image_urls: list[str] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)
    audio_urls: list[str] = field(default_factory=list)
    file_ids: list[dict[str, str]] = field(default_factory=list)
    thinking_enabled: bool | None = None
    video_fps: float | None = None
    params: dict[str, Any] = field(default_factory=dict)
    image_detail: str | None = None  # "low" | "high" | "xhigh" | "auto"
    image_pixel_limit: dict[str, int] | None = None


@dataclass(frozen=True)
class TextGenerationResult:
    provider: str
    model_id: str
    text: str
    reasoning: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    vendor_request_id: str | None = None
    finish_reason: str | None = None


@dataclass(frozen=True)
class ImageGenerationRequest:
    model_id: str
    prompt: str
    reference_image_urls: list[str] = field(default_factory=list)
    mask_image_url: str | None = None
    size: str = "2K"
    ratio: str | None = None
    output_format: Literal["png", "jpeg"] = "png"
    background: Literal["auto", "transparent", "opaque"] = "auto"
    watermark: bool = False
    layer_decomposition: bool = False
    layer_decomposition_options: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MediaGenerationResult:
    provider: str
    model_id: str
    # May be a temporary vendor URL (e.g. 24h Ark / 2h OpenSpeech) — caller mirrors to StorageProvider
    media_url: str | None = None
    media_bytes: bytes | None = None
    mime_type: str = "application/octet-stream"
    vendor_task_id: str | None = None
    extra_media_urls: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    vendor_request_id: str | None = None


@dataclass(frozen=True)
class VideoGenerationRequest:
    model_id: str
    prompt: str
    first_frame_url: str | None = None
    last_frame_url: str | None = None
    reference_image_urls: list[str] = field(default_factory=list)
    reference_video_urls: list[str] = field(default_factory=list)
    reference_audio_urls: list[str] = field(default_factory=list)
    ratio: str = "16:9"
    duration_seconds: int = 5
    resolution: str | None = None
    output_format: Literal["mp4", "mov"] = "mp4"
    omni_reference_task_type: Literal["auto", "reference", "edit", "extend"] | None = None
    generate_audio: bool = True
    return_last_frame: bool = False
    draft: bool = False
    draft_task_id: str | None = None
    web_search: bool = False
    watermark: bool = False
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AudioGenerationRequest:
    model_id: str
    text: str
    voice_id: str | None = None
    reference_audio_urls: list[str] = field(default_factory=list)
    reference_image_url: str | None = None
    reference_video_url: str | None = None
    audio_task_type: Literal["generate", "separate", "dubbing"] | None = None
    dubbing_config: dict[str, Any] | None = None
    include_video: bool = False
    audio_format: Literal["wav", "mp3", "pcm", "ogg_opus"] = "mp3"
    sample_rate: int = 44100
    speech_rate: int = 0
    loudness_rate: int = 0
    pitch_rate: int = 0
    enable_subtitle: bool = False
    watermark: bool = False
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ASRTranscriptChunk:
    text: str
    is_final: bool = False
    utterances: list[dict[str, Any]] = field(default_factory=list)
    log_id: str | None = None


class LLMProvider(ABC):
    provider_name: str

    @abstractmethod
    def build_pydantic_ai_model(self, model_id: str) -> Any:
        """Return a PydanticAI-compatible Model object for Agent execution."""

    @abstractmethod
    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        """Direct fast-path text & multimodal understanding (image / video / audio)."""


class ImageGenProvider(ABC):
    provider_name: str

    @abstractmethod
    async def generate_image(
        self,
        req: ImageGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        """Generate or edit images (text-to-image, multi-ref, RGBA, layer decomposition)."""


class VideoGenProvider(ABC):
    provider_name: str

    @abstractmethod
    async def generate_video(
        self,
        req: VideoGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        """Submit & monitor an async video generation / edit / extend job."""


class AudioProvider(ABC):
    provider_name: str

    @abstractmethod
    async def generate_audio(
        self,
        req: AudioGenerationRequest,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> MediaGenerationResult:
        """Generate speech, multi-speaker dialogue, sound effects, or soundtrack."""

    @abstractmethod
    def stream_transcribe(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
    ) -> AsyncIterator[ASRTranscriptChunk]:
        """Bidirectional streaming ASR for real-time hold-space-to-talk on canvas."""
