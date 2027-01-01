"""Use the exact export trim, geometry and libass filter to compare one decoded frame."""

from fractions import Fraction
from pathlib import Path

from app.services.image_studio import run_ffmpeg_killable
from app.services.subtitle_timing import timed_cues
from app.services.video_evidence import _MAX_FRAMES, _samples


def _select_frame(
    ffmpeg: str, video: Path, trim: str, start: float, duration: float, srt: str, frame: float | None
) -> tuple[int, float]:
    """Return the export-relative PTS and the corresponding original presentation time."""
    if frame is None:
        cues = timed_cues(srt, duration, validate_duration=False)
        if not cues:
            raise ValueError("选段内没有有效字幕")
        cue = cues[0]
        # Keep the trim origin and the first frame covered by this cue.
        scan = f"select='eq(n,0)+gte(t-start_t,{cue.start:.6f})'"
        limit = 2
    else:
        if frame < start or frame >= round(start + duration, 3):
            raise ValueError("预览帧超出选段，请移动播放头")
        # The player holds the preceding frame until the next PTS, even for
        # variable-rate video. Stop the scan just beyond the requested instant.
        scan = f"trim=end={frame + 0.001:.6f}"
        limit = _MAX_FRAMES + 1
    result = run_ffmpeg_killable(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-nostats",
            "-i",
            str(video.resolve()),
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            f"{trim},{scan},showinfo=checksum=0",
            "-frames:v",
            str(limit),
            "-fps_mode",
            "passthrough",
            "-f",
            "null",
            "-",
        ],
        timeout=42,
    )
    if result.returncode:
        raise ValueError("无法读取视频展示时间，请检查源文件")
    clock, rows = _samples(result.stderr)
    if len(rows) > _MAX_FRAMES:
        raise ValueError("选段过长，请缩短后预览")
    origin = rows[0][1]
    if frame is None:
        chosen = next((pts for _, pts, _ in rows if cue.start <= float((pts - origin) * clock) < cue.end), None)
        if chosen is None:
            raise ValueError("首条字幕未覆盖任何画面，请调整时间码")
    else:
        target = Fraction(str(frame))
        chosen = next((pts for _, pts, _ in reversed(rows) if pts * clock <= target), None)
        if chosen is None:
            raise ValueError("播放头位于选段首帧之前，请向后移动")
    return chosen - origin, round(float(chosen * clock), 3)


def render_subtitle_frame(
    ffmpeg: str,
    video: Path,
    directory: Path,
    trim: str,
    scale: str,
    burn: str,
    start: float,
    duration: float,
    srt: str,
    frame: float | None,
) -> tuple[bytes, float]:
    relative_pts, source_time = _select_frame(ffmpeg, video, trim, start, duration, srt, frame)
    # Split only after choosing the frame so both halves share the exact same PTS.
    # Keep that PTS for the subtitles filter. Limit the resulting PNG, not the libass input.
    fit = "scale=w='min(iw,960)':h='min(ih,720)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    graph = (
        f"[0:v]{trim},setpts=PTS-STARTPTS,select='eq(pts,{relative_pts})',{scale},split[raw][sub];"
        f"[raw]{fit}[a];[sub]{burn},{fit}[b];[a][b]hstack=inputs=2[proof]"
    )
    image = directory / "frame.png"
    result = run_ffmpeg_killable(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-i",
            str(video.resolve()),
            "-filter_complex",
            graph,
            "-map",
            "[proof]",
            "-an",
            "-frames:v",
            "1",
            "-fps_mode",
            "passthrough",
            "-y",
            image.name,
        ],
        cwd=str(directory),
        timeout=45,
    )
    if result.returncode or not image.is_file() or not image.stat().st_size:
        raise ValueError("无法预览该帧，请将播放头移到选段内重试")
    return image.read_bytes(), source_time
