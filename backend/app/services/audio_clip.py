"""FFmpeg lossless audio trim, fade, gain/loudness studio & SRT subtitle extraction (`imageio-ffmpeg`)."""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import mimetypes
import re
import subprocess
import tempfile
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import (
    _compute_semantic_position,
    _find_containing_group,
    _recompute_group_bounds,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.perception import (
    LoadedMedia,
    _extract_storage_object_key,
    _is_local_object_key_authorized,
    _is_local_storage_backed,
    _is_public_http_url,
    _is_safe_download_url,
    load_node_media,
)
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.user_credentials import resolve_user_registry
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.orchestration.direct_runner import (
    _build_subtitle_markdown,
    _extract_dialogue_for_subtitle_fallback,
    _format_srt_ts,
)
from app.providers import TextGenerationRequest
from app.providers.volcengine.audio import is_seed_audio_1_5_model
from app.services.image_studio import (
    SubprocessCancelToken,
    activate_subprocess_cancel_token,
    reset_subprocess_cancel_token,
    run_ffmpeg_killable,
)
from app.services.usage_audit import audit_scope, begin_audit
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import is_internal_storage_url, normalize_storage_object_key
from app.storage.base import cleanup_orphan_storage_keys

logger = logging.getLogger(__name__)

AUDIO_CLIP_MAX_BYTES = 100 * 1024 * 1024
ARK_AUDIO_BASE64_MAX_BYTES = 20 * 1024 * 1024
ARK_AUDIO_PUBLIC_URL_MAX_BYTES = 25 * 1024 * 1024
DASHSCOPE_INLINE_RAW_MAX_BYTES = 7 * 1024 * 1024
DASHSCOPE_INLINE_WAV_RAW_MAX_BYTES = 2 * 1024 * 1024
ARK_AUDIO_MAX_DURATION_SEC = 7200.0
_ARK_SUPPORTED_AUDIO_MIMES = frozenset(
    {
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/aac",
        "audio/x-m4a",
        "audio/m4a",
    }
)
_ARK_SUPPORTED_AUDIO_EXTS = frozenset({".mp3", ".wav", ".aac", ".m4a"})
_AUDIO_EXT_TO_MIME: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".m4a": "audio/x-m4a",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
}
_MIME_TO_AUDIO_EXT: dict[str, str] = {
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/aac": ".aac",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
}
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_GENERIC_UPLOAD_PREFIXES = ("本地上传", "上传素材", "Uploaded", "uploaded:")
_TIMED_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s+)?(?:\[(?P<spk>spk\d+|说话人[^\]]{0,16})\])?\s*"
    r"\[\s*(?P<st>[0-9:.,]+)\s*s?\s*(?:-|~|–|—|-->|to)\s*(?P<ed>[0-9:.,]+)\s*s?\s*\]\s*"
    r"(?P<txt>.+?)\s*$",
    re.IGNORECASE,
)
_TIMED_COLON_SEC_RE = re.compile(
    r"^\s*(?:[-*•]\s+)?(?:\[(?P<spk>spk\d+|说话人[^\]]{0,16})\])?\s*"
    r"\[\s*(?P<st>\d+(?:\.\d+)?)\s*s\s*[:：]\s*(?P<ed>\d+(?:\.\d+)?)\s*s\s*\]\s*"
    r"(?P<txt>.+?)\s*$",
    re.IGNORECASE,
)
_SRT_ARROW_RE = re.compile(
    r"^\s*(?P<st>(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*(?P<ed>(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*$"
)
_NON_SPEECH_REPLIES = frozenset(
    {
        "",
        '""',
        "''",
        "空字符串",
        "无",
        "无人声",
        "（无人声）",
        "(无人声)",
        "空",
        "无人声台词",
        "无台词",
        "（无台词）",
        "(无台词)",
        "纯音乐",
        "纯伴奏",
        "纯环境音",
    }
)
_NON_SPEECH_REFUSAL_RE = re.compile(
    r"(?:纯音乐|纯伴奏|纯环境音|无人声|无台词|没有台词|没有人声|未检测到人声|无对话|没有对话|无可转写)"
)


def _is_non_speech_reply(raw_text: str) -> bool:
    s = (raw_text or "").strip()
    if not s or s in _NON_SPEECH_REPLIES:
        return True
    stripped = s.strip(" \t\r\n\"'“”‘’「」『』（）()【】[]`.,。，！!？?；;：:")
    if not stripped or stripped in _NON_SPEECH_REPLIES:
        return True
    if (
        len(stripped) <= 40
        and "-->" not in s
        and not _TIMED_LINE_RE.search(s)
        and not _TIMED_COLON_SEC_RE.search(s)
        and _NON_SPEECH_REFUSAL_RE.search(stripped)
    ):
        return True
    return False


class NodeAudioClipRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    mode: Literal["process", "extract_subtitles"] = "process"
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    fade_in_sec: float = Field(default=0.0, ge=0.0, le=15.0)
    fade_out_sec: float = Field(default=0.0, ge=0.0, le=15.0)
    volume_gain_db: float = Field(default=0.0, ge=-20.0, le=20.0)
    normalize_loudness: bool = False
    pitch_semitones: float = Field(default=0.0, ge=-12.0, le=12.0)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    output_format: Literal["mp3", "wav"] = "wav"
    dialogue_hint: str | None = Field(default=None, max_length=10000)
    save_to_canvas: bool = True


def _is_generic_upload_prompt(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    return s.startswith(_GENERIC_UPLOAD_PREFIXES)


def probe_audio_duration_sync(ffmpeg_exe: str, audio_path: Path) -> float:
    """Probe audio duration in seconds via `ffmpeg -i` stderr (with `.wav` header fallback)."""
    proc = run_ffmpeg_killable(
        [ffmpeg_exe, "-hide_banner", "-i", str(audio_path)],
        timeout=30,
    )
    stderr = proc.stderr or ""
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        if dur > 0:
            return dur
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                rate = wf.getframerate()
                if rate > 0:
                    return wf.getnframes() / float(rate)
        except Exception:
            pass
    return 0.0


@functools.lru_cache(maxsize=4)
def _ffmpeg_has_rubberband(ffmpeg_exe: str) -> bool:
    """Return True if the bundled FFmpeg binary was compiled with the `rubberband` pitch/tempo filter."""
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return " rubberband " in (proc.stdout or "")
    except Exception:
        return False


def _build_atempo_chain(factor: float) -> list[str]:
    """Decompose an arbitrary positive tempo factor into FFmpeg `atempo` stages within [0.5, 2.0]."""
    rem = max(0.125, min(8.0, float(factor)))
    stages: list[str] = []
    while rem > 2.0:
        stages.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5:
        stages.append("atempo=0.5")
        rem /= 0.5
    if abs(rem - 1.0) >= 0.0005 or not stages:
        stages.append(f"atempo={rem:.6f}")
    return stages


def _run_audio_process_sync(
    *,
    ffmpeg_exe: str,
    in_path: Path,
    start_sec: float,
    eff_end: float,
    fade_in_sec: float,
    fade_out_sec: float,
    volume_gain_db: float,
    normalize_loudness: bool,
    output_format: Literal["mp3", "wav"],
    work_dir: Path,
    pitch_semitones: float = 0.0,
    speed: float = 1.0,
) -> tuple[bytes, float]:
    """Execute lossless WAV / 192k MP3 trim + pitch-shift/tempo + gain + loudness + fades in `work_dir`."""
    clip_dur = max(0.2, eff_end - start_sec)
    eff_pitch = max(-12.0, min(12.0, float(pitch_semitones)))
    eff_speed = max(0.5, min(2.0, float(speed)))
    needs_pitch = abs(eff_pitch) >= 0.05
    needs_speed = abs(eff_speed - 1.0) >= 0.01
    scaled_dur = max(0.2, clip_dur / eff_speed) if needs_speed else clip_dur

    def _build_af_chain(use_rubberband: bool) -> list[str]:
        parts: list[str] = []
        if needs_pitch or needs_speed:
            pitch_ratio = 2.0 ** (eff_pitch / 12.0) if needs_pitch else 1.0
            if use_rubberband:
                parts.append(
                    f"rubberband=pitch={pitch_ratio:.6f}:tempo={eff_speed:.6f}:formant=preserved:pitchq=quality"
                )
            elif needs_pitch:
                new_rate = max(8000, min(192000, round(44100 * pitch_ratio)))
                tempo_comp = eff_speed / (new_rate / 44100.0)
                parts.extend(
                    [
                        "aresample=44100",
                        f"asetrate={new_rate}",
                        "aresample=44100",
                        *_build_atempo_chain(tempo_comp),
                    ]
                )
            else:
                parts.extend(_build_atempo_chain(eff_speed))
        if abs(volume_gain_db) >= 0.05:
            parts.append(f"volume={volume_gain_db:.2f}dB")
        if normalize_loudness:
            parts.append("dynaudnorm=f=150:g=15")
        if fade_in_sec > 0.02:
            d_in = min(fade_in_sec, scaled_dur)
            parts.append(f"afade=t=in:st=0:d={d_in:.2f}")
        if fade_out_sec > 0.02:
            d_out = min(fade_out_sec, scaled_dur)
            st_out = max(0.0, scaled_dur - d_out)
            parts.append(f"afade=t=out:st={st_out:.2f}:d={d_out:.2f}")
        return parts

    out_ext = ".mp3" if output_format == "mp3" else ".wav"
    out_path = work_dir / f"processed{out_ext}"

    def _invoke(use_rubberband: bool) -> subprocess.CompletedProcess[str]:
        af_parts = _build_af_chain(use_rubberband=use_rubberband)
        cmd: list[str] = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-ss",
            f"{start_sec:.3f}",
            "-to",
            f"{eff_end:.3f}",
            "-i",
            str(in_path.resolve()),
            "-vn",
        ]
        if af_parts:
            cmd.extend(["-af", ",".join(af_parts)])
        if output_format == "mp3":
            cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
        else:
            cmd.extend(["-c:a", "pcm_s16le"])
        cmd.append(str(out_path.resolve()))
        return run_ffmpeg_killable(
            cmd,
            cwd=str(work_dir),
            timeout=120,
        )

    prefer_rb = (needs_pitch or needs_speed) and _ffmpeg_has_rubberband(ffmpeg_exe)
    proc = _invoke(use_rubberband=prefer_rb)
    if (proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0) and prefer_rb:
        logger.warning(
            "FFmpeg rubberband failed (rc=%s), falling back to asetrate+atempo chain",
            proc.returncode,
        )
        proc = _invoke(use_rubberband=False)
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-320:]
        raise RuntimeError(f"FFmpeg 音频处理失败：{err_tail}")

    probed = probe_audio_duration_sync(ffmpeg_exe, out_path)
    actual_dur = probed if probed > 0 else scaled_dur
    return out_path.read_bytes(), actual_dur


