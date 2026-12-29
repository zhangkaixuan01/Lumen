"""Frame selection in presentation order. No assumption of a constant frame rate."""

import re
from fractions import Fraction
from pathlib import Path

from app.services.image_studio import run_ffmpeg_killable

_CLOCK = re.compile(r"showinfo_\d+ @ [^\]]+\] config in time_base:\s*(\d+/\d+)")
_SAMPLE = re.compile(r"showinfo_\d+ @ [^\]]+\]\s+n:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\S+(?:\s+duration:\s*(-?\d+))?")
_MAX_FRAMES = 36000


def _samples(log: str) -> tuple[Fraction, list[tuple[int, int, int]]]:
    clocks = _CLOCK.findall(log)
    samples = [(int(n), int(pts), int(length or 0)) for n, pts, length in _SAMPLE.findall(log)]
    if len(clocks) != 1 or not samples or not Fraction(clocks[0]):
        raise ValueError("无法验证源视频的展示时间或时基，未返回近似帧。")
    return Fraction(clocks[0]), samples


def extract_presented_frame(
    ffmpeg: str, path: Path, which: str, seconds: float | None, duration: float, dest: Path
) -> dict:
    """Index frame timestamps only, then decode exactly one verified frame at full resolution."""
    src = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-xerror",
        "-copyts",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "mov,matroska,avi,mpeg,mpegts,flv",
        "-i",
        str(path.resolve()),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
    ]
    show = "showinfo=checksum=0"
    # A bounded scan avoids decoding the tail of a long recording for a cover near its start.
    vf = f"trim=duration={seconds + 1:.9f},{show}" if seconds is not None else show
    scan = run_ffmpeg_killable(
        [
            *src,
            "-vf",
            vf,
            "-frames:v",
            str(1 if which == "first" else _MAX_FRAMES + 1),
            "-fps_mode",
            "passthrough",
            "-f",
            "null",
            "-",
        ],
        timeout=42,
    )
    if scan.returncode:
        raise ValueError("源视频解码失败，未取帧。")
    clock, rows = _samples(scan.stderr)
    if len(rows) > _MAX_FRAMES:
        raise ValueError("精确取帧超出单次可检查的帧数，请先指定较短的源片。")
    origin = rows[0][1]
    chosen = None
    previous = None
    for index, (n, pts, length) in enumerate(rows):
        if n != index or (previous is not None and pts <= previous):
            raise ValueError("帧展示时间有冲突，无法确定唯一画面。")
        previous = pts
        delta = (pts - origin) * clock
        if seconds is not None and (
            delta > Fraction(str(seconds)) or (which == "before" and delta == Fraction(str(seconds)))
        ):
            break
        chosen = (n, pts, length)
        if which == "first":
            break
    if chosen is None:
        raise ValueError("指定事件前没有可用帧。")
    n, pts, length = chosen
    if seconds is not None and n == len(rows) - 1:
        end = float((pts - origin + length) * clock) if length > 0 else duration
        if end <= 0 or seconds >= end:
            raise ValueError("指定时间超出视频轨的有效范围。")
    # The second pass must agree with the indexed PTS, including for B frames.
    result = run_ffmpeg_killable(
        [
            *src,
            "-vf",
            f"select=eq(n\\,{n}),{show}",
            "-frames:v",
            "1",
            "-fps_mode",
            "passthrough",
            "-f",
            "image2",
            "-vcodec",
            "png",
            str(dest),
        ],
        timeout=42,
    )
    if result.returncode or not dest.is_file() or not dest.stat().st_size:
        raise ValueError("无法读取指定的展示帧。")
    actual_clock, sampled = _samples(result.stderr)
    if sampled[0][1] * actual_clock != pts * clock:
        raise ValueError("实际帧与请求不符，已取消。")
    return {
        "frame_index": n,
        "pts": pts,
        "time_base": str(clock),
        "start_pts": origin,
        "presentation_sec": float((pts - origin) * clock),
        "pts_sec": float(pts * clock),
    }


