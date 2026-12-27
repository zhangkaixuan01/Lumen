"""Limits for the text actually sent to speech and Seed Audio APIs."""

from dataclasses import dataclass

from app.core.model_catalog import MINIMAX_SPEECH_MAX_CHARACTERS


@dataclass(frozen=True, slots=True)
class AudioTextLimit:
    name: str
    maximum: int

    def check(self, text: str) -> str:
        if len(text) > self.maximum:
            raise ValueError(f"{self.name} 单次最多 {self.maximum} 字符，当前 {len(text)} 字符，请拆分后重试。")
        return text


SEED_AUDIO = AudioTextLimit("Seed Audio 1.0", 3000)
SEED_AUDIO_15 = AudioTextLimit("Seed Audio 1.5", 10_000)
ICL = AudioTextLimit("火山 ICL 2.0", 3000)
DASHSCOPE_TTS = AudioTextLimit("百炼语音合成", 5000)
DEEPSEEK_TTS = AudioTextLimit("DeepSeek 语音合成", 5000)
MINIMAX_SPEECH = AudioTextLimit("MiniMax Speech", MINIMAX_SPEECH_MAX_CHARACTERS)


def audio_text_limit(normalized: str) -> AudioTextLimit | None:
    if normalized.startswith("minimax:speech-"):
        return MINIMAX_SPEECH
    if normalized.startswith(("dashscope:qwen3-tts-", "dashscope:cosyvoice-")):
        return DASHSCOPE_TTS
    if normalized.startswith("volcengine:doubao-seed-audio-1-5"):
        return SEED_AUDIO_15
    return {
        "volcengine:seed-audio-1.0": SEED_AUDIO,
        "volcengine:seed-icl-2.0": ICL,
        "deepseek:deepseek-tts": DEEPSEEK_TTS,
    }.get(normalized)