def _run_extract_audio_from_video_sync(
    *,
    ffmpeg_exe: str,
    in_path: Path,
    start_sec: float = 0.0,
    eff_end: float | None = None,
    volume_gain_db: float = 0.0,
    normalize_loudness: bool = False,
    output_format: Literal["wav", "mp3"] = "wav",
    sample_rate: int = 24000,
    channels: int = 1,
    work_dir: Path,
) -> tuple[bytes, float]:
    """Extract clean PCM WAV or 192k MP3 audio track from a video file inside `work_dir`."""
    probe_proc = run_ffmpeg_killable(
        [ffmpeg_exe, "-hide_banner", "-i", str(in_path.resolve())],
        timeout=30,
    )
    probe_stderr = probe_proc.stderr or ""
    if "Audio:" not in probe_stderr:
        raise ValueError("该视频不包含音轨，无法提取音频")

    probed_in_dur = 0.0
    m_dur = _DURATION_RE.search(probe_stderr)
    if m_dur:
        probed_in_dur = (
            int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
        )

    st = max(0.0, float(start_sec or 0.0))
    ed: float | None = None
    if eff_end is not None:
        ed = float(eff_end)
        if probed_in_dur > 0:
            ed = min(ed, probed_in_dur)
        if ed - st < 0.2:
            raise ValueError("提取音轨的有效时长不能少于 0.2 秒，请检查起止时间范围")
    elif probed_in_dur > 0 and probed_in_dur - st < 0.2:
        raise ValueError("提取音轨的有效时长不能少于 0.2 秒，请检查起止时间范围")

    out_fmt: Literal["wav", "mp3"] = (
        "mp3" if str(output_format or "wav").strip().lower() == "mp3" else "wav"
    )
    out_ext = ".mp3" if out_fmt == "mp3" else ".wav"
    out_path = work_dir / f"extracted_audio{out_ext}"

    eff_sr = max(8000, min(96000, int(sample_rate or 24000)))
    eff_ch = 2 if int(channels or 1) >= 2 else 1

    af_parts: list[str] = []
    if abs(float(volume_gain_db or 0.0)) >= 0.05:
        af_parts.append(f"volume={float(volume_gain_db):.2f}dB")
    if normalize_loudness:
        af_parts.append("dynaudnorm=f=150:g=15")

    cmd: list[str] = [ffmpeg_exe, "-y", "-hide_banner"]
    if st > 0.001:
        cmd.extend(["-ss", f"{st:.3f}"])
    if ed is not None:
        cmd.extend(["-to", f"{ed:.3f}"])
    cmd.extend(["-i", str(in_path.resolve()), "-vn", "-map", "0:a:0"])
    if af_parts:
        cmd.extend(["-af", ",".join(af_parts)])
    cmd.extend(["-ar", str(eff_sr), "-ac", str(eff_ch)])
    if out_fmt == "mp3":
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
    else:
        cmd.extend(["-c:a", "pcm_s16le"])
    cmd.append(str(out_path.resolve()))

    proc = run_ffmpeg_killable(
        cmd,
        cwd=str(work_dir),
        timeout=120,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-320:]
        raise RuntimeError(f"FFmpeg 视频音轨提取失败：{err_tail}")

    probed_out = probe_audio_duration_sync(ffmpeg_exe, out_path)
    fallback_dur = (
        max(0.2, ed - st)
        if ed is not None
        else (max(0.2, probed_in_dur - st) if probed_in_dur > 0 else 0.2)
    )
    actual_dur = probed_out if probed_out > 0 else fallback_dur
    return out_path.read_bytes(), actual_dur


def _run_audio_concat_sync(
    *,
    ffmpeg_exe: str,
    in_paths: list[Path],
    gap_sec: float = 0.3,
    volume_gain_db: float = 0.0,
    normalize_loudness: bool = False,
    output_format: Literal["mp3", "wav"] = "wav",
    work_dir: Path,
) -> tuple[bytes, float]:
    """Concatenate 2..10 heterogeneous audio files into one uniform 44.1kHz stereo WAV/MP3 with optional silence gap."""
    if len(in_paths) < 2:
        raise ValueError("音频拼接至少需要 2 段音频")
    eff_gap = max(0.0, min(3.0, float(gap_sec)))
    out_ext = ".mp3" if output_format == "mp3" else ".wav"
    out_path = work_dir / f"concatenated{out_ext}"

    cmd: list[str] = [ffmpeg_exe, "-y", "-hide_banner"]
    for p in in_paths:
        cmd.extend(["-i", str(p.resolve())])

    fc_parts: list[str] = []
    concat_labels: list[str] = []
    for i in range(len(in_paths)):
        fc_parts.append(
            f"[{i}:a]aresample=44100,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"asetpts=PTS-STARTPTS[a{i}]"
        )
        concat_labels.append(f"[a{i}]")
        if eff_gap > 0.01 and i < len(in_paths) - 1:
            fc_parts.append(
                f"anullsrc=r=44100:cl=stereo:d={eff_gap:.3f}[g{i}]"
            )
            concat_labels.append(f"[g{i}]")

    post_chain: list[str] = []
    if abs(volume_gain_db) >= 0.05:
        post_chain.append(f"volume={volume_gain_db:.2f}dB")
    if normalize_loudness:
        post_chain.append("dynaudnorm=f=150:g=15")

    n_segs = len(concat_labels)
    if post_chain:
        fc_parts.append(
            f"{''.join(concat_labels)}concat=n={n_segs}:v=0:a=1[cat_raw]"
        )
        fc_parts.append(f"[cat_raw]{','.join(post_chain)}[aout]")
    else:
        fc_parts.append(
            f"{''.join(concat_labels)}concat=n={n_segs}:v=0:a=1[aout]"
        )

    cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", "[aout]", "-vn"])
    if output_format == "mp3":
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
    else:
        cmd.extend(["-c:a", "pcm_s16le"])
    cmd.append(str(out_path.resolve()))

    proc = run_ffmpeg_killable(
        cmd,
        cwd=str(work_dir),
        timeout=120,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-320:]
        raise RuntimeError(f"FFmpeg 音频拼接失败：{err_tail}")

    probed = probe_audio_duration_sync(ffmpeg_exe, out_path)
    actual_dur = probed if probed > 0 else max(0.2, eff_gap * (len(in_paths) - 1))
    return out_path.read_bytes(), actual_dur


def _normalize_ark_audio_mime(mime: str | None, path_or_url: str = "") -> str:
    clean = (mime or "").split(";", 1)[0].strip().lower()
    ext = Path(path_or_url.split("?", 1)[0].split("#", 1)[0]).suffix.lower() if path_or_url else ""
    if clean in ("audio/mp4", "audio/m4a") or ext == ".m4a":
        return "audio/x-m4a"
    if clean == "audio/mp3":
        return "audio/mpeg"
    if clean in ("audio/x-wav", "audio/wave"):
        return "audio/wav"
    if not clean or clean == "application/octet-stream":
        inferred = _AUDIO_EXT_TO_MIME.get(ext)
        if inferred:
            return inferred
    return clean


def _is_ark_supported_audio(mime: str | None, path_or_url: str = "") -> bool:
    norm = _normalize_ark_audio_mime(mime, path_or_url)
    if norm in _ARK_SUPPORTED_AUDIO_MIMES:
        return True
    ext = Path(path_or_url.split("?", 1)[0].split("#", 1)[0]).suffix.lower() if path_or_url else ""
    if (not norm or norm == "application/octet-stream") and ext in _ARK_SUPPORTED_AUDIO_EXTS:
        return True
    return False


def _transcode_audio_to_ark_mp3_sync(
    ffmpeg_exe: str,
    src_path: Path,
    out_dir: Path,
    *,
    bitrate: str = "64k",
    out_filename: str = "ark_audio_16k.mp3",
) -> Path:
    out_path = out_dir / out_filename
    proc = run_ffmpeg_killable(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path.resolve()),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            bitrate,
            str(out_path.resolve()),
        ],
        cwd=str(out_dir),
        timeout=90,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-240:]
        raise RuntimeError(f"FFmpeg 音频转码 MP3 失败：{err_tail}")
    return out_path


def _has_timed_raw_subtitle(raw_sub: Any) -> bool:
    entries: list[Any] = []
    if isinstance(raw_sub, list):
        entries = raw_sub
    elif isinstance(raw_sub, dict):
        entries = list(
            raw_sub.get("sentences")
            or raw_sub.get("utterances")
            or raw_sub.get("segments")
            or raw_sub.get("list")
            or []
        )
    for item in entries:
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or item.get("word") or "").strip()
        if not txt:
            continue
        st = item.get("start_time", item.get("begin_time", item.get("start")))
        ed = item.get("end_time", item.get("end"))
        if st is not None and ed is not None:
            return True
    return False


def _parse_ts_token_to_seconds(tok: str) -> float | None:
    s = (tok or "").strip().rstrip("sS").replace(",", ".")
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 1:
            val = float(parts[0])
        elif len(parts) == 2:
            val = int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 3:
            val = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        else:
            return None
    except ValueError:
        return None
    return val if val >= 0.0 else None


