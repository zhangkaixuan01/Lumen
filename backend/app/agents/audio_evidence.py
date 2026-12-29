"""Deterministic audio facts. Never infer silence from low RMS, ASR failure or a prefix."""

from __future__ import annotations

import io
import re
import subprocess
import tempfile
import wave
from pathlib import Path

import imageio_ffmpeg

from app.services.image_studio import run_ffmpeg_killable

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


def is_digital_silence(path: Path | None, data: bytes | None) -> bool:
    """True only for a nonempty all-zero stream. No downmix, trimming or resampling."""
    try:
        if path is not None and path.is_file():
            with path.open("rb") as f:
                head = f.read(12)
        elif data:
            path = None
            head = data[:12]
        else:
            return False
        if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
            return _silent_pcm(str(path) if path else io.BytesIO(data or b""))
        if len(head) < 12:
            return False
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
            return (
                result.returncode == 0
                and peaks == ["-inf"]
                and bool(re.search(r"Number of samples: [1-9]\d*", result.stderr))
            )
    except (wave.Error, EOFError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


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
