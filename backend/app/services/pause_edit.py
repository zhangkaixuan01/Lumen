"""Insert a pause in a decoded recording without re-synthesising speech."""

import io
import math
import re
import wave
from pathlib import Path

import imageio_ffmpeg

from app.services.audio_clip_dialogue import edited_dialogue
from app.services.image_studio import run_ffmpeg_killable

_LIMIT = 64 * 1024 * 1024


def pause_parameters(op: dict) -> tuple[float, float | None]:
    delta, at = op.get("delta_sec"), op.get("at_sec")
    if (
        not isinstance(delta, (float, int))
        or isinstance(delta, bool)
        or not 0.01 <= delta <= 10
        or at is not None
        and (not isinstance(at, (float, int)) or isinstance(at, bool) or not math.isfinite(at) or at <= 0)
    ):
        raise ValueError("延长停顿需要 delta_sec（新增 0.01–10 秒），at_sec 可指定原录音内的非零秒数。")
    if op.get("save_as_new", True) is not True or str(op.get("output_format", "wav")).lower() != "wav":
        raise ValueError("延长停顿只支持另存 WAV，原声保留。")
    return float(delta), float(at) if at is not None else None


def _bridge(left: bytes, right: bytes, width: int, frames: int, rate: int) -> bytes:
    # Only the added samples are ramped. Never normalize, trim or fade the source.
    bias = 128 if width == 1 else 0
    ramp = min(round(rate * 0.005), frames // 2)

    def fade(frame: bytes) -> bytes:
        levels = [
            int.from_bytes(frame[k : k + width], "little", signed=width != 1) - bias
            for k in range(0, len(frame), width)
        ]
        return b"".join(
            (bias + round(v * (ramp - i) / ramp)).to_bytes(width, "little", signed=width != 1)
            for i in range(ramp)
            for v in levels
        )

    tail = fade(right)
    step = len(left)
    silence = (bias.to_bytes(width, "little") * (step // width)) * (frames - 2 * ramp)
    return fade(left) + silence + b"".join(tail[i : i + step] for i in reversed(range(0, len(tail), step)))


def extend_pause_sync(
    source: Path, work_dir: Path, delta: float, at: float | None, output: dict
) -> tuple[bytes, float, dict]:
    """Only one internal low-level interval is eligible. Ambiguous requests stop before upload."""
    pause_parameters({"delta_sec": delta, "at_sec": at})
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    path = work_dir / "pause_source.wav"
    # Use original PCM samples for WAV, and lossless decoded PCM for compressed input.
    try:
        with wave.open(str(source), "rb") as wav:
            if wav.getcomptype() == "NONE":
                path = source
    except (wave.Error, EOFError):
        pass
    cmd = [
        ffmpeg,
        "-v",
        "info",
        "-nostats",
        "-xerror",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "aac,mp3,flac,ogg,mov,matroska,wav",
        "-i",
        str(source.resolve()),
        "-map",
        "0:a:0",
        "-vn",
        "-af",
        "asetpts=N/SR/TB,silencedetect=noise=-40dB:d=0.18",
    ]
    if path == source:
        cmd.extend(["-f", "null", "-"])
    else:
        cmd.extend(["-c:a", "pcm_s24le", "-fs", str(_LIMIT + 1), str(path)])
    proc = run_ffmpeg_killable(cmd, timeout=25)
    if proc.returncode or not path.is_file() or path.stat().st_size > _LIMIT:
        raise ValueError("原录音无法完整解码或超过单次处理上限，未修改。")
    with wave.open(str(path), "rb") as wav:
        channels, width, rate, count = wav.getparams()[:4]
        size = channels * width
        extra = round(rate * delta)
        if not count or not extra or channels > 8 or width > 4 or (count + extra) * size > _LIMIT:
            raise ValueError("录音为空或超出处理范围。")
        original = wav.readframes(count)
        if len(original) != size * count:
            raise ValueError("录音不完整。")
    duration = count / rate
    intervals = []
    start = None
    for kind, number in re.findall(r"silence_(start|end):\s*([0-9.eE+-]+)", proc.stderr):
        if kind == "start":
            start = float(number)
        elif start is not None:
            end = float(number)
            if start > 0.05 and end < duration - 0.05:
                intervals.append((start, end))
            start = None
    matches = [(s, e) for s, e in intervals if at is None or s + 0.02 <= at <= e - 0.02]
    if len(matches) != 1:
        options = "、".join(f"{s:.3f}–{e:.3f}s" for s, e in intervals[:8]) or "无"
        raise ValueError(
            f"未定位到唯一可安全延长的句中间隙。-40 dB 候选为 {options}。"
            "请先试听并用 at_sec 指定停顿内部位置，不要自动重配。"
        )
    start, end = matches[0]
    frame = round(((start + end) / 2 if at is None else at) * rate)
    boundary = frame * size
    added = _bridge(original[boundary - size : boundary], original[boundary : boundary + size], width, extra, rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((channels, width, rate, count + extra, "NONE", "not compressed"))
        wav.writeframes(original[:boundary] + added + original[boundary:])
    fields = edited_dialogue(
        output,
        start=0,
        end=None,
        duration=duration,
        speed=1,
        output_duration=(count + extra) / rate,
        gap=(frame / rate, extra / rate),
    )
    fields["pause_edit"] = {
        "at_sec": frame / rate,
        "added_frames": extra,
        "sample_rate": rate,
        "delta_sec": extra / rate,
        "original_sec": round(end - start, 6),
        "new_sec": round(end - start + extra / rate, 6),
        "threshold_db": -40,
        "minimum_sec": 0.18,
    }
    return buf.getvalue(), (count + extra) / rate, fields