def _parse_ark_timed_lines_to_srt_markdown(
    raw_text: str,
    *,
    total_duration: float = 0.0,
) -> tuple[str, str]:
    """Parse Ark subtitle alignment / diarized ASR output into standard `HH:MM:SS,mmm` SRT Markdown."""
    cleaned = (raw_text or "").strip()
    if _is_non_speech_reply(cleaned):
        return "", ""
    # Strip optional markdown code fences
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
        if _is_non_speech_reply(cleaned):
            return "", ""

    parsed: list[tuple[str, float, float, str]] = []
    lines = cleaned.splitlines()
    if any(_SRT_ARROW_RE.match(ln) for ln in lines):
        i = 0
        while i < len(lines):
            m_arr = _SRT_ARROW_RE.match(lines[i])
            if not m_arr:
                i += 1
                continue
            st_v = _parse_ts_token_to_seconds(m_arr.group("st"))
            ed_v = _parse_ts_token_to_seconds(m_arr.group("ed"))
            i += 1
            txt_parts: list[str] = []
            while i < len(lines) and lines[i].strip():
                if _SRT_ARROW_RE.match(lines[i]):
                    break
                if lines[i].strip().isdigit() and i + 1 < len(lines) and _SRT_ARROW_RE.match(lines[i + 1]):
                    break
                txt_parts.append(lines[i].strip())
                i += 1
            seg_t = " ".join(txt_parts).strip()
            if st_v is not None and ed_v is not None and seg_t:
                parsed.append(("", st_v, ed_v, seg_t))
    else:
        for ln in lines:
            s_ln = ln.strip()
            if not s_ln:
                continue
            m = _TIMED_LINE_RE.match(s_ln) or _TIMED_COLON_SEC_RE.match(s_ln)
            if not m:
                continue
            st_v = _parse_ts_token_to_seconds(m.group("st"))
            ed_v = _parse_ts_token_to_seconds(m.group("ed"))
            seg_t = (m.group("txt") or "").strip()
            spk = (m.group("spk") or "").strip()
            if st_v is not None and ed_v is not None and seg_t:
                parsed.append((spk, st_v, ed_v, seg_t))

    if not parsed:
        return "", ""

    max_ts = max(max(st, ed) for _, st, ed, _ in parsed)
    scale_ms = total_duration > 0.0 and max_ts > max(total_duration * 2.5, 10.0)
    distinct_spks = {spk.lower() for spk, _, _, _ in parsed if spk}
    include_spk = len(distinct_spks) > 1

    srt_lines = ["# 音频字幕 (SRT 时间轴)\n"]
    plain_lines: list[str] = []
    for idx, (spk, st_s, ed_s, seg_t) in enumerate(parsed, start=1):
        if scale_ms:
            st_s /= 1000.0
            ed_s /= 1000.0
        if ed_s <= st_s:
            ed_s = st_s + 0.2
        spk_display = re.sub(r"^spk(\d+)$", r"说话人\1", spk, flags=re.IGNORECASE) if spk else ""
        display_t = f"[{spk_display}] {seg_t}" if (include_spk and spk_display) else seg_t
        srt_lines.append(f"{idx}")
        srt_lines.append(f"{_format_srt_ts(st_s)} --> {_format_srt_ts(ed_s)}")
        srt_lines.append(f"{display_t}\n")
        plain_lines.append(seg_t)
    return "\n".join(srt_lines), "\n".join(plain_lines)