def _color_path(frames: list[bytes]) -> str:
    """Only describe a compact, high-contrast patch visible throughout the sample."""
    from PIL import Image, ImageChops

    for label, channel, other in (("暖色", 0, 2), ("冷色", 2, 0)):
        centers = []
        areas = []
        for rgb in frames:
            im = Image.frombytes("RGB", (96, 54), rgb)
            mask = ImageChops.subtract(im.getchannel(channel), im.getchannel(other)).point(
                lambda d: 255 if d > 75 else 0
            )
            bounds = mask.getbbox()
            if not bounds or bounds[2] - bounds[0] > 38 or bounds[3] - bounds[1] > 25:
                break
            counts = mask.crop(bounds).tobytes()
            area = counts.count(255)
            if area < 12 or area < len(counts) * 0.2:
                break
            areas.append(area)
            width = bounds[2] - bounds[0]
            cx = bounds[0] + 0.5 + sum(i % width for i, x in enumerate(counts) if x) / area
            centers.append(100 * cx / 96)
        if len(centers) != len(frames) or max(areas) > min(areas) * 3:
            continue
        if max(abs(a - b) for a, b in zip(centers, centers[1:], strict=False)) > 12 or max(centers) - min(centers) < 5:
            continue
        idx = [round(i * (len(centers) - 1) / 3) for i in range(4)]
        path = " → ".join(f"{centers[i]:.1f}%" for i in idx)
        speed = " / ".join(
            f"{8 * (centers[b] - centers[a]) / (b - a):+.1f}" for a, b in zip(idx, idx[1:], strict=False)
        )
        return f"连续{label}色块重心距左边缘 {path}，前/中/后段水平净速度 {speed}（画宽%/秒，正值向右）。"
    return ""


def motion_summary(video_path: Path | bytes, ffmpeg: str) -> str:
    """Comparable sample intervals, not optical flow or a semantic moving-object detector."""
    import statistics
    import subprocess

    from PIL import Image

    try:
        if isinstance(video_path, bytes):
            import tempfile

            with tempfile.TemporaryDirectory(prefix="lumen_motion_") as tmp:
                local = Path(tmp) / "clip"
                local.write_bytes(video_path)
                return motion_summary(local, ffmpeg)
        result = run_ffmpeg_killable(
            [
                ffmpeg,
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                "mov,matroska,avi,mpeg,mpegts,flv",
                "-i",
                str(video_path.resolve()),
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                "setpts=PTS-STARTPTS,fps=8,scale=96:54:flags=area",
                "-frames:v",
                "240",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            timeout=12,
            text=False,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return ""
    size = 96 * 54
    raw = result.stdout
    stride = size * 3
    count = len(raw) // stride
    if result.returncode or count < 7 or len(raw) % stride:
        return ""
    bands = [[], [], []]
    segments = [[], [], []]
    centers = []
    frames = [raw[i * stride : (i + 1) * stride] for i in range(count)]
    previous = Image.frombytes("RGB", (96, 54), frames[0]).convert("L").tobytes()
    for i in range(1, count):
        frame = Image.frombytes("RGB", (96, 54), frames[i]).convert("L").tobytes()
        changes = [abs(a - b) for a, b in zip(previous, frame, strict=True)]
        previous = frame
        for zone in range(3):
            bands[zone].append(sum(changes[zone * size // 3 : (zone + 1) * size // 3]) / (size // 3))
        segments[(i - 1) * 3 // (count - 1)].append(sum(changes) / size)
        weights = [max(0, d - 12) for d in changes]
        energy = sum(weights)
        centers.append(
            100 * sum((k % 96 + 0.5) * w for k, w in enumerate(weights)) / (96 * energy) if energy >= 96 else None
        )

    def amounts(groups):
        return " / ".join(f"{statistics.mean(g):.2f}" for g in groups)

    output = (
        f"从片头按 8 fps 采样 {count} 张，覆盖约 {count / 8:.2f}s。相邻帧平均亮度绝对差（0–255）"
        f"上/中/下区 {amounts(bands)}，前/中/后段 {amounts(segments)}。"
    )
    groups = [
        [c for c in centers[k * len(centers) // 4 : (k + 1) * len(centers) // 4] if c is not None] for k in range(4)
    ]
    if all(groups) and sum(map(len, groups)) >= len(centers) * 0.7:
        positions = [statistics.median(g) for g in groups]
        output += "四等时段显著变化重心横坐标中位数（距左边缘）" + " → ".join(f"{v:.1f}%" for v in positions) + "。"
    return output + _color_path(frames) + "变化包含反光、遮挡和运镜，不代表主体轨迹，不能单凭此确认匀速或机位固定。"
