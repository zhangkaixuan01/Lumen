"""Per-attempt cumulative usage, and ordered response IDs for the entire turn."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple

from pydantic_ai.messages import ModelMessage, ModelResponse


class Tokens(NamedTuple):
    input: int = 0
    cache: int = 0
    output: int = 0
    reasoning: int = 0
    audio: int = 0
    audio_cache: int = 0
    video: int = 0
    video_cache: int = 0

    @classmethod
    def read(cls, u_obj: Any) -> Tokens:
        cum_in = int(getattr(u_obj, "input_tokens", 0) or 0)
        cum_cache = int(getattr(u_obj, "cache_read_tokens", 0) or 0)
        cum_out = int(getattr(u_obj, "output_tokens", 0) or 0)
        u_det = getattr(u_obj, "details", None)
        det_dict = u_det if isinstance(u_det, dict) else {}
        prompt_det = (
            det_dict.get("prompt_tokens_details") if isinstance(det_dict.get("prompt_tokens_details"), dict) else {}
        )
        cached_det = (
            prompt_det.get("cached_tokens_details") if isinstance(prompt_det.get("cached_tokens_details"), dict) else {}
        )
        raw_reason = getattr(u_obj, "output_reasoning_tokens", None)
        if not raw_reason:
            raw_reason = det_dict.get("reasoning_tokens")
        cum_reason = int(raw_reason or 0)

        raw_audio_in = getattr(u_obj, "input_audio_tokens", None)
        if not raw_audio_in:
            raw_audio_in = (
                det_dict.get("input_audio_tokens")
                or det_dict.get("audio_input_tokens")
                or det_dict.get("audio_tokens")
                or prompt_det.get("audio_tokens")
                or 0
            )
        cum_audio_in = int(raw_audio_in or 0)

        raw_audio_cache = getattr(u_obj, "cache_audio_read_tokens", None)
        if not raw_audio_cache:
            raw_audio_cache = (
                det_dict.get("cache_audio_read_tokens")
                or det_dict.get("audio_cache_read_tokens")
                or det_dict.get("cached_audio_tokens")
                or det_dict.get("audio_cached_tokens")
                or prompt_det.get("cached_audio_tokens")
                or cached_det.get("audio_tokens")
                or 0
            )
        cum_audio_cache = int(raw_audio_cache or 0)

        raw_video_in = getattr(u_obj, "input_video_tokens", None)
        if not raw_video_in:
            raw_video_in = (
                det_dict.get("video_tokens")
                or det_dict.get("video_input_tokens")
                or det_dict.get("input_video_tokens")
                or prompt_det.get("video_tokens")
                or 0
            )
        cum_video_in = int(raw_video_in or 0)

        raw_video_cache = getattr(u_obj, "cache_video_read_tokens", None)
        if not raw_video_cache:
            raw_video_cache = (
                det_dict.get("cached_video_tokens")
                or det_dict.get("video_cached_tokens")
                or det_dict.get("video_cache_read_tokens")
                or det_dict.get("cache_video_read_tokens")
                or prompt_det.get("cached_video_tokens")
                or cached_det.get("video_tokens")
                or 0
            )
        cum_video_cache = int(raw_video_cache or 0)

        return cls(cum_in, cum_cache, cum_out, cum_reason, cum_audio_in, cum_audio_cache, cum_video_in, cum_video_cache)

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "input_tokens": self.input,
            "cache_read_tokens": self.cache,
            "output_tokens": self.output,
        }
        if self.reasoning:
            data["reasoning_tokens"] = self.reasoning
        if self.audio:
            data["input_audio_tokens"] = data["audio_input_tokens"] = self.audio
        if self.audio_cache:
            data["cache_audio_read_tokens"] = data["audio_cache_read_tokens"] = self.audio_cache
        video = {}
        if self.video:
            video["video_tokens"] = self.video
        if self.video_cache:
            video["cached_video_tokens"] = self.video_cache
        if video:
            data.update(video, details=video)
        return data


def current_usage(agent_run: Any) -> Any:
    raw = getattr(agent_run, "usage", None)
    return raw() if callable(raw) and not hasattr(raw, "input_tokens") else raw


@dataclass(slots=True)
class TurnUsage:
    total: Tokens = Tokens()
    _previous: Tokens = Tokens()
    request_ids: list[str] = field(default_factory=list)

    def start_attempt(self) -> None:
        self._previous = Tokens()

    def observe(self, usage: Any) -> Tokens:
        if usage is None:
            return Tokens()
        # A partial stream snapshot may omit counters. Only a new agent.iter()
        # resets the baseline, never a missing or decreasing field.
        current = Tokens.read(usage)
        delta = Tokens(*(max(0, a - b) for a, b in zip(current, self._previous, strict=True)))
        self._previous = Tokens(*(a + b for a, b in zip(self._previous, delta, strict=True)))
        self.total = Tokens(*(a + b for a, b in zip(self.total, delta, strict=True)))
        return delta

    def collect_ids(self, messages: list[ModelMessage], start: int) -> None:
        for msg in messages[start:]:
            if isinstance(msg, ModelResponse):
                rid = str(getattr(msg, "provider_response_id", None) or "").strip()
                if rid and rid not in self.request_ids:
                    self.request_ids.append(rid)