def _extract_subtitle_summary_snippet(srt_md: str, fallback: str = "") -> str:
    for ln in (srt_md or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "-->" in s or s.isdigit():
            continue
        return s[:60]
    return (fallback or "")[:60]


async def _prepare_ark_audio_inputs(
    *,
    aud_llm: Any,
    audio_url: str,
    aout: dict[str, Any],
    media: Any,
    storage: StorageProvider,
    local_fallback_path: Path | None = None,
    dur_sec: float | None = None,
    work_dir: Path | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Prepare Volcengine Ark audio inputs obeying 20MB Base64, 25MB URL, 120m cap, and format rules."""
    if dur_sec is not None and dur_sec > ARK_AUDIO_MAX_DURATION_SEC:
        logger.warning(
            "Audio duration %.1fs exceeds Volcengine Ark 120-minute cap (%.0fs); skipping Ark audio call",
            dur_sec,
            ARK_AUDIO_MAX_DURATION_SEC,
        )
        return [], []

    raw_mime = str(getattr(media, "mime_type", "") or aout.get("mime_type") or "").strip()
    src_path_candidate: Path | None = None
    if media is not None and getattr(media, "local_path", None) and media.local_path.is_file():
        src_path_candidate = media.local_path
    elif local_fallback_path is not None and local_fallback_path.is_file():
        src_path_candidate = local_fallback_path

    hint_path = str(src_path_candidate or audio_url or "")
    norm_mime = _normalize_ark_audio_mime(raw_mime, hint_path)
    is_dashscope_prov = getattr(aud_llm, "provider_name", "") == "dashscope"
    if is_dashscope_prov:
        ext_low = Path(hint_path.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
        is_supported_fmt = norm_mime in (
            "audio/mpeg",
            "audio/mp3",
            "audio/wav",
            "audio/x-wav",
            "audio/wave",
        ) or ext_low in (".mp3", ".wav")
    else:
        is_supported_fmt = _is_ark_supported_audio(raw_mime, hint_path)
    is_protected_internal = bool(
        _is_local_storage_backed(aout, audio_url, storage)
        or is_internal_storage_url(audio_url, storage=storage)
        or _extract_storage_object_key(aout, audio_url, storage)
    )
    is_external_public = (
        _is_public_http_url(audio_url)
        and not is_protected_internal
        and await _is_safe_download_url(audio_url)
    )

    known_size = 0
    if src_path_candidate is not None:
        known_size = src_path_candidate.stat().st_size
    elif media is not None and getattr(media, "data", None):
        known_size = len(media.data)
    elif media is not None and getattr(media, "size", 0):
        known_size = int(media.size)
    elif aout.get("size_bytes"):
        try:
            known_size = int(aout["size_bytes"])
        except (TypeError, ValueError):
            known_size = 0

    ext_low_hint = Path(hint_path.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
    is_wav_fmt = norm_mime in ("audio/wav", "audio/x-wav", "audio/wave") or ext_low_hint == ".wav"
    ds_inline_cap = (
        DASHSCOPE_INLINE_WAV_RAW_MAX_BYTES if is_wav_fmt else DASHSCOPE_INLINE_RAW_MAX_BYTES
    )
    needs_ds_compact = (
        is_dashscope_prov
        and not is_external_public
        and (known_size <= 0 or known_size > ds_inline_cap)
    )

    if not is_supported_fmt or needs_ds_compact:
        # Convert unsupported formats or >7MB (>2MB WAV) Bailian local audio to mono 16k MP3
        with tempfile.TemporaryDirectory(prefix="lumen_ark_aud_") as owned_tmp:
            eff_dir = work_dir or Path(owned_tmp)
            if src_path_candidate is None and media is not None and getattr(media, "data", None):
                ext = mimetypes.guess_extension(raw_mime) or ".audio"
                src_path_candidate = eff_dir / f"src_conv{ext}"
                await asyncio.to_thread(src_path_candidate.write_bytes, media.data)
            if src_path_candidate is None or not src_path_candidate.is_file():
                logger.warning(
                    "Unsupported audio format (%s) for Ark audio understanding and no local file available",
                    raw_mime or hint_path,
                )
                return [], []
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            mp3_path = await asyncio.to_thread(
                _transcode_audio_to_ark_mp3_sync, ffmpeg_exe, src_path_candidate, eff_dir
            )
            mp3_size = mp3_path.stat().st_size
            eff_b64_cap = (
                DASHSCOPE_INLINE_RAW_MAX_BYTES if is_dashscope_prov else ARK_AUDIO_BASE64_MAX_BYTES
            )
            if is_dashscope_prov and mp3_size > DASHSCOPE_INLINE_RAW_MAX_BYTES:
                mp3_path = await asyncio.to_thread(
                    _transcode_audio_to_ark_mp3_sync,
                    ffmpeg_exe,
                    src_path_candidate,
                    eff_dir,
                    bitrate="24k",
                    out_filename="ds_audio_24k.mp3",
                )
                mp3_size = mp3_path.stat().st_size
            if mp3_size <= eff_b64_cap:
                mp3_bytes = await asyncio.to_thread(mp3_path.read_bytes)
                b64 = base64.b64encode(mp3_bytes).decode("ascii")
                return [f"data:audio/mpeg;base64,{b64}"], []
            if hasattr(aud_llm, "upload_media_file"):
                fid = await aud_llm.upload_media_file(mp3_path)  # type: ignore[attr-defined]
                return [], [{"type": "input_audio", "file_id": fid}]
            return [], []

    if is_external_public and (known_size <= 0 or known_size <= ARK_AUDIO_PUBLIC_URL_MAX_BYTES):
        return [audio_url], []

    eff_raw_b64_cap = ds_inline_cap if is_dashscope_prov else ARK_AUDIO_BASE64_MAX_BYTES
    if (
        norm_mime.startswith("audio/")
        and known_size > 0
        and known_size <= eff_raw_b64_cap
    ):
        raw_b = (
            media.data
            if (media is not None and getattr(media, "data", None))
            else (
                await asyncio.to_thread(src_path_candidate.read_bytes)
                if src_path_candidate is not None and src_path_candidate.is_file()
                else None
            )
        )
        if raw_b and len(raw_b) <= eff_raw_b64_cap:
            b64 = base64.b64encode(raw_b).decode("ascii")
            return [f"data:{norm_mime};base64,{b64}"], []

    upload_path = src_path_candidate
    if upload_path is None and media is not None and getattr(media, "data", None):
        with tempfile.TemporaryDirectory(prefix="lumen_ark_aud_") as owned_tmp:
            eff_dir = work_dir or Path(owned_tmp)
            ext = (
                _MIME_TO_AUDIO_EXT.get(norm_mime)
                or mimetypes.guess_extension(norm_mime)
                or ".wav"
            )
            upload_path = eff_dir / f"ark_upload{ext}"
            await asyncio.to_thread(upload_path.write_bytes, media.data)
            if hasattr(aud_llm, "upload_media_file"):
                fid = await aud_llm.upload_media_file(upload_path)  # type: ignore[attr-defined]
                return [], [{"type": "input_audio", "file_id": fid}]
        return [], []

    if upload_path is not None and upload_path.is_file() and hasattr(aud_llm, "upload_media_file"):
        fid = await aud_llm.upload_media_file(upload_path)  # type: ignore[attr-defined]
        return [], [{"type": "input_audio", "file_id": fid}]

    return [], []


async def _transcribe_via_volcengine_if_configured(
    *,
    db: AsyncSession,
    requester_user_id: str,
    audio_url: str,
    aout: dict[str, Any],
    media: Any,
    storage: StorageProvider,
    local_fallback_path: Path | None = None,
    dur_sec: float | None = None,
    work_dir: Path | None = None,
) -> str:
    """Optional Volcengine Ark multimodal audio transcription when user has `volcengine_ark_api_key`."""
    if not requester_user_id:
        return ""
    try:
        models = await resolve_user_registry(db, requester_user_id)
    except Exception as exc:
        logger.warning("Failed to resolve user registry for audio transcription: %s", exc)
        return ""
    has_ark = bool(models.settings.volcengine_ark_api_key)
    has_dashscope = bool(getattr(models.settings, "dashscope_api_key", None))
    if not has_ark and not has_dashscope:
        return ""

    candidate_specs: list[str] = []
    if has_ark:
        candidate_specs.append(models.default_spec("audio_understanding"))
    if has_dashscope:
        candidate_specs.append("dashscope:qwen3.8-omni-flash")

    for spec in candidate_specs:
        try:
            aud_llm, aud_id = models.resolve_llm(spec)
            audio_urls, file_ids = await _prepare_ark_audio_inputs(
                aud_llm=aud_llm,
                audio_url=audio_url,
                aout=aout,
                media=media,
                storage=storage,
                local_fallback_path=local_fallback_path,
                dur_sec=dur_sec,
                work_dir=work_dir,
            )
            if not audio_urls and not file_ids:
                continue

            sub_audit = await begin_audit(
                category="vlm",
                provider=getattr(aud_llm, "provider_name", None),
                model_id=aud_id,
                action="subtitle_extract",
                input_summary="音频台词转写",
                input_payload={
                    "mode": "transcribe",
                    "audio_url_count": len(audio_urls),
                    "file_count": len(file_ids),
                    "duration_sec": dur_sec,
                },
                params={"thinking_enabled": False, "mode": "transcribe"},
                user_id=requester_user_id,
            )
            try:
                with sub_audit.bind():
                    res = await aud_llm.generate_text(
                        TextGenerationRequest(
                            model_id=aud_id,
                            prompt=(
                                "请逐句准确提取并转写这段音频中的全部人声台词或歌词，每句一行，只输出纯台词文本；"
                                "若音频为纯音乐且无人声台词，请仅输出空字符串，不要输出任何解释或旁注。"
                            ),
                            audio_urls=audio_urls,
                            file_ids=file_ids,
                            thinking_enabled=False,
                        )
                    )
            except BaseException as exc:
                st = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                await sub_audit.finish(status=st, error=exc)
                raise
            cleaned = (res.text or "").strip()
            await sub_audit.finish(
                status="success",
                usage=getattr(res, "usage", None),
                vendor_request_id=getattr(res, "vendor_request_id", None),
                duration_sec=dur_sec,
                output_summary=cleaned or None,
                output_payload={"text_length": len(cleaned)},
            )
            if _is_non_speech_reply(cleaned):
                return ""
            if cleaned:
                return cleaned
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Multimodal audio transcription (%s) failed: %s", spec, exc)
    return ""


async def _run_ark_tier2_subtitle_extraction(
    *,
    models: Any,
    audio_url: str,
    aout: dict[str, Any],
    media: Any,
    storage: StorageProvider,
    known_dialogue: str = "",
    local_fallback_path: Path | None = None,
    dur_sec: float = 0.0,
    work_dir: Path | None = None,
    is_sa15: bool = False,
) -> tuple[str, str]:
    """Tier 2 subtitle extraction via Ark `doubao-seed-2-1-lite` or Bailian `qwen3.8-omni-flash`."""
    settings = getattr(models, "settings", None) if models is not None else None
    has_ark = bool(getattr(settings, "volcengine_ark_api_key", None))
    has_dashscope = bool(getattr(settings, "dashscope_api_key", None))
    if not has_ark and not has_dashscope:
        return "", ""

    clean_known = known_dialogue.strip()
    align_source = (
        _extract_dialogue_for_subtitle_fallback(clean_known, force_strip=True)
        if (clean_known and is_sa15)
        else clean_known
    )
    if clean_known:
        prompt = (
            "请根据音频内容，为下方已知台词精准对齐起止时间戳，严格保留原文文字不得增删或改写。\n"
            "每句一行，严格按以下格式输出（时间单位为秒，保留两位小数）：\n"
            "[开始秒-结束秒]原文句子\n"
            "例如：[0.00-2.35]第一句台词。\n"
            "若音频完全无人声，请仅输出空字符串，不要输出任何解释或旁注。\n\n"
            f"已知台词：\n{align_source[:6000]}"
        )
    else:
        prompt = (
            "请对这段音频进行精准语音识别并附带说话人区分与句级起止时间戳（时间单位为秒，保留两位小数）。\n"
            "每句一行，严格按以下格式输出：\n"
            "[spk1][开始秒-结束秒]台词原文\n"
            "例如：[spk1][0.00-2.40]你好，欢迎光临。\n"
            "若为单人说话也请标注 [spk1]；若音频为纯音乐或纯环境音效且无人声台词，"
            "请仅输出空字符串，不要输出任何解释或旁注。"
        )
    tier2_mode = "align" if clean_known else "diarized_asr"

    candidate_specs: list[str] = []
    if has_ark:
        candidate_specs.append(models.default_spec("audio_understanding"))
    if has_dashscope:
        candidate_specs.append("dashscope:qwen3.8-omni-flash")

    fallback_plain_out = ""
    for spec in candidate_specs:
        try:
            aud_llm, aud_id = models.resolve_llm(spec)
            audio_urls, file_ids = await _prepare_ark_audio_inputs(
                aud_llm=aud_llm,
                audio_url=audio_url,
                aout=aout,
                media=media,
                storage=storage,
                local_fallback_path=local_fallback_path,
                dur_sec=dur_sec if dur_sec > 0 else None,
                work_dir=work_dir,
            )
            if not audio_urls and not file_ids:
                continue

            tier2_audit = await begin_audit(
                category="vlm",
                provider=getattr(aud_llm, "provider_name", None),
                model_id=aud_id,
                action="subtitle_extract",
                input_summary=f"音频字幕提取 ({'时间轴对齐' if clean_known else '说话人转写'})",
                input_payload={
                    "mode": tier2_mode,
                    "has_known_dialogue": bool(clean_known),
                    "audio_url_count": len(audio_urls),
                    "file_count": len(file_ids),
                    "duration_sec": dur_sec if dur_sec > 0 else None,
                },
                params={"thinking_enabled": False, "mode": tier2_mode, "is_sa15": is_sa15},
            )
            try:
                with tier2_audit.bind():
                    res = await aud_llm.generate_text(
                        TextGenerationRequest(
                            model_id=aud_id,
                            prompt=prompt,
                            audio_urls=audio_urls,
                            file_ids=file_ids,
                            thinking_enabled=False,
                        )
                    )
            except BaseException as exc:
                st = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                await tier2_audit.finish(status=st, error=exc)
                raise
            raw_out = (res.text or "").strip()
            await tier2_audit.finish(
                status="success",
                usage=getattr(res, "usage", None),
                vendor_request_id=getattr(res, "vendor_request_id", None),
                duration_sec=dur_sec if dur_sec > 0 else None,
                output_summary=raw_out or None,
                output_payload={"text_length": len(raw_out), "mode": tier2_mode},
            )
            if _is_non_speech_reply(raw_out):
                return "", ""

            srt_md, plain_txt = _parse_ark_timed_lines_to_srt_markdown(
                raw_out,
                total_duration=dur_sec,
            )
            if srt_md:
                return srt_md, plain_txt or align_source
            if not clean_known and raw_out and not fallback_plain_out:
                fallback_plain_out = raw_out
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Tier 2 subtitle alignment/ASR (%s) failed: %s", spec, exc)

    if fallback_plain_out:
        return "", fallback_plain_out
    return "", ""


async def _extract_timed_srt_via_ark_if_configured(
    *,
    db: AsyncSession,
    requester_user_id: str,
    audio_url: str,
    aout: dict[str, Any],
    media: Any,
    storage: StorageProvider,
    known_dialogue: str = "",
    local_fallback_path: Path | None = None,
    dur_sec: float = 0.0,
    work_dir: Path | None = None,
    is_sa15: bool = False,
) -> tuple[str, str]:
    """Tier 2 subtitle extraction via Ark `doubao-seed-2-1-lite-260915` (alignment or diarized ASR).

    Returns `(srt_markdown, extracted_plain_text)`. If timestamps fail to parse, `srt_markdown` is `""`
    while `extracted_plain_text` may still hold recognized speech for Tier 3 fallback.
    """
    if not requester_user_id:
        return "", ""
    try:
        models = await resolve_user_registry(db, requester_user_id)
    except Exception as exc:
        logger.warning("Failed to resolve user registry for Tier 2 Ark subtitle extraction: %s", exc)
        return "", ""
    with audit_scope(user_id=requester_user_id):
        return await _run_ark_tier2_subtitle_extraction(
            models=models,
            audio_url=audio_url,
            aout=aout,
            media=media,
            storage=storage,
            known_dialogue=known_dialogue,
            local_fallback_path=local_fallback_path,
            dur_sec=dur_sec,
            work_dir=work_dir,
            is_sa15=is_sa15,
        )


async def extract_subtitles_via_ark_waterfall(
    *,
    models: Any,
    storage: Any,
    node: Any,
    audio_url: str,
    dialogue_hint: str = "",
    probed_duration: float | None = None,
    local_fallback_path: Path | None = None,
    media: Any = None,
    work_dir: Path | None = None,
) -> tuple[str, str]:
    """Single source of truth 3-tier SRT subtitle extraction waterfall.

    Tier 1: Native Seed Audio 1.5 `subtitle_srt`/`subtitle_source_srt` or timed `subtitle` sentences.
    Tier 2: Volcengine Ark alignment / diarized ASR (with FFmpeg transcode & SSRF check).
    Tier 3: Deterministic duration-weighted SRT fallback (with Seed Audio 1.5 stage-direction stripping).

    Returns `(subtitle_markdown, dialogue_summary)`, or `("", "")` if no speech is available.
    """
    if isinstance(node, dict):
        aout = dict(node.get("output") or {})
        node_cfg = dict(node.get("config") or {})
        base_title = str(node.get("title") or "音频").strip()[:140]
    else:
        aout = dict(getattr(node, "output", None) or {})
        node_cfg = dict(getattr(node, "config", None) or {})
        base_title = str(getattr(node, "title", None) or "音频").strip()[:140]

    eff_probed_dur = 0.0
    if probed_duration is not None:
        try:
            pd_f = float(probed_duration)
            if pd_f > 0:
                eff_probed_dur = pd_f
        except (TypeError, ValueError):
            eff_probed_dur = 0.0
    if eff_probed_dur <= 0.0 and local_fallback_path is not None and local_fallback_path.is_file():
        try:
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            eff_probed_dur = await asyncio.to_thread(
                probe_audio_duration_sync, ffmpeg_exe, local_fallback_path
            )
        except Exception:
            eff_probed_dur = 0.0
    if eff_probed_dur <= 0.0:
        try:
            eff_probed_dur = max(0.5, float(aout.get("duration") or 2.4))
        except (TypeError, ValueError):
            eff_probed_dur = 2.4

    hint_txt = (dialogue_hint or "").strip()
    out_txt = str(aout.get("transcript") or aout.get("text") or "").strip()
    cfg_prompt = str(node_cfg.get("prompt") or "").strip()
    cfg_params = node_cfg.get("params") if isinstance(node_cfg.get("params"), dict) else {}
    purpose_norm = str(cfg_params.get("purpose") or aout.get("purpose") or "").strip().lower()
    if purpose_norm == "music" and re.match(
        r"^\s*(?:【[^】]*】\s*)?(?:配音|旁白|独白|台词|对白|人声)",
        base_title,
    ):
        purpose_norm = "voice"
    is_music_or_sfx = purpose_norm in ("music", "sfx", "bgm")
    is_sa15_node = is_seed_audio_1_5_model(
        str(aout.get("model_id") or node_cfg.get("model") or "")
    )
    has_timed_transcript = bool(
        out_txt and (_TIMED_LINE_RE.search(out_txt) or _TIMED_COLON_SEC_RE.search(out_txt))
    )

    known_dialogue = ""
    if hint_txt:
        known_dialogue = hint_txt
    elif (not is_music_or_sfx or has_timed_transcript) and out_txt and not _is_generic_upload_prompt(out_txt):
        known_dialogue = out_txt
    elif not is_music_or_sfx and cfg_prompt and not _is_generic_upload_prompt(cfg_prompt):
        known_dialogue = cfg_prompt

    has_timed_known = bool(
        known_dialogue
        and (_TIMED_LINE_RE.search(known_dialogue) or _TIMED_COLON_SEC_RE.search(known_dialogue))
    )
    clean_known_summary = (
        _extract_dialogue_for_subtitle_fallback(known_dialogue, force_strip=True)
        if (known_dialogue and (is_sa15_node or has_timed_known))
        else known_dialogue
    )

    srt_md = ""
    dialogue_text = clean_known_summary

    # Tier 1: Direct reuse of Seed Audio 1.5 native SRT or Seed Audio 1.0 real timed sentences
    if not hint_txt:
        srt_tgt = str(aout.get("subtitle_srt") or "").strip()
        srt_src = str(aout.get("subtitle_source_srt") or "").strip()
        if srt_tgt and srt_src:
            srt_md = (
                "# 翻配双语字幕 (SRT)\n\n"
                "## 目标语言字幕\n\n"
                f"{srt_tgt}\n\n"
                "## 源语言字幕\n\n"
                f"{srt_src}\n"
            )
        elif srt_tgt:
            srt_md = (
                srt_tgt + "\n"
                if srt_tgt.startswith("#")
                else f"# 音频字幕 (SRT 时间轴)\n\n{srt_tgt}\n"
            )
        elif srt_src:
            srt_md = (
                srt_src + "\n"
                if srt_src.startswith("#")
                else f"# 音频源语言字幕 (SRT 时间轴)\n\n{srt_src}\n"
            )
        else:
            raw_sub = aout.get("subtitle")
            if _has_timed_raw_subtitle(raw_sub):
                srt_md = _build_subtitle_markdown(
                    known_dialogue,
                    raw_subtitle=raw_sub,
                    total_duration=eff_probed_dur,
                    strip_stage_directions=is_sa15_node,
                )
            elif (not is_music_or_sfx or has_timed_transcript) and out_txt:
                parsed_srt, parsed_plain = _parse_ark_timed_lines_to_srt_markdown(
                    out_txt,
                    total_duration=eff_probed_dur,
                )
                if parsed_srt:
                    srt_md = parsed_srt
                    dialogue_text = parsed_plain

    # Tier 2: Volcengine Ark `doubao-seed-2-1-lite-260915` or Bailian `qwen3.8-omni-flash` alignment / diarized ASR
    wf_settings = getattr(models, "settings", None) if models is not None else None
    if not srt_md and models is not None and (
        getattr(wf_settings, "volcengine_ark_api_key", None)
        or getattr(wf_settings, "dashscope_api_key", None)
    ):
        eff_media = media
        if eff_media is None and local_fallback_path is not None and local_fallback_path.is_file():
            f_size = local_fallback_path.stat().st_size
            f_bytes: bytes | None = None
            if f_size <= ARK_AUDIO_BASE64_MAX_BYTES:
                f_bytes = await asyncio.to_thread(local_fallback_path.read_bytes)
            eff_media = LoadedMedia(
                url=audio_url,
                mime_type=str(aout.get("mime_type") or ""),
                data=f_bytes,
                size=f_size,
                local_path=local_fallback_path,
            )
        wf_node_id = (
            node.get("id") if isinstance(node, dict) else getattr(node, "id", None)
        )
        wf_canvas_id = (
            node.get("canvas_id") if isinstance(node, dict) else getattr(node, "canvas_id", None)
        )
        with audit_scope(canvas_id=wf_canvas_id, node_id=wf_node_id):
            ark_srt, ark_plain = await _run_ark_tier2_subtitle_extraction(
                models=models,
                audio_url=audio_url,
                aout=aout,
                media=eff_media,
                storage=storage,
                known_dialogue=known_dialogue,
                local_fallback_path=local_fallback_path,
                dur_sec=eff_probed_dur,
                work_dir=work_dir,
                is_sa15=is_sa15_node,
            )
        if ark_srt:
            srt_md = ark_srt
            dialogue_text = ark_plain or clean_known_summary
        elif not dialogue_text and ark_plain:
            dialogue_text = ark_plain

    # Tier 3: Deterministic duration-weighted SRT fallback (skip music/sfx prompt, strip 1.5 cues)
    if not srt_md:
        if not dialogue_text:
            return "", ""
        raw_sub_fb = aout.get("subtitle") if not hint_txt else None
        srt_md = _build_subtitle_markdown(
            known_dialogue or dialogue_text,
            raw_subtitle=raw_sub_fb,
            total_duration=eff_probed_dur,
            strip_stage_directions=is_sa15_node,
        )
    if not dialogue_text:
        dialogue_text = _extract_subtitle_summary_snippet(srt_md, base_title)
    return srt_md, dialogue_text


async def execute_node_audio_clip(
    *,
    db: AsyncSession,
    node: CanvasNode,
    payload: NodeAudioClipRequest,
    requester_user_id: str,
    storage: StorageProvider | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Run lossless FFmpeg audio studio processing (`process`) or SRT extraction (`extract_subtitles`)."""
    if node.node_type != "audio":
        raise HTTPException(status_code=400, detail="仅音频节点支持无损裁剪、调音与字幕提取")

    node_id = node.id
    canvas_id = node.canvas_id
    node_title = node.title or "音频"
    base_title = node_title.strip()[:140]
    aout = dict(node.output or {})
    node_cfg = dict(node.config or {})
    aparams = (
        dict(node_cfg.get("params") or {})
        if isinstance(node_cfg.get("params"), dict)
        else {}
    )
    aout_source_low = str(aout.get("source") or "").strip().lower()
    src_is_uploaded = bool(
        aout_source_low != "generated"
        and (
            aout.get("is_uploaded")
            or aout_source_low == "upload"
            or node_cfg.get("is_uploaded")
            or str(node_cfg.get("source") or "").strip().lower() == "upload"
            or aparams.get("is_uploaded")
            or str(aparams.get("source") or "").strip().lower() == "upload"
        )
    )
    node_pos_x = float(node.position_x)
    node_pos_y = float(node.position_y)
    node_width = float(node.width or 300.0)
    node_height = float(node.height or 200.0)

    audio_url = str(aout.get("url") or "").strip()
    if not audio_url:
        raise HTTPException(
            status_code=400,
            detail="所选音频节点尚未生成或上传音频文件，请先生成音频后再处理",
        )

    store = storage or get_storage_provider()
    user_models: Any = None
    if payload.mode == "extract_subtitles" and requester_user_id:
        try:
            user_models = await resolve_user_registry(db, requester_user_id)
        except Exception as reg_exc:
            logger.warning(
                "Failed to resolve user registry for subtitle waterfall: %s",
                reg_exc,
            )
            user_models = None

    # Pre-authorize storage object key BEFORE releasing read-only DB transaction
    preauth_keys: set[str] = set()
    if audio_url and not audio_url.startswith("data:"):
        obj_key = _extract_storage_object_key(aout, audio_url, store)
        norm_key = normalize_storage_object_key(obj_key) if obj_key else None
        if norm_key and await _is_local_object_key_authorized(
            norm_key,
            node=node,
            db=db,
            requester_user_id=requester_user_id,
        ):
            preauth_keys.add(norm_key)

    # Release idle read-only transaction before media download / FFmpeg / VLM / upload
    # (commit preserves expire_on_commit=False for caller-held ORM instances)
    if commit:
        await release_readonly_tx(db)

    media = await load_node_media(
        node,
        store,
        max_inline_bytes=AUDIO_CLIP_MAX_BYTES,
        db=None,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauth_keys,
    )
    if media is None or (media.local_path is None and not media.data) or media.mime_type == "image/svg+xml":
        raise HTTPException(
            status_code=400,
            detail=f"无法读取音频节点「{node_title or node_id}」的音频文件",
        )

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    now_iso = datetime.now(UTC).isoformat()
    node_snapshot: dict[str, Any] = {
        "id": node_id,
        "canvas_id": canvas_id,
        "title": node_title,
        "output": aout,
        "config": node_cfg,
    }

    srt_md = ""
    dialogue_text = ""
    out_bytes = b""
    actual_dur = 0.0
    eff_probed_dur = 0.0
    cancel_token = SubprocessCancelToken()
    ctx_tok = activate_subprocess_cancel_token(cancel_token)
    try:
        with tempfile.TemporaryDirectory(prefix="lumen_audio_clip_") as tmpdir_str:
            tmpdir = Path(tmpdir_str)
            try:
                if media.local_path is not None and media.local_path.is_file():
                    src_path = media.local_path
                else:
                    assert media.data is not None
                    ext = mimetypes.guess_extension(media.mime_type) or ".wav"
                    src_path = tmpdir / f"source{ext}"
                    await asyncio.to_thread(src_path.write_bytes, media.data)

                try:
                    probed_dur = await asyncio.to_thread(
                        probe_audio_duration_sync, ffmpeg_exe, src_path
                    )
                    fallback_dur = max(0.5, float(aout.get("duration") or 2.4))
                    eff_probed_dur = probed_dur if probed_dur > 0 else fallback_dur

                    if payload.mode == "process":
                        start_sec = max(0.0, float(payload.start_sec or 0.0))
                        eff_end = (
                            float(payload.end_sec)
                            if payload.end_sec is not None
                            else eff_probed_dur
                        )
                        if probed_dur > 0:
                            eff_end = min(eff_end, probed_dur)
                        if eff_end - start_sec < 0.2:
                            raise HTTPException(
                                status_code=400,
                                detail="音频裁剪片段有效时长不能少于 0.2 秒，请检查起止时间范围",
                            )

                        out_bytes, actual_dur = await asyncio.to_thread(
                            _run_audio_process_sync,
                            ffmpeg_exe=ffmpeg_exe,
                            in_path=src_path,
                            start_sec=start_sec,
                            eff_end=eff_end,
                            fade_in_sec=float(payload.fade_in_sec or 0.0),
                            fade_out_sec=float(payload.fade_out_sec or 0.0),
                            volume_gain_db=float(payload.volume_gain_db or 0.0),
                            normalize_loudness=bool(payload.normalize_loudness),
                            pitch_semitones=float(payload.pitch_semitones or 0.0),
                            speed=float(payload.speed or 1.0),
                            output_format=payload.output_format,
                            work_dir=tmpdir,
                        )
                    else:
                        out_bytes = b""
                        actual_dur = eff_probed_dur
                        # Run Tier 1 / Tier 2 / Tier 3 subtitle extraction waterfall
                        # while `src_path` is alive in `tmpdir`!
                        with audit_scope(
                            user_id=requester_user_id,
                            canvas_id=canvas_id,
                            node_id=node_id,
                        ):
                            srt_md, dialogue_text = await extract_subtitles_via_ark_waterfall(
                                models=user_models,
                                storage=store,
                                node=node_snapshot,
                                audio_url=audio_url,
                                dialogue_hint=payload.dialogue_hint or "",
                                probed_duration=eff_probed_dur,
                                local_fallback_path=src_path,
                                media=media,
                                work_dir=tmpdir,
                            )
                        if not srt_md:
                            raise HTTPException(
                                status_code=400,
                                detail="未检测到可切轴的配音台词，请在输入框补充台词文本后再提取 SRT 字幕",
                            )
                except subprocess.TimeoutExpired as exc:
                    raise HTTPException(
                        status_code=504, detail="音频处理超时，请缩短片段后重试"
                    ) from exc
                except RuntimeError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                if cancel_token.has_active_procs():
                    await asyncio.to_thread(cancel_token.cancel_and_kill_all, 3.0)
                else:
                    cancel_token.cancel_and_kill_all(0.2)
    finally:
        reset_subprocess_cancel_token(ctx_tok)

    if payload.mode == "process":
        is_personal_export = (not payload.save_to_canvas) and bool(requester_user_id)
        audio_category = (
            f"users/{requester_user_id}/exports/audio_clips"
            if is_personal_export
            else f"canvas/{canvas_id}/audio_clips"
        )
        out_mime = "audio/mpeg" if payload.output_format == "mp3" else "audio/wav"
        out_ext = ".mp3" if payload.output_format == "mp3" else ".wav"
        obj_key = store.build_object_key(
            category=audio_category,
            filename=f"audio_clip{out_ext}",
            content_type=out_mime,
        )
        uploaded_keys: list[str] = []
        db_persisted = False
        new_node: CanvasNode | None = None
        new_edge: CanvasEdge | None = None
        updated_grp: CanvasNode | None = None
        try:
            stored = await store.put_bytes(out_bytes, object_key=obj_key, content_type=out_mime)
            uploaded_keys.append(stored.object_key)

            live_node = await db.get(CanvasNode, node_id)
            if live_node is not None:
                node_pos_x = float(live_node.position_x)
                node_pos_y = float(live_node.position_y)
                node_width = float(live_node.width or 300.0)
                node_height = float(live_node.height or 200.0)

            new_nid = generate_id("nod") if payload.save_to_canvas else None
            new_title = f"{base_title} · 音频精修"[:200]
            asset = Asset(
                canvas_id=None if is_personal_export else canvas_id,
                media_type="audio",
                storage_provider=stored.provider,
                object_key=stored.object_key,
                public_url=stored.public_url,
                thumbnail_url=stored.public_url,
                mime_type=out_mime,
                file_size=stored.size,
                meta={
                    "user_id": requester_user_id,
                    "source_node_id": None if is_personal_export else (new_nid or node_id),
                    "title": new_title,
                    "prompt": "FFmpeg 音频精修",
                    "saved": False,
                    **({"source": "upload", "is_uploaded": True} if src_is_uploaded else {}),
                    **({"export_only": True} if is_personal_export else {}),
                },
            )
            db.add(asset)
            await db.flush()

            if payload.save_to_canvas and new_nid is not None:
                all_cvs_nodes = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(CanvasNode.canvas_id == canvas_id)
                        )
                    ).all()
                )
                dur_round = round(actual_dur, 2)
                carried_text = str(aout.get("text") or "").strip()
                src_purpose = str(
                    ((node.config or {}).get("params") or {}).get("purpose")
                    or (node.output or {}).get("purpose")
                    or aparams.get("purpose")
                    or aout.get("purpose")
                    or ""
                ).strip().lower()
                if src_purpose == "music" and (
                    re.match(
                        r"^\s*(?:【[^】]*】\s*)?(?:配音|旁白|独白|台词|对白|人声)",
                        str(node.title or ""),
                    )
                    or re.match(
                        r"^\s*(?:【[^】]*】\s*)?(?:配音|旁白|独白|台词|对白|人声)",
                        str(new_title or ""),
                    )
                ):
                    src_purpose = "voice"
                eff_purpose = src_purpose or "voice"
                if live_node is not None:
                    pos_x, pos_y = _compute_semantic_position(
                        placement="right_of",
                        anchor_node=live_node,
                        nodes=all_cvs_nodes,
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=None,
                        node_w=node_width,
                        node_h=node_height,
                        modality="audio",
                    )
                else:
                    pos_x = round(node_pos_x + 360.0, 1)
                    pos_y = round(node_pos_y, 1)
                base_entry: dict[str, Any] = {
                    "url": stored.public_url,
                    "thumbnail_url": stored.public_url,
                    "object_key": stored.object_key,
                    "mime_type": out_mime,
                    "size_bytes": stored.size,
                    "asset_id": asset.id,
                    "duration": dur_round,
                    "purpose": eff_purpose,
                    **({"text": carried_text} if carried_text else {}),
                    **({"source": "upload", "is_uploaded": True} if src_is_uploaded else {}),
                }
                ver_item = {
                    "version": 1,
                    "prompt": new_title,
                    "created_at": now_iso,
                    **base_entry,
                }
                new_node = CanvasNode(
                    id=new_nid,
                    canvas_id=canvas_id,
                    node_type="audio",
                    title=new_title,
                    status="done",
                    execution_mode="manual",
                    position_x=pos_x,
                    position_y=pos_y,
                    width=node_width,
                    height=node_height,
                    config={
                        "prompt": carried_text or new_title,
                        "params": {
                            "format": payload.output_format,
                            "duration": max(1, round(actual_dur)),
                            "purpose": eff_purpose,
                            **({"source": "upload", "is_uploaded": True} if src_is_uploaded else {}),
                        },
                    },
                    output={
                        **base_entry,
                        "active_version": 1,
                        "versions": [ver_item],
                        "error": None,
                    },
                    summary=f"{new_title} ({dur_round}s)",
                    version=1,
                )
                db.add(new_node)
                if live_node is not None:
                    new_edge = CanvasEdge(
                        id=generate_id("edg"),
                        canvas_id=canvas_id,
                        source_node_id=live_node.id,
                        target_node_id=new_nid,
                        edge_meta={"relation": "derived"},
                    )
                    db.add(new_edge)
                await db.flush()

                parent_grp = _find_containing_group(node_id, all_cvs_nodes)
                if parent_grp is not None:
                    gcfg = dict(parent_grp.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if new_nid not in mids:
                        mids.append(new_nid)
                        gcfg["member_node_ids"] = mids
                        parent_grp.config = gcfg
                        flag_modified(parent_grp, "config")
                        by_id_map = {cn.id: cn for cn in [*all_cvs_nodes, new_node]}
                        _recompute_group_bounds(parent_grp, by_id_map)
                        updated_grp = parent_grp

            if commit:
                await db.commit()
            else:
                await db.flush()
            db_persisted = True
        except BaseException:
            if not db_persisted:
                await cleanup_orphan_storage_keys(store, uploaded_keys)
            raise

        if commit and new_node is not None:
            try:
                import app.api.v1.canvases as _canvases_api

                patch_nodes = [serialize_node_for_sse(new_node)]
                if updated_grp is not None:
                    patch_nodes.append(serialize_node_for_sse(updated_grp))
                await _canvases_api.publish_canvas_event(
                    canvas_id,
                    CanvasEvent(
                        type="canvas.patch",
                        canvas_id=canvas_id,
                        data={
                            "actor": "user",
                            "nodes": patch_nodes,
                            "edges": (
                                [serialize_edge_for_sse(new_edge)]
                                if new_edge is not None
                                else []
                            ),
                        },
                    ),
                )
            except Exception:
                pass

        return {
            "url": stored.public_url,
            "node_id": new_node.id if new_node is not None else None,
            "subtitle_text": None,
            "duration_seconds": round(actual_dur, 2),
            "size_bytes": stored.size,
        }

    # mode == "extract_subtitles" (SRT waterfall already computed while `src_path` was alive in `tmpdir`)
    sub_node: CanvasNode | None = None
    sub_edge: CanvasEdge | None = None
    updated_sub_grp: CanvasNode | None = None

    if payload.save_to_canvas:
        live_node = await db.get(CanvasNode, node_id)
        if live_node is None:
            raise HTTPException(status_code=404, detail="源音频节点不存在或已被删除")
        out_edges = list(
            (
                await db.scalars(
                    select(CanvasEdge).where(
                        CanvasEdge.canvas_id == canvas_id,
                        CanvasEdge.source_node_id == live_node.id,
                    )
                )
            ).all()
        )
        existing_sub: CanvasNode | None = None
        for oe in out_edges:
            cand_nd = await db.get(CanvasNode, oe.target_node_id)
            if (
                cand_nd is not None
                and cand_nd.node_type == "text"
                and "音频字幕" in (cand_nd.title or "")
                and not bool((cand_nd.config or {}).get("locked"))
            ):
                existing_sub = cand_nd
                break

        if existing_sub is not None:
            sub_ver = int(existing_sub.version or 1) + 1
            sub_out = dict(existing_sub.output or {})
            sub_vers = list(sub_out.get("versions") or [])
            sub_vers.append(
                {
                    "version": sub_ver,
                    "prompt": "音频字幕提取",
                    "created_at": now_iso,
                    "text": srt_md,
                }
            )
            sub_out.update(
                {
                    "text": srt_md,
                    "mime_type": "text/markdown",
                    "active_version": sub_ver,
                    "versions": sub_vers,
                    "error": None,
                }
            )
            existing_sub.output = sub_out
            existing_sub.version = sub_ver
            existing_sub.status = "done"
            existing_sub.summary = f"音频字幕: {dialogue_text[:60]}"
            flag_modified(existing_sub, "output")
            sub_node = existing_sub
        else:
            all_cvs_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode).where(CanvasNode.canvas_id == canvas_id)
                    )
                ).all()
            )
            sub_x, sub_y = _compute_semantic_position(
                placement="right_of",
                anchor_node=live_node,
                nodes=all_cvs_nodes,
                selected_ids=[],
                point_anchor=None,
                viewport_rect=None,
            )
            sub_id = generate_id("nod")
            sub_node = CanvasNode(
                id=sub_id,
                canvas_id=canvas_id,
                node_type="text",
                title=f"{live_node.title or '音频'} · 音频字幕"[:200],
                status="done",
                execution_mode="manual",
                position_x=sub_x,
                position_y=sub_y,
                width=300.0,
                height=260.0,
                config={
                    "prompt": f"字幕: {dialogue_text[:60]}",
                    "card_color": "amber",
                },
                output={
                    "text": srt_md,
                    "mime_type": "text/markdown",
                    "active_version": 1,
                    "versions": [
                        {
                            "version": 1,
                            "prompt": "音频字幕提取",
                            "created_at": now_iso,
                            "text": srt_md,
                        }
                    ],
                    "error": None,
                },
                summary=f"音频字幕: {dialogue_text[:60]}",
                version=1,
            )
            sub_edge = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=canvas_id,
                source_node_id=live_node.id,
                target_node_id=sub_id,
            )
            db.add(sub_node)
            db.add(sub_edge)
            await db.flush()

            parent_grp = _find_containing_group(live_node.id, all_cvs_nodes)
            if parent_grp is not None:
                gcfg = dict(parent_grp.config or {})
                mids = list(gcfg.get("member_node_ids") or [])
                if sub_id not in mids:
                    mids.append(sub_id)
                    gcfg["member_node_ids"] = mids
                    parent_grp.config = gcfg
                    flag_modified(parent_grp, "config")
                    by_id_map = {cn.id: cn for cn in [*all_cvs_nodes, sub_node]}
                    _recompute_group_bounds(parent_grp, by_id_map)
                    updated_sub_grp = parent_grp

        if commit:
            await db.commit()
        else:
            await db.flush()

        if commit and sub_node is not None:
            try:
                import app.api.v1.canvases as _canvases_api

                patch_nodes = [serialize_node_for_sse(sub_node)]
                if updated_sub_grp is not None:
                    patch_nodes.append(serialize_node_for_sse(updated_sub_grp))
                await _canvases_api.publish_canvas_event(
                    canvas_id,
                    CanvasEvent(
                        type="canvas.patch",
                        canvas_id=canvas_id,
                        data={
                            "actor": "user",
                            "nodes": patch_nodes,
                            "edges": (
                                [serialize_edge_for_sse(sub_edge)]
                                if sub_edge is not None
                                else []
                            ),
                        },
                    ),
                )
            except Exception:
                pass

    return {
        "url": None,
        "node_id": sub_node.id if sub_node is not None else None,
        "subtitle_text": srt_md,
        "duration_seconds": round(eff_probed_dur, 2),
        "size_bytes": len(srt_md.encode("utf-8")),
    }


