"""Deterministic audio facts. Never infer silence from low RMS, ASR failure or a prefix."""

from __future__ import annotations

import io
import re
import subprocess
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

import imageio_ffmpeg

from app.services.image_studio import run_ffmpeg_killable

ASR_PERMISSION_NOTICE = "SAUC 403，专用听写资源无权限，短时暂停重试。"
SILENCE_NOTICE = "数字静音。已完整解码并检查所有声道，采样均为零，没有可听人声或环境声。不要引用历史台词或猜测声音。"


def _silent_pcm(source: str | io.BytesIO) -> bool:
    with wave.open(source, "rb") as audio:
        width = audio.getsampwidth()
        frame_size = width * audio.getnchannels()
        remaining = audio.getnframes()
        if not remaining or audio.getcomptype() != "NONE" or not 0 < frame_size <= 256:
            return False
        zero = b"\x80" if width == 1 else b"\0"
        while remaining:
            count = min(remaining, 8192)
            if audio.readframes(count) != zero * (count * frame_size):
                return False
            remaining -= count
        return True


@dataclass(frozen=True)
class Signal:
    state: str
    notice: str = ""

    @property
    def stop(self) -> bool:
        return self.state in {"missing", "no_track", "silent", "decode_failed"}


def is_digital_silence(path: Path | None, data: bytes | None) -> bool:
    return probe_audio_signal(path, data, only_zero=True).state == "silent"


def probe_audio_signal(path: Path | None, data: bytes | None, *, only_zero: bool = False) -> Signal:
    """Measure the selected stream before recognition. Never discard weak signals."""
    failed = Signal("decode_failed", "无法完整解码音频，不能判断是否有人声。")
    try:
        if path is not None and path.is_file():
            with path.open("rb") as f:
                head = f.read(12)
        elif data:
            path = None
            head = data[:12]
        else:
            return Signal("missing", "没有可读取的音频文件，不能判断声音内容。")
        if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
            try:
                if _silent_pcm(str(path) if path else io.BytesIO(data or b"")):
                    return Signal("silent", SILENCE_NOTICE)
                if only_zero:
                    return Signal("unknown")
            except wave.Error:
                pass  # Float or compressed WAV may still be readable by FFmpeg.
        if len(head) < 12:
            return failed
        with tempfile.TemporaryDirectory(prefix="lumen_audio_check_") as tmp:
            if path is None:
                path = Path(tmp) / "input.audio"
                path.write_bytes(data or b"")
            # Only local single-file audio. Reject playlists and external resources.
            result = run_ffmpeg_killable(
                [
                    imageio_ffmpeg.get_ffmpeg_exe(),
                    "-hide_banner",
                    "-nostats",
                    "-xerror",
                    "-protocol_whitelist",
                    "file",
                    "-format_whitelist",
                    "aac,mp3,flac,ogg,mov,matroska,wav",
                    "-i",
                    str(path.resolve()),
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-af",
                    "astats=measure_perchannel=none:measure_overall=Peak_level+Number_of_samples",
                    "-f",
                    "null",
                    "-",
                ],
                cwd=tmp,
                timeout=8,
            )
            peaks = re.findall(r"Peak level dB: (\S+)", result.stderr)
            if result.returncode:
                if (
                    "Video:" in result.stderr
                    and "Audio:" not in result.stderr
                    and "matches no streams" in result.stderr.lower()
                ):
                    return Signal("no_track", "源文件未发现音轨。")
                return failed
            if len(peaks) != 1 or not re.search(r"Number of samples: [1-9]\d*", result.stderr):
                return Signal("unknown", "未测得可靠电平，不能断言静音。")
            if peaks == ["-inf"]:
                return Signal("silent", SILENCE_NOTICE)
            peak = float(peaks[0])
            if peak <= -35:
                near = peak <= -60
                label = "近静音" if near else "低电平"
                return Signal(
                    "near_silent" if near else "low",
                    f"{label}（峰值 {peak:.1f} dBFS），存在非零采样，保留原片段。人声需回听核对。",
                )
            return Signal("signal", f"检测到音频信号（峰值 {peak:.1f} dBFS），不代表一定有人声。")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return Signal("unknown", "音频探测未完成，不能断言静音。")
    except (wave.Error, EOFError, ValueError):
        return failed


def transcript_caution(caption: str, asr: str) -> str:
    if not caption or not asr or asr == ASR_PERMISSION_NOTICE:
        return ""
    lines = asr.splitlines()
    if lines and lines[0].startswith("【"):
        lines = lines[1:]
    spoken = re.sub(r"\[[^]]*\]|[^\w]", "", "".join(lines))
    if not spoken:
        return ""
    quotes = re.findall(r"[“「]([^”」]{3,})[”」]", caption)
    if re.search(
        r"(?:无|没(?:有|听到)|未(?:听到|发现|识别到))(?:明显|清晰|可辨认)?的?(?:人声|台词|语音|对白)", caption
    ) or any(re.sub(r"[^\w]", "", q) not in spoken for q in quotes):
        return "审听与听写可能冲突，保留两种结果并回听对应时段，不可据此确认逐字一致。\n"
    return ""


def internal_pauses(source: bytes | Path, duration: float | None) -> list[tuple[float, float]]:
    """Return low-level intervals, excluding head/tail. These are not semantic sentence boundaries."""
    from app.services.audio_clip import _probe_silences_and_duration_sync

    seconds, ranges = _probe_silences_and_duration_sync(source, duration or 0.0)
    return [(s, e) for s, e in ranges if s > 0.05 and e < seconds - 0.05]


def describe_pauses(results: list[tuple[str, list[tuple[float, float]]]]) -> str:
    if not results:
        return ""
    lines = ["[文件实测，低于 -32 dB 且持续至少 0.10 秒的内部间隙，首尾除外。需核对句子对应关系。]"]
    for label, gaps in results:
        info = "、".join(f"{a:.3f}–{b:.3f}s（长 {b - a:.3f}s）" for a, b in gaps[:10])
        lines.append(f"{label} {info or '未定位可比间隙'}")
    if len(results) == 2 and all(len(gaps) == 1 for _, gaps in results):
        (a, [(s1, e1)]), (b, [(s2, e2)]) = results
        lines.append(f"唯一内部间隙时长差 {b} 减 {a} 为 {(e2 - s2) - (e1 - s1):+.3f}s。")
    else:
        lines.append("没有唯一可比的两版间隙。不能把单版的时长当作增量。")
    return "\n".join(lines)
