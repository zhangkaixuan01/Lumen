"""Central ModelRegistry resolving '<provider>:<model_id>' across all modalities & vendors."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import OrderedDict, deque
from functools import lru_cache
from typing import Any, Literal

from app.core.config import Settings, get_settings
from app.providers.base import (
    AudioProvider,
    ImageGenProvider,
    LLMProvider,
    VideoGenProvider,
)
from app.providers.dashscope import DashScopeVideoProvider
from app.providers.dashscope.audio import (
    DashScopeAudioProvider,
    is_dashscope_voice_clone_model,
    normalize_dashscope_audio_model_id,
)
from app.providers.deepseek import DeepSeekAudioProvider, DeepSeekLLMProvider
from app.providers.openai_compat import OpenAICompatLLMProvider
from app.providers.volcengine import (
    VolcengineAudioProvider,
    VolcengineImageProvider,
    VolcengineLLMProvider,
    VolcengineVideoProvider,
)
from app.providers.volcengine.audio import (
    is_seed_audio_1_5_model,
    is_seed_icl_2_0_model,
    normalize_seed_audio_1_5_model_id,
    normalize_seed_icl_2_0_model_id,
)

Modality = Literal["agent", "llm", "vlm", "audio_understanding", "image", "video", "audio"]

ALLOWED_AGENT_SPECS: set[str] = {
    "deepseek:deepseek-v4-pro",
    "deepseek:deepseek-flash",
}

logger = logging.getLogger(__name__)


def _current_loop_id() -> int | None:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return None


async def _close_client_safely(obj: Any) -> None:
    if obj is None:
        return
    for method_name in ("aclose", "close"):
        fn = getattr(obj, method_name, None)
        if callable(fn):
            try:
                res = fn()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.debug("Ignored error closing evicted provider client %r: %s", obj, exc)
            return


def parse_model_spec(spec: str) -> tuple[str, str]:
    """Split '<provider>:<model_id>' into (provider, model_id)."""
    if ":" not in spec:
        raise ValueError(
            f"Invalid model spec {spec!r}. Expected '<provider>:<model_id>', "
            "e.g. 'volcengine:doubao-1-5-pro-32k'."
        )
    provider, model_id = spec.split(":", 1)
    return provider.strip(), model_id.strip()


class ModelRegistry:
    """Configuration-driven registry supporting Volcengine first and arbitrary future vendors."""

    def __init__(
        self,
        settings: Settings,
        *,
        allow_unrestricted_agent_models: bool = False,
    ) -> None:
        self.settings = settings
        self.allow_unrestricted_agent_models = bool(allow_unrestricted_agent_models)
        self._llm: dict[str, LLMProvider] = {}
        self._image: dict[str, ImageGenProvider] = {}
        self._video: dict[str, VideoGenProvider] = {}
        self._audio: dict[str, AudioProvider] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        # 1. Official DeepSeek Responses API + Cloud TTS/ASR
        self.register_llm("deepseek", DeepSeekLLMProvider(self.settings))
        self.register_audio("deepseek", DeepSeekAudioProvider(self.settings))

        # 2. Volcengine (Media node generation: Text / Seedream Image / Seedance Video / Seed Audio)
        self.register_llm("volcengine", VolcengineLLMProvider(self.settings))
        self.register_image("volcengine", VolcengineImageProvider(self.settings))
        self.register_video("volcengine", VolcengineVideoProvider(self.settings))
        self.register_audio("volcengine", VolcengineAudioProvider(self.settings))

        # 3. Alibaba Cloud Bailian / DashScope (HappyWan video + Qwen3-TTS-VC / CosyVoice v3 audio)
        self.register_video("dashscope", DashScopeVideoProvider(self.settings))
        if (self.settings.dashscope_api_key or "").strip():
            self.register_audio("dashscope", DashScopeAudioProvider(self.settings))

        # 4. Generic OpenAI-compatible provider (extensible to OpenAI / Gemini / etc.)
        self.register_llm(
            "openai",
            OpenAICompatLLMProvider(
                provider_name="openai",
                api_key=self.settings.openai_api_key,
                base_url=self.settings.openai_base_url,
            ),
        )

    def register_llm(self, name: str, provider: LLMProvider) -> None:
        self._llm[name] = provider

    def register_image(self, name: str, provider: ImageGenProvider) -> None:
        self._image[name] = provider

    def register_video(self, name: str, provider: VideoGenProvider) -> None:
        self._video[name] = provider

    def register_audio(self, name: str, provider: AudioProvider) -> None:
        self._audio[name] = provider

    def default_spec(self, modality: Modality) -> str:
        mapping = {
            "agent": self.settings.default_agent_model,
            "llm": self.settings.default_llm_model,
            "vlm": self.settings.default_vlm_model,
            "audio_understanding": self.settings.default_audio_understanding_model,
            "image": self.settings.default_image_model,
            "video": self.settings.default_video_model,
            "audio": self.settings.default_audio_model,
        }
        return mapping[modality]

    def resolve_agent_llm(self, spec: str | None = None) -> tuple[LLMProvider, str]:
        """Resolve the Agent base LLM (defaults to official DeepSeek `deepseek-flash`)."""
        normalized = (spec or "").strip()
        if normalized in ("deepseek-v4-pro", "deepseek-flash"):
            normalized = f"deepseek:{normalized}"
        if self.allow_unrestricted_agent_models and normalized:
            if ":" not in normalized:
                raise ValueError(f"Unsupported agent LLM model spec: {normalized}")
            prov_name, model_id = parse_model_spec(normalized)
            prov_name = prov_name.lower()
            if (
                prov_name not in {"deepseek", "volcengine", "openai"}
                or prov_name not in self._llm
                or not model_id
            ):
                raise ValueError(f"Unsupported agent LLM model spec: {normalized}")
            return self._llm[prov_name], model_id
        if normalized not in ALLOWED_AGENT_SPECS:
            normalized = self.default_spec("agent")
        return self.resolve_llm(normalized)

    def resolve_llm(self, spec: str | None = None) -> tuple[LLMProvider, str]:
        eff_spec = (spec or "").strip()
        if eff_spec and ":" not in eff_spec:
            from app.agents.ops.serializers import normalize_node_model_spec

            norm, _ = normalize_node_model_spec("text", eff_spec)
            if norm:
                eff_spec = norm
        provider_name, model_id = parse_model_spec(eff_spec or self.default_spec("llm"))
        provider = self._llm.get(provider_name)
        if provider is None:
            raise ValueError(f"Unknown LLM provider {provider_name!r}. Registered: {list(self._llm)}")
        return provider, model_id

    def resolve_vlm(self, spec: str | None = None) -> tuple[LLMProvider, str]:
        """Resolve the native multimodal VLM (defaults to `settings.default_vlm_model`, e.g. Seed 2.1 Pro)."""
        return self.resolve_llm((spec or "").strip() or self.default_spec("vlm"))

    def resolve_image(self, spec: str | None = None) -> tuple[ImageGenProvider, str]:
        eff_spec = (spec or "").strip()
        if eff_spec and ":" not in eff_spec:
            from app.agents.ops.serializers import normalize_node_model_spec

            norm, _ = normalize_node_model_spec("image", eff_spec)
            if norm:
                eff_spec = norm
        provider_name, model_id = parse_model_spec(eff_spec or self.default_spec("image"))
        provider = self._image.get(provider_name)
        if provider is None:
            raise ValueError(
                f"Unknown Image provider {provider_name!r}. Registered: {list(self._image)}"
            )
        return provider, model_id

    def resolve_video(self, spec: str | None = None) -> tuple[VideoGenProvider, str]:
        eff_spec = (spec or "").strip()
        if eff_spec:
            from app.agents.ops.serializers import normalize_node_model_spec

            norm, _ = normalize_node_model_spec("video", eff_spec)
            if norm:
                eff_spec = norm
        provider_name, model_id = parse_model_spec(eff_spec or self.default_spec("video"))
        provider = self._video.get(provider_name)
        if provider is None:
            raise ValueError(
                f"Unknown Video provider {provider_name!r}. Registered: {list(self._video)}"
            )
        return provider, model_id

    def _ensure_dashscope_audio_provider(self) -> AudioProvider:
        provider = self._audio.get("dashscope")
        if provider is None and (self.settings.dashscope_api_key or "").strip():
            provider = DashScopeAudioProvider(self.settings)
            self.register_audio("dashscope", provider)
        if provider is None:
            raise RuntimeError(
                "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中填写你的百炼 API Key"
            )
        return provider

    def resolve_audio(self, spec: str | None = None) -> tuple[AudioProvider, str]:
        raw = (spec or "").strip()
        if raw and is_seed_audio_1_5_model(raw):
            provider = self._audio.get("volcengine")
            if provider is None:
                raise ValueError(
                    f"Unknown Audio provider 'volcengine'. Registered: {list(self._audio)}"
                )
            return provider, normalize_seed_audio_1_5_model_id(raw)
        if raw and is_seed_icl_2_0_model(raw):
            provider = self._audio.get("volcengine")
            if provider is None:
                raise ValueError(
                    f"Unknown Audio provider 'volcengine'. Registered: {list(self._audio)}"
                )
            return provider, normalize_seed_icl_2_0_model_id(raw)
        if raw and (
            raw.lower().startswith(("dashscope:", "bailian:"))
            or is_dashscope_voice_clone_model(raw)
        ):
            return self._ensure_dashscope_audio_provider(), normalize_dashscope_audio_model_id(raw)
        if raw and raw.lower() not in ("deepseek", "deepseek-tts") and not raw.lower().startswith("deepseek:"):
            from app.agents.ops.serializers import normalize_node_model_spec

            norm, _ = normalize_node_model_spec("audio", raw)
            if norm:
                raw = norm
        if raw.lower().startswith(("dashscope:", "bailian:")):
            return self._ensure_dashscope_audio_provider(), normalize_dashscope_audio_model_id(raw)
        if raw.lower().startswith("deepseek:"):
            _, model_id = parse_model_spec(raw)
            return self._audio["deepseek"], (model_id or "deepseek-tts")
        if raw.lower() in ("deepseek", "deepseek-tts"):
            return self._audio["deepseek"], "deepseek-tts"

        effective_spec = raw or self.default_spec("audio")
        if is_seed_audio_1_5_model(effective_spec):
            provider = self._audio.get("volcengine")
            if provider is None:
                raise ValueError(
                    f"Unknown Audio provider 'volcengine'. Registered: {list(self._audio)}"
                )
            return provider, normalize_seed_audio_1_5_model_id(effective_spec)
        if is_seed_icl_2_0_model(effective_spec):
            provider = self._audio.get("volcengine")
            if provider is None:
                raise ValueError(
                    f"Unknown Audio provider 'volcengine'. Registered: {list(self._audio)}"
                )
            return provider, normalize_seed_icl_2_0_model_id(effective_spec)

        provider_name, model_id = parse_model_spec(effective_spec)
        if provider_name in ("dashscope", "bailian"):
            return self._ensure_dashscope_audio_provider(), normalize_dashscope_audio_model_id(
                model_id
            )
        is_ark_audio_15 = is_seed_audio_1_5_model(model_id)
        is_icl_20 = is_seed_icl_2_0_model(model_id)
        has_volc_speech = bool(
            self.settings.volcengine_speech_api_key
            or (
                self.settings.volcengine_speech_app_id
                and self.settings.volcengine_speech_access_token
            )
        )
        if (
            provider_name == "volcengine"
            and not is_ark_audio_15
            and not is_icl_20
            and not has_volc_speech
            and bool(self.settings.deepseek_api_key)
        ):
            return self._audio["deepseek"], "deepseek-tts"

        provider = self._audio.get(provider_name)
        if provider is None:
            raise ValueError(
                f"Unknown Audio provider {provider_name!r}. Registered: {list(self._audio)}"
            )
        return provider, model_id

    async def aclose(self) -> None:
        """Close underlying async HTTP/SDK clients held by registered providers."""
        seen_ids: set[int] = set()
        clients_to_close: list[Any] = []
        for bucket in (self._llm, self._image, self._video, self._audio):
            for prov in bucket.values():
                if prov is None:
                    continue
                for attr in ("_client", "_openai", "_ark", "_http_client"):
                    cli = getattr(prov, attr, None)
                    if cli is not None and id(cli) not in seen_ids:
                        seen_ids.add(id(cli))
                        clients_to_close.append(cli)
                if (
                    id(prov) not in seen_ids
                    and (callable(getattr(prov, "aclose", None)) or callable(getattr(prov, "close", None)))
                ):
                    seen_ids.add(id(prov))
                    clients_to_close.append(prov)
        for cli in clients_to_close:
            await _close_client_safely(cli)


@lru_cache(maxsize=1)
def get_model_registry() -> ModelRegistry:
    """Global registry built purely from `.env` (used by health checks & tests)."""
    return ModelRegistry(get_settings())


_CREDENTIAL_REGISTRY_CACHE: OrderedDict[
    tuple[int | None, str, str, str, str, str, str, str, str], ModelRegistry
] = OrderedDict()
_CREDENTIAL_REGISTRY_MAX = 64
_RETIRED_REGISTRY_MAX = 256
_RETIRED_REGISTRIES: deque[tuple[int | None, ModelRegistry]] = deque(
    maxlen=_RETIRED_REGISTRY_MAX
)
_BG_CLOSE_TASKS: set[asyncio.Task[None]] = set()


async def close_cached_registries() -> None:
    """Drain & close cached and retired per-credential registries bound to the current event loop."""
    from app.providers.deepseek.search import aclose_deepseek_search_clients

    cur_loop_id = _current_loop_id()
    to_close: list[ModelRegistry] = []
    seen_ids: set[int] = set()

    for key in list(_CREDENTIAL_REGISTRY_CACHE.keys()):
        if key[0] == cur_loop_id:
            reg = _CREDENTIAL_REGISTRY_CACHE.pop(key, None)
            if reg is not None and id(reg) not in seen_ids:
                seen_ids.add(id(reg))
                to_close.append(reg)

    remaining_retired: list[tuple[int | None, ModelRegistry]] = []
    while _RETIRED_REGISTRIES:
        ret_loop_id, ret_reg = _RETIRED_REGISTRIES.popleft()
        if ret_loop_id == cur_loop_id:
            if id(ret_reg) not in seen_ids:
                seen_ids.add(id(ret_reg))
                to_close.append(ret_reg)
        else:
            remaining_retired.append((ret_loop_id, ret_reg))
    _RETIRED_REGISTRIES.extend(remaining_retired)

    for reg in to_close:
        await reg.aclose()
    await aclose_deepseek_search_clients()


def get_registry_for_credentials(
    *,
    deepseek_api_key: str = "",
    ark_api_key: str = "",
    speech_api_key: str = "",
    speech_app_id: str = "",
    speech_access_token: str = "",
    icl_speaker_id: str = "",
    dashscope_api_key: str = "",
    dashscope_base_url: str = "",
) -> ModelRegistry:
    """Registry using one user's personal DeepSeek, Volcengine & Bailian keys (global defaults stay isolated).

    Personal keys are never mixed with the server `.env` keys: an unconfigured user
    runs in local sandbox mode only in tests when `allow_sandbox=True`.
    Cached per running event loop ID so async clients are never reused across loops.
    Evicted entries are retired without eagerly closing clients mid-request (protecting
    in-flight streams and long video polling tasks) and closed on shutdown via
    `close_cached_registries()`.
    """
    loop_id = _current_loop_id()
    cache_key = (
        loop_id,
        deepseek_api_key or "",
        ark_api_key or "",
        speech_api_key or "",
        dashscope_api_key or "",
        dashscope_base_url or "",
        speech_app_id or "",
        speech_access_token or "",
        icl_speaker_id or "",
    )
    cached = _CREDENTIAL_REGISTRY_CACHE.get(cache_key)
    if cached is not None:
        _CREDENTIAL_REGISTRY_CACHE.move_to_end(cache_key)
        return cached
    scoped = get_settings().model_copy(
        update={
            "deepseek_api_key": cache_key[1],
            "volcengine_ark_api_key": cache_key[2],
            "volcengine_speech_api_key": cache_key[3],
            "volcengine_speech_app_id": cache_key[6],
            "volcengine_speech_access_token": cache_key[7],
            "volcengine_icl_speaker_id": cache_key[8],
            "dashscope_api_key": cache_key[4],
            "dashscope_base_url": cache_key[5],
            "openai_api_key": "",
        }
    )
    registry = ModelRegistry(scoped)
    _CREDENTIAL_REGISTRY_CACHE[cache_key] = registry
    while len(_CREDENTIAL_REGISTRY_CACHE) > _CREDENTIAL_REGISTRY_MAX:
        evicted_key, evicted_registry = _CREDENTIAL_REGISTRY_CACHE.popitem(last=False)
        if len(_RETIRED_REGISTRIES) >= _RETIRED_REGISTRY_MAX:
            old_loop_id, oldest_registry = _RETIRED_REGISTRIES.popleft()
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not None and (
                old_loop_id is None or old_loop_id == id(running_loop)
            ):
                close_task = running_loop.create_task(oldest_registry.aclose())
                _BG_CLOSE_TASKS.add(close_task)
                close_task.add_done_callback(_BG_CLOSE_TASKS.discard)
        _RETIRED_REGISTRIES.append((evicted_key[0], evicted_registry))
    return registry