_SCRIPT_HIGHLIGHT_RE = re.compile(r"\*\*([^\*\r\n]{1,200}?)\*\*")
_SENTENCE_BEAT_RE = re.compile(r"[^。！？!?；;…]+(?:[。！？!?；;…]+(?:\*\*|[”’」』）\)])*)?")
_ALIGN_COMMA_RE = re.compile(r"[，,、]+")
_ALIGN_SIL_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+)")
_ALIGN_SIL_END_RE = re.compile(r"silence_end:\s*(-?[\d.]+)")
_ALIGN_PUNCT_CHARS = frozenset("，,、。！？!?；;…：:“”‘’\"'（）()「」『』【】[]—-~·")
_TRAILING_COMMA_STRIP_CHARS = "，,、；;"
_TRAILING_CLAUSE_STRIP_CHARS = "，,、。；;"


def _visible_script_text(text: str) -> str:
    return _SCRIPT_HIGHLIGHT_RE.sub(r"\1", text) if "**" in text else text


def _strip_trailing_clause_punct(
    text: str,
    punct_chars: str = _TRAILING_CLAUSE_STRIP_CHARS,
) -> str:
    """Strip trailing clause punctuation (both `**重点词**，` and `**重点词，**`) and remove empty `****`."""
    s = (text or "").replace("****", "").strip()
    if not s:
        return ""
    for _ in range(8):
        prev = s
        s = s.rstrip(punct_chars).rstrip()
        if s.endswith("**") and len(s) >= 4 and s.count("**") % 2 == 0:
            inner_trimmed = s[:-2].rstrip(punct_chars).rstrip()
            if len(inner_trimmed) != len(s) - 2:
                s = f"{inner_trimmed}**"
        if "****" in s:
            s = s.replace("****", "").strip()
        if s == prev:
            break
    return s


