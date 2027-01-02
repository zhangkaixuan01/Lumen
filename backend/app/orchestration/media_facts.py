"""Read facts from the delivered file, independent of vendor hints and model previews."""

from __future__ import annotations

import io
import re
import tempfile
from pathlib import Path
from typing import Any

import imageio_ffmpeg
from PIL import Image


def _signal(exe: str, path: Path) -> bool | None:
    from app.services.image_studio import run_ffmpeg_killable

    try:
        result = run_ffmpeg_killable(
            [
                exe,
                "-hide_banner",
                "-nostdin",
                "-nostats",
                "-xerror",
                "-i",
                str(path),
                "-map",
                "0:a",
                "-vn",
                "-af",
                "astats=measure_perchannel=none:measure_overall=Peak_level+Number_of_samples",
                "-f",
                "null",
                "-",
            ],
            timeout=12,
        )
        if result.returncode:
            return None
        peaks = re.findall(r"Peak level dB:\s*(-?inf|-?\d+(?:\.\d+)?)", result.stderr)
        counts = re.findall(r"Number of samples:\s*(\d+)", result.stderr)
        if peaks and len(peaks) == len(counts) and all(int(n) > 0 for n in counts):
            return any(p != "-inf" for p in peaks)
    except Exception:
        pass
    return None


def _video(path: Path) -> dict[str, Any]:
    from app.services.video_clip import _probe_video_details_sync

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    audio, seconds, width, height, fps = _probe_video_details_sync(exe, path)
    if not width or not height:
        return {}
    facts = dict(width=width, height=height, has_audio=audio)
    if seconds > 0:
        facts.update(duration_sec=seconds, duration=seconds)
    if fps:
        facts["fps"] = fps
    if audio and (signal := _signal(exe, path)) is not None:
        facts["has_audio_signal"] = signal
    return facts


def delivered_facts(kind: str, raw: bytes | None, local: Path | None) -> dict[str, Any]:
    try:
        if kind == "image" and (raw or local):
            with Image.open(io.BytesIO(raw) if raw else local) as image:
                w, h = image.size
                if image.getexif().get(274) in (5, 6, 7, 8):
                    w, h = h, w
                return {"width": w, "height": h}
        if kind == "video":
            if raw:
                with tempfile.TemporaryDirectory(prefix="lumen_facts_") as tmp:
                    path = Path(tmp) / "original.mp4"
                    path.write_bytes(raw)
                    return _video(path)
            if local and local.is_file():
                return _video(local)
    except Exception:
        # Missing probe support, corrupt metadata or a timeout must not discard a paid result.
        pass
    return {}