def _index_highlight_spans(text: str) -> tuple[set[int], set[int]]:
    """Pre-locate genuine `**...**` spans on `text`, returning `(delim_idxs, hi_char_idxs)`."""
    delim_idxs: set[int] = set()
    hi_char_idxs: set[int] = set()
    if "**" in text:
        for m in _SCRIPT_HIGHLIGHT_RE.finditer(text):
            ms, me = m.start(), m.end()
            delim_idxs.update((ms, ms + 1, me - 2, me - 1))
            hi_char_idxs.update(range(ms + 2, me - 2))
    return delim_idxs, hi_char_idxs


def _reconstruct_range_with_highlights(
    text: str,
    seg_s: int,
    seg_e: int,
    delim_idxs: set[int],
    hi_char_idxs: set[int],
) -> str:
    """Project genuine highlight spans onto `text[seg_s:seg_e]` so split clauses always have balanced `**...**`."""
    while seg_s < seg_e and (seg_s in delim_idxs or text[seg_s].isspace()):
        seg_s += 1
    while seg_e > seg_s and ((seg_e - 1) in delim_idxs or text[seg_e - 1].isspace()):
        seg_e -= 1
    if seg_s >= seg_e:
        return ""
    out_chars: list[str] = []
    in_hi = False
    for idx in range(seg_s, seg_e):
        if idx in delim_idxs:
            continue
        is_hi = idx in hi_char_idxs
        if is_hi and not in_hi:
            out_chars.append("**")
            in_hi = True
        elif not is_hi and in_hi:
            out_chars.append("**")
            in_hi = False
        out_chars.append(text[idx])
    if in_hi:
        out_chars.append("**")
    return "".join(out_chars).replace("****", "").strip()


def _split_range_at_middle_comma(
    text: str,
    seg_s: int,
    seg_e: int,
    delim_idxs: set[int],
    max_clause_chars: int,
    *,
    _depth: int = 0,
) -> list[tuple[int, int]]:
    while seg_s < seg_e and (seg_s in delim_idxs or text[seg_s].isspace()):
        seg_s += 1
    while seg_e > seg_s and ((seg_e - 1) in delim_idxs or text[seg_e - 1].isspace()):
        seg_e -= 1
    if seg_s >= seg_e:
        return []
    vis_len = sum(1 for idx in range(seg_s, seg_e) if idx not in delim_idxs)
    if vis_len <= max_clause_chars or _depth >= 3:
        return [(seg_s, seg_e)]

    candidates: list[tuple[float, int]] = []
    half_target = vis_len * 0.5
    for m in _ALIGN_COMMA_RE.finditer(text, seg_s, seg_e):
        split_at = m.end()
        left_vis = sum(
            1
            for idx in range(seg_s, split_at)
            if idx not in delim_idxs and not text[idx].isspace()
        )
        right_vis = sum(
            1
            for idx in range(split_at, seg_e)
            if idx not in delim_idxs and not text[idx].isspace()
        )
        if left_vis < 2 or right_vis < 2:
            continue
        candidates.append((abs(left_vis - half_target), split_at))
    if not candidates:
        return [(seg_s, seg_e)]
    _, best_split = min(candidates, key=lambda it: it[0])
    return [
        *_split_range_at_middle_comma(
            text, seg_s, best_split, delim_idxs, max_clause_chars, _depth=_depth + 1
        ),
        *_split_range_at_middle_comma(
            text, best_split, seg_e, delim_idxs, max_clause_chars, _depth=_depth + 1
        ),
    ]


def _split_long_clause_at_middle_comma(
    clause: str,
    max_clause_chars: int,
    *,
    _depth: int = 0,
) -> list[str]:
    cleaned = (clause or "").replace("****", "").strip()
    if not cleaned:
        return []
    delim_idxs, hi_char_idxs = _index_highlight_spans(cleaned)
    ranges = _split_range_at_middle_comma(
        cleaned, 0, len(cleaned), delim_idxs, max_clause_chars, _depth=_depth
    )
    if len(ranges) <= 1:
        reconstructed = _reconstruct_range_with_highlights(
            cleaned, 0, len(cleaned), delim_idxs, hi_char_idxs
        )
        return [reconstructed] if reconstructed else []
    out: list[str] = []
    for r_idx, (rs, re_idx) in enumerate(ranges):
        sub = _reconstruct_range_with_highlights(
            cleaned, rs, re_idx, delim_idxs, hi_char_idxs
        )
        if r_idx < len(ranges) - 1:
            sub = _strip_trailing_clause_punct(sub, _TRAILING_COMMA_STRIP_CHARS)
        if sub:
            out.append(sub)
    return out


def _split_script_into_punchy_clauses(script_text: str, max_clause_chars: int) -> list[str]:
    raw = (script_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return []
    eff_max = max(4, int(max_clause_chars))
    clauses: list[str] = []
    for line in raw.split("\n"):
        cleaned_ln = line.replace("****", "").strip()
        if not cleaned_ln:
            continue
        delim_idxs, hi_char_idxs = _index_highlight_spans(cleaned_ln)
        beat_ranges = [
            (m.start(), m.end())
            for m in _SENTENCE_BEAT_RE.finditer(cleaned_ln)
            if m.group(0).strip()
        ]
        if not beat_ranges:
            beat_ranges = [(0, len(cleaned_ln))]
        for bs, be in beat_ranges:
            sub_ranges = _split_range_at_middle_comma(
                cleaned_ln, bs, be, delim_idxs, eff_max
            )
            for s_idx, (rs, re_idx) in enumerate(sub_ranges):
                piece = _reconstruct_range_with_highlights(
                    cleaned_ln, rs, re_idx, delim_idxs, hi_char_idxs
                )
                if not piece:
                    continue
                if s_idx < len(sub_ranges) - 1:
                    piece = _strip_trailing_clause_punct(
                        piece, _TRAILING_COMMA_STRIP_CHARS
                    )
                if piece:
                    clauses.append(piece)
    return [c for c in clauses if c]


def _probe_silences_and_duration_sync(
    media_source: bytes | str | Path,
    fallback_duration_sec: float,
) -> tuple[float, list[tuple[float, float]]]:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    tmp_file: Path | None = None
    try:
        if isinstance(media_source, bytes | bytearray | memoryview):
            with tempfile.NamedTemporaryFile(
                prefix="lumen_align_", suffix=".wav", delete=False
            ) as tf:
                tf.write(bytes(media_source))
                tmp_file = Path(tf.name)
            src_path = tmp_file
        else:
            src_path = Path(media_source)

        if not src_path.is_file():
            return max(0.4, float(fallback_duration_sec or 5.0)), []

        proc = run_ffmpeg_killable(
            [
                ffmpeg_exe,
                "-hide_banner",
                "-nostats",
                "-vn",
                "-threads",
                "2",
                "-i",
                str(src_path),
                "-af",
                "silencedetect=noise=-32dB:d=0.10",
                "-f",
                "null",
                "-",
            ],
            timeout=15,
        )
        stderr = proc.stderr or ""
        dur = 0.0
        m_dur = _DURATION_RE.search(stderr)
        if m_dur:
            dur = (
                int(m_dur.group(1)) * 3600
                + int(m_dur.group(2)) * 60
                + float(m_dur.group(3))
            )
        if dur <= 0 and src_path.suffix.lower() == ".wav":
            try:
                with wave.open(str(src_path), "rb") as wf:
                    rate = wf.getframerate()
                    if rate > 0:
                        dur = wf.getnframes() / float(rate)
            except Exception:
                pass
        if dur <= 0:
            dur = max(0.4, float(fallback_duration_sec or 5.0))

        silences: list[tuple[float, float]] = []
        cur_start: float | None = None
        for ln in stderr.splitlines():
            ms = _ALIGN_SIL_START_RE.search(ln)
            if ms:
                cur_start = max(0.0, float(ms.group(1)))
            me = _ALIGN_SIL_END_RE.search(ln)
            if me:
                s_end = min(dur, max(0.0, float(me.group(1))))
                s_st = cur_start if cur_start is not None else 0.0
                if s_end > s_st + 1e-4:
                    silences.append((s_st, s_end))
                cur_start = None
        if cur_start is not None and dur > cur_start + 1e-4:
            silences.append((cur_start, dur))
        silences.sort(key=lambda pair: (pair[0], pair[1]))
        return dur, silences
    except Exception:
        return max(0.4, float(fallback_duration_sec or 5.0)), []
    finally:
        if tmp_file is not None:
            tmp_file.unlink(missing_ok=True)


def align_script_to_audio_pauses_sync(
    media_source: bytes | str | Path,
    script_text: str,
    *,
    fallback_duration_sec: float = 5.0,
    max_clause_chars: int = 15,
) -> list[dict[str, Any]]:
    """Deterministically (<200ms, zero-LLM) split `script_text` into punchy clauses and snap cues
    to real acoustic pauses detected via FFmpeg `silencedetect=noise=-32dB:d=0.10`."""
    raw_clauses = _split_script_into_punchy_clauses(script_text, max_clause_chars)
    clause_pairs = [
        (rc, _strip_trailing_clause_punct(rc))
        for rc in raw_clauses
    ]
    clause_pairs = [(rc, dc) for rc, dc in clause_pairs if dc]
    if not clause_pairs:
        return []
    clauses = [rc for rc, _ in clause_pairs]
    display_clauses = [dc for _, dc in clause_pairs]

    dur, silences = _probe_silences_and_duration_sync(media_source, fallback_duration_sec)

    # Identify leading silence (`speech_start`), trailing silence (`speech_end`), & internal pauses
    max_lead = min(0.8, dur * 0.2)
    raw_lead = silences[0][1] if (silences and silences[0][0] <= 0.05) else 0.0
    speech_start = max(0.0, min(max_lead, raw_lead))

    min_trail = min(dur, max(speech_start + 0.3, dur * 0.75))
    raw_trail = silences[-1][0] if (silences and silences[-1][1] >= dur - 0.05) else dur
    speech_end = max(min_trail, min(dur, raw_trail))
    if speech_end <= speech_start + 0.05:
        speech_end = max(speech_start + 0.1, dur)

    if len(clauses) == 1:
        s0 = round(speech_start, 2)
        e0 = round(max(s0 + 0.1, speech_end), 2)
        return [{"start_sec": s0, "end_sec": e0, "text": display_clauses[0]}]

    win_lo = speech_start + 0.15
    win_hi = speech_end - 0.15
    internal_pauses: list[tuple[float, float, float]] = []
    if win_hi > win_lo:
        for s0, e0 in silences:
            if e0 <= win_lo or s0 >= win_hi:
                continue
            ps = max(win_lo, s0)
            pe = min(win_hi, e0)
            if pe <= ps + 1e-4:
                continue
            raw_mid = 0.5 * (s0 + e0)
            mid = raw_mid if (win_lo < raw_mid < win_hi) else (0.5 * (ps + pe))
            internal_pauses.append((ps, pe, mid))

    # Spoken character weights (`**...**` stripped, `+1.5` pause weight for `。！？!?`)
    weights: list[float] = []
    for clause in clauses:
        plain = _visible_script_text(clause).replace("*", "")
        spoken_chars = sum(
            1 for ch in plain if (not ch.isspace()) and (ch not in _ALIGN_PUNCT_CHARS)
        )
        w = float(max(1, spoken_chars))
        if any(ch in "。！？!?" for ch in plain):
            w += 1.5
        weights.append(w)

    total_w = sum(weights)
    n_cues = len(clauses)
    span = speech_end - speech_start
    min_seg = (
        0.35
        if span >= (0.35 * n_cues + 0.04 * (n_cues - 1))
        else max(0.06, (span - 0.04 * (n_cues - 1)) / n_cues)
    )

    cues: list[dict[str, Any]] = []
    cur_start = round(speech_start, 2)
    cum_w = 0.0
    min_pause_idx = 0

    for i in range(1, n_cues):
        cum_w += weights[i - 1]
        prop_target = speech_start + span * (cum_w / total_w)
        rem_n = n_cues - i

        lo_mid = cur_start + min_seg + 0.02
        hi_mid = speech_end - rem_n * min_seg - (rem_n - 1) * 0.04 - 0.02

        best_choice: tuple[float, int, float] | None = None
        if hi_mid >= lo_mid - 1e-6:
            for p_idx in range(min_pause_idx, len(internal_pauses)):
                _, _, p_mid = internal_pauses[p_idx]
                dist = abs(p_mid - prop_target)
                if dist > 0.45 + 1e-6:
                    continue
                mid_r = round(p_mid, 2)
                if lo_mid - 1e-6 <= mid_r <= hi_mid + 1e-6:
                    if best_choice is None or dist < best_choice[0]:
                        best_choice = (dist, p_idx, mid_r)

        if best_choice is not None:
            _, chosen_idx, mid_r = best_choice
            min_pause_idx = chosen_idx + 1
            seg_end = round(mid_r - 0.02, 2)
            next_start = round(mid_r + 0.02, 2)
        else:
            lo_b = cur_start + min_seg
            hi_b = speech_end - rem_n * min_seg - (rem_n - 1) * 0.04
            b_r = round(max(lo_b, min(max(lo_b, hi_b), prop_target)), 2)
            seg_end = b_r
            next_start = b_r

        seg_end = max(round(cur_start + 0.05, 2), seg_end)
        cues.append(
            {
                "start_sec": round(cur_start, 2),
                "end_sec": seg_end,
                "text": display_clauses[i - 1],
            }
        )
        cur_start = max(next_start, seg_end)

    final_end = round(max(cur_start + max(0.05, min_seg), speech_end), 2)
    if dur > 0:
        final_end = round(max(cur_start + 0.05, min(dur, final_end)), 2)
    cues.append(
        {
            "start_sec": round(cur_start, 2),
            "end_sec": final_end,
            "text": display_clauses[-1],
        }
    )
    return cues
