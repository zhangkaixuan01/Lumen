"""Direct fast-path runner for node generation (upstream refs, audio subtitles, multi-version, sandbox)."""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import math
import re
import tempfile
import wave
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageFilter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.character_cards import (
    VOICE_PRESET_MAP,
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
    resolve_character_card_live_urls,
    resolve_voice_preset,
)
from app.agents.ops.serializers import normalize_edge_slot
from app.agents.perception import (
    MAX_MEDIA_INLINE_BYTES,
    _is_local_storage_backed,
    _is_public_http_url,
    load_node_media,
)
from app.core.events import CanvasEvent
from app.core.redis import (
    acquire_node_lock,
    publish_canvas_event,
    release_node_lock,
    renew_node_lock,
)
from app.core.user_credentials import assert_registry_can_generate
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.user import User
from app.orchestration.sandbox import (
    synthesize_sandbox_svg,
    synthesize_sandbox_text,
    synthesize_sandbox_wav,
)
from app.providers import (
    AudioGenerationRequest,
    ImageGenerationRequest,
    ModelRegistry,
    TextGenerationRequest,
    VideoGenerationRequest,
)
from app.storage import StorageProvider

_SEEDANCE_VIDEO_RATIO_FALLBACKS: dict[str, str] = {
    "2:3": "3:4",
    "4:5": "3:4",
    "3:2": "4:3",
}
_SEEDANCE_SUPPORTED_VIDEO_RATIOS = frozenset(
    {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"}
)


def _safe_num(val: Any, default: float) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _coerce_seed_int(raw_seed: Any) -> int | None:
    if raw_seed is None or isinstance(raw_seed, bool):
        return None
    if isinstance(raw_seed, str) and not raw_seed.strip():
        return None
    try:
        f_val = float(raw_seed)
        if not math.isfinite(f_val):
            return None
        return int(f_val)
    except (TypeError, ValueError, OverflowError):
        return None


def _coerce_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("false", "0", "no", "off", "none", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
        return bool(s)
    return bool(val)


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    try:
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


def _format_srt_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    rem = sec - h * 3600
    m = int(rem // 60)
    s = rem - m * 60
    return f"{h:02d}:{m:02d}:{s:05.2f}"


def _build_subtitle_markdown(
    text: str,
    *,
    raw_subtitle: Any = None,
    total_duration: Any = None,
) -> str:
    """Build timecoded SRT subtitle lines, preferring real Volcengine TTS utterance timestamps when available."""
    lines = ["# 音频字幕 (SRT 时间轴)\n"]
    segments: list[tuple[float, float, str]] = []
    utterances: list[Any] = []
    if isinstance(raw_subtitle, list):
        utterances = raw_subtitle
    elif isinstance(raw_subtitle, dict):
        utterances = list(
            raw_subtitle.get("utterances") or raw_subtitle.get("segments") or raw_subtitle.get("list") or []
        )

    for utt in utterances:
        if not isinstance(utt, dict):
            continue
        seg_txt = str(utt.get("text") or utt.get("word") or "").strip()
        if not seg_txt:
            continue
        raw_start = utt.get("start_time", utt.get("begin_time", utt.get("start")))
        raw_end = utt.get("end_time", utt.get("end"))
        if raw_start is not None and raw_end is not None:
            st_f = _safe_num(raw_start, 0.0)
            ed_f = _safe_num(raw_end, 0.0)
            if ed_f > 120.0 or st_f > 120.0:
                st_f /= 1000.0
                ed_f /= 1000.0
            if ed_f > st_f:
                segments.append((st_f, ed_f, seg_txt))

    if segments:
        for idx, (st_s, ed_s, seg_txt) in enumerate(segments, start=1):
            lines.append(f"{idx}")
            lines.append(f"{_format_srt_ts(st_s)} --> {_format_srt_ts(ed_s)}")
            lines.append(f"{seg_txt}\n")
        return "\n".join(lines)

    if "-->" in text:
        clean_srt = text.strip()
        if clean_srt.startswith("#"):
            return clean_srt + "\n"
        return "# 音频字幕 (SRT 时间轴)\n\n" + clean_srt + "\n"

    clauses = [c.strip() for c in re.split(r"[。！？!?；;\n]+", text.strip()) if c.strip()]
    if not clauses:
        clauses = [text.strip() or "（无台词内容）"]
    tot_dur = _safe_num(total_duration, 0.0)
    if tot_dur > 300.0:
        tot_dur /= 1000.0
    total_chars = max(1, sum(len(c) for c in clauses))
    cur_sec = 0.0
    for idx, cl in enumerate(clauses, start=1):
        if tot_dur > 0.4 and tot_dur >= len(clauses) * 0.12:
            if idx == len(clauses):
                end_sec = max(cur_sec + 0.1, tot_dur)
            else:
                dur = tot_dur * (len(cl) / total_chars)
                end_sec = min(tot_dur, max(cur_sec + 0.1, cur_sec + dur))
        elif tot_dur > 0.4:
            dur = max(0.3, tot_dur / len(clauses))
            end_sec = cur_sec + dur
        else:
            dur = max(1.8, min(6.0, len(cl) * 0.28))
            end_sec = cur_sec + dur
        lines.append(f"{idx}")
        lines.append(f"{_format_srt_ts(cur_sec)} --> {_format_srt_ts(end_sec)}")
        lines.append(f"{cl}\n")
        cur_sec = end_sec
    return "\n".join(lines)


async def _encode_url_for_cloud_provider(
    url: str,
    *,
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
) -> str | None:
    """Convert local `/static/storage/...` (including public-IP hosts) into `data:<mime>;base64,...`."""
    s = (url or "").strip()
    if not s:
        return None
    if s.startswith("data:"):
        return s
    is_local = _is_local_storage_backed({}, s, storage)
    if not is_local and _is_public_http_url(s):
        return s
    media = await load_node_media(
        node,
        storage,
        target_url=s,
        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
        db=db,
        requester_user_id=requester_user_id,
    )
    if media and media.data:
        return media.to_data_uri()
    return None


async def _resolve_ref_tokens_to_provider_urls(
    raw_items: list[Any],
    *,
    db: AsyncSession,
    canvas_id: str,
    context_node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
) -> list[str]:
    """Resolve URLs, `data:` URIs, or node ID / `@title` / `[title]` refs into cloud-consumable URLs."""
    if not raw_items:
        return []
    canvas_nodes: list[CanvasNode] | None = None
    alias_reg: AliasRegistry | None = None
    resolved: list[str] = []
    for raw in raw_items:
        tok = str(raw or "").strip()
        if not tok:
            continue
        if tok.startswith(("data:", "http://", "https://", "/static/")):
            enc = await _encode_url_for_cloud_provider(
                tok, db=db, node=context_node, storage=storage, requester_user_id=requester_user_id
            )
            if enc:
                resolved.append(enc)
            continue
        if canvas_nodes is None:
            canvas_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == canvas_id)
                        .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                    )
                ).all()
            )
            alias_reg = AliasRegistry(canvas_nodes)
        clean_tok = tok.lstrip("@").strip("[]「」【】").strip()
        resolved_nid = alias_reg.resolve(clean_tok) if alias_reg is not None else None
        matched: CanvasNode | None = None
        if resolved_nid:
            matched = next((cn for cn in canvas_nodes if cn.id == resolved_nid), None)
        if matched is None:
            matched = next((cn for cn in canvas_nodes if cn.id == clean_tok), None)
        if matched is None and clean_tok:
            titled_nodes = sorted(
                [cn for cn in canvas_nodes if (cn.title or "").strip()],
                key=lambda cn: (
                    len((cn.title or "").strip()),
                    (cn.updated_at or cn.created_at or datetime.min.replace(tzinfo=UTC)),
                ),
                reverse=True,
            )
            matched = next(
                (
                    cn
                    for cn in titled_nodes
                    if (cn.title or "").strip() == clean_tok
                    or (cn.title or "").strip().lower() == clean_tok.lower()
                ),
                None,
            )
            if matched is None:
                for cn in titled_nodes:
                    t_str = (cn.title or "").strip()
                    if re.search(rf"(?:^|@){re.escape(t_str)}(?![0-9a-zA-Z_])", tok):
                        matched = cn
                        break
        if matched is not None:
            m_url = str((matched.output or {}).get("url") or "").strip()
            if m_url:
                enc = await _encode_url_for_cloud_provider(
                    m_url, db=db, node=matched, storage=storage, requester_user_id=requester_user_id
                )
                if enc:
                    resolved.append(enc)
    return list(dict.fromkeys(resolved))


async def fetch_upstream_nodes(
    db: AsyncSession, canvas_id: str, target_node_id: str
) -> list[CanvasNode]:
    """Return upstream CanvasNode records strictly belonging to `canvas_id` in deterministic edge-creation order."""
    edges = (
        await db.scalars(
            select(CanvasEdge)
            .where(
                CanvasEdge.canvas_id == canvas_id,
                CanvasEdge.target_node_id == target_node_id,
            )
            .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
        )
    ).all()
    if not edges:
        return []
    ordered_src_ids = list(dict.fromkeys(e.source_node_id for e in edges))
    rows = (
        await db.scalars(
            select(CanvasNode).where(
                CanvasNode.canvas_id == canvas_id,
                CanvasNode.id.in_(ordered_src_ids),
            )
        )
    ).all()
    by_id = {n.id: n for n in rows}
    return [by_id[sid] for sid in ordered_src_ids if sid in by_id]


def _has_valid_media_caption(out: dict[str, Any]) -> bool:
    if not out.get("media_caption"):
        return False
    cur_url = str(out.get("url") or "").strip()
    cap_url = str(out.get("media_caption_url") or "").strip()
    if cur_url:
        return bool(cur_url and cap_url == cur_url)
    return True


@dataclass
class _SlottedUpstreamContext:
    upstream_text: str = ""
    slot_first_frame: str | None = None
    slot_last_frame: str | None = None
    slotted_ref_images: list[str] = field(default_factory=list)
    unslotted_edge_images: list[str] = field(default_factory=list)
    manual_unslotted_edge_images: list[str] = field(default_factory=list)
    all_edge_images: list[str] = field(default_factory=list)
    raw_edge_image_urls: list[str] = field(default_factory=list)
    upstream_videos: list[str] = field(default_factory=list)
    upstream_audios: list[str] = field(default_factory=list)
    has_slot_audio_drive: bool = False
    has_slot_video_ref: bool = False
    max_audio_drive_duration_sec: float = 0.0


async def _collect_slotted_upstream_context(
    db: AsyncSession,
    canvas_id: str,
    target_node_id: str,
    *,
    storage: StorageProvider,
    requester_user_id: str | None = None,
) -> _SlottedUpstreamContext:
    """Gather upstream text and slot-partitioned media refs ordered by `(created_at.asc(), id.asc())`."""
    ctx = _SlottedUpstreamContext()
    edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(
                    CanvasEdge.canvas_id == canvas_id,
                    CanvasEdge.target_node_id == target_node_id,
                )
                .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
            )
        ).all()
    )
    if not edges:
        return ctx

    ordered_src_ids = list(dict.fromkeys(e.source_node_id for e in edges))
    rows = list(
        (
            await db.scalars(
                select(CanvasNode).where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(ordered_src_ids),
                )
            )
        ).all()
    )
    by_id = {n.id: n for n in rows}

    texts: list[str] = []
    seen_text_nids: set[str] = set()
    encoded_main_cache: dict[str, str | None] = {}
    encoded_frame_cache: dict[str, str | None] = {}

    for e in edges:
        sn = by_id.get(e.source_node_id)
        if sn is None:
            continue
        out = dict(sn.output or {})
        norm_slot, _ = normalize_edge_slot((e.edge_meta or {}).get("slot"))
        raw_slot = norm_slot or ""

        if sn.id not in seen_text_nids:
            seen_text_nids.add(sn.id)
            if sn.node_type == "text" and out.get("text"):
                texts.append(f"[{sn.title or '文本'}]: {str(out['text'])[:600]}")
            elif _has_valid_media_caption(out):
                texts.append(
                    f"[{sn.title or sn.node_type} 多模态解析]: {str(out['media_caption'])[:700]}"
                )
            elif sn.summary:
                texts.append(f"[{sn.title or sn.node_type}]: {sn.summary}")

        if sn.node_type == "video" and raw_slot in ("first_frame", "last_frame"):
            lf_raw = str(out.get("last_frame_url") or out.get("thumbnail_url") or "").strip()
            if lf_raw:
                if sn.id not in encoded_frame_cache:
                    encoded_frame_cache[sn.id] = await _encode_url_for_cloud_provider(
                        lf_raw,
                        db=db,
                        node=sn,
                        storage=storage,
                        requester_user_id=requester_user_id,
                    )
                enc_lf = encoded_frame_cache[sn.id]
                if enc_lf:
                    if raw_slot == "first_frame" and ctx.slot_first_frame is None:
                        ctx.slot_first_frame = enc_lf
                    elif raw_slot == "last_frame" and ctx.slot_last_frame is None:
                        ctx.slot_last_frame = enc_lf
                    if enc_lf not in ctx.all_edge_images:
                        ctx.all_edge_images.append(enc_lf)
                    continue

        url = out.get("url")
        if not isinstance(url, str) or not url:
            continue
        if sn.id not in encoded_main_cache:
            encoded_main_cache[sn.id] = await _encode_url_for_cloud_provider(
                url, db=db, node=sn, storage=storage, requester_user_id=requester_user_id
            )
        enc_url = encoded_main_cache[sn.id]
        if not enc_url:
            continue

        if sn.node_type == "image":
            if url not in ctx.raw_edge_image_urls:
                ctx.raw_edge_image_urls.append(url)
            if enc_url not in ctx.all_edge_images:
                ctx.all_edge_images.append(enc_url)
            if raw_slot == "first_frame":
                if ctx.slot_first_frame is None:
                    ctx.slot_first_frame = enc_url
            elif raw_slot == "last_frame":
                if ctx.slot_last_frame is None:
                    ctx.slot_last_frame = enc_url
            elif raw_slot == "reference":
                if enc_url not in ctx.slotted_ref_images:
                    ctx.slotted_ref_images.append(enc_url)
            else:
                if enc_url not in ctx.unslotted_edge_images:
                    ctx.unslotted_edge_images.append(enc_url)
                if not bool((e.edge_meta or {}).get("auto_dependency")):
                    if enc_url not in ctx.manual_unslotted_edge_images:
                        ctx.manual_unslotted_edge_images.append(enc_url)
        elif sn.node_type == "video":
            if enc_url not in ctx.upstream_videos:
                ctx.upstream_videos.append(enc_url)
            if raw_slot == "video_ref":
                ctx.has_slot_video_ref = True
        elif sn.node_type == "audio":
            if enc_url not in ctx.upstream_audios:
                ctx.upstream_audios.append(enc_url)
            if raw_slot == "audio_drive":
                ctx.has_slot_audio_drive = True
                src_dur = _safe_num(out.get("duration"), 0.0)
                if src_dur > 300.0:
                    src_dur = src_dur / 1000.0
                if src_dur > ctx.max_audio_drive_duration_sec:
                    ctx.max_audio_drive_duration_sec = src_dur

    ctx.upstream_text = "\n".join(texts)
    return ctx


async def collect_upstream_context(
    db: AsyncSession,
    canvas_id: str,
    target_node_id: str,
    *,
    storage: StorageProvider | None = None,
    requester_user_id: str | None = None,
) -> tuple[str, list[str], list[str], list[str]]:
    """Gather upstream connected node text summaries and cloud-ready image/video/audio URLs in deterministic order."""
    src_nodes = await fetch_upstream_nodes(db, canvas_id, target_node_id)
    if not src_nodes:
        return "", [], [], []

    texts: list[str] = []
    image_urls: list[str] = []
    video_urls: list[str] = []
    audio_urls: list[str] = []
    for sn in src_nodes:
        out = sn.output or {}
        if sn.node_type == "text" and out.get("text"):
            texts.append(f"[{sn.title or '文本'}]: {str(out['text'])[:600]}")
        elif _has_valid_media_caption(out):
            texts.append(f"[{sn.title or sn.node_type} 多模态解析]: {str(out['media_caption'])[:700]}")
        elif sn.summary:
            texts.append(f"[{sn.title or sn.node_type}]: {sn.summary}")
        url = out.get("url")
        if isinstance(url, str) and url:
            if storage is not None:
                enc_url = await _encode_url_for_cloud_provider(
                    url, db=db, node=sn, storage=storage, requester_user_id=requester_user_id
                )
            else:
                enc_url = (
                    url
                    if (url.startswith("data:") or _is_public_http_url(url) or "/static/storage/" in url)
                    else None
                )
            if enc_url:
                if sn.node_type == "image":
                    image_urls.append(enc_url)
                elif sn.node_type == "video":
                    video_urls.append(enc_url)
                elif sn.node_type == "audio":
                    audio_urls.append(enc_url)
    return (
        "\n".join(texts),
        image_urls,
        video_urls,
        audio_urls,
    )


async def _load_media_bytes_for_processing(
    url_or_data: str | None,
    *,
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
) -> bytes | None:
    s = (url_or_data or "").strip()
    if not s:
        return None
    if s.startswith("data:"):
        _, _, b64_payload = s.partition(",")
        if not b64_payload:
            return None
        try:
            return base64.b64decode(b64_payload)
        except Exception:
            return None
    try:
        media = await load_node_media(
            node,
            storage,
            target_url=s,
            max_inline_bytes=MAX_MEDIA_INLINE_BYTES * 3,
            db=db,
            requester_user_id=requester_user_id,
        )
        if media and media.data:
            return media.data
    except Exception:
        return None
    return None


def _run_pillow_inpaint_composite(
    orig_bytes: bytes,
    gen_bytes: bytes,
    mask_bytes: bytes,
    *,
    transparent_bg: bool = False,
) -> tuple[bytes, str] | None:
    """Resolution-aligned Gaussian-feathered alpha composite locking 0% drift on unmasked pixels."""
    try:
        with (
            Image.open(io.BytesIO(orig_bytes)) as o_im,
            Image.open(io.BytesIO(gen_bytes)) as g_im,
            Image.open(io.BytesIO(mask_bytes)) as m_im,
        ):
            ow, oh = o_im.size
            gw, gh = g_im.size
            if ow <= 0 or oh <= 0 or gw <= 0 or gh <= 0:
                return None
            if abs((gw / gh) - (ow / oh)) > 0.03:
                return None
            target_mode = "RGBA" if transparent_bg else "RGB"
            gen_img = g_im.convert(target_mode)
            orig_resized = o_im.convert(target_mode).resize((gw, gh), Image.Resampling.LANCZOS)
            if m_im.mode == "RGBA":
                _, _, _, a_ch = m_im.split()
                mask_l = ImageChops.multiply(m_im.convert("L"), a_ch)
            else:
                mask_l = m_im.convert("L")
            mask_resized = mask_l.resize((gw, gh), Image.Resampling.BILINEAR)
            blur_radius = max(4, round(min(gw, gh) * 0.006))
            feathered_mask = mask_resized.filter(ImageFilter.GaussianBlur(radius=blur_radius))
            composited = Image.composite(gen_img, orig_resized, feathered_mask)
            out_buf = io.BytesIO()
            composited.save(out_buf, format="PNG")
            return out_buf.getvalue(), "image/png"
    except Exception:
        return None


def _probe_image_dimensions_sync(img_bytes: bytes | None) -> tuple[int, int] | None:
    if not img_bytes:
        return None
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            w, h = im.size
            if w > 0 and h > 0:
                return int(w), int(h)
    except Exception:
        return None
    return None


def _ratio_to_aspect_float(ratio: str) -> float:
    parts = str(ratio or "16:9").strip().replace("：", ":").split(":")
    if len(parts) == 2:
        rw = _safe_num(parts[0], 16.0)
        rh = _safe_num(parts[1], 9.0)
        if rw > 0 and rh > 0:
            return rw / rh
    return 16.0 / 9.0


def _probe_audio_bytes_duration_sync(audio_bytes: bytes, suffix: str = ".wav") -> float | None:
    import imageio_ffmpeg

    from app.services.audio_clip import probe_audio_duration_sync

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir) / f"probe{suffix}"
        tmp_path.write_bytes(audio_bytes)
        try:
            dur = probe_audio_duration_sync(imageio_ffmpeg.get_ffmpeg_exe(), tmp_path)
        except Exception:
            dur = None
        if dur is not None and _safe_num(dur, 0.0) > 0.0:
            return round(float(dur), 2)

    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0 and frames > 0:
                return round(frames / float(rate), 2)
    except Exception:
        pass
    return None


async def _resolve_audio_duration_seconds(
    raw_duration: Any,
    *,
    audio_bytes: bytes | None,
    audio_url: str | None,
    mime_type: str,
    prompt: str,
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    owner_user_id: str | None,
) -> float:
    dur_val = _safe_num(raw_duration, 0.0)
    if dur_val > 300.0:
        return round(dur_val / 1000.0, 2)
    if dur_val > 0.0:
        return round(dur_val, 2)

    data_bytes = audio_bytes
    if not data_bytes and audio_url:
        data_bytes = await _load_media_bytes_for_processing(
            audio_url,
            db=db,
            node=node,
            storage=storage,
            requester_user_id=owner_user_id,
        )
    if data_bytes:
        low_m = (mime_type or "").lower()
        suffix = (
            ".mp3"
            if "mp3" in low_m or "mpeg" in low_m
            else ".ogg"
            if "ogg" in low_m or "opus" in low_m
            else ".pcm"
            if "pcm" in low_m
            else ".wav"
        )
        probed = await asyncio.to_thread(_probe_audio_bytes_duration_sync, data_bytes, suffix)
        if probed is not None and probed > 0.0:
            return probed
    return round(max(1.0, len((prompt or "").strip()) * 0.25), 2)


class ExecutionCancelledError(RuntimeError):
    """Raised when an agent run/task was cancelled or reverted while generation was in-flight."""


async def execute_node_directly(
    *,
    db: AsyncSession,
    node: CanvasNode,
    prompt: str,
    models: ModelRegistry,
    storage: StorageProvider,
    model_spec: str | None = None,
    params: dict[str, Any] | None = None,
    execution_mode: str = "manual",
    requester_user_id: str | None = None,
    allow_sandbox: bool = False,
    inject_upstream_text: bool = True,
    ephemeral_inpaint: dict[str, Any] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Run generation for a single node, preserve version history, mirror media to StorageProvider, and emit SSE."""
    params = dict(params) if isinstance(params, dict) else {}
    ephemeral_char_ids_raw = params.pop("_explicit_character_ids", None)
    transient_inpaint = params.pop("_ephemeral_inpaint", None)
    popped_mask_url = params.pop("mask_url", None)
    popped_mask_bbox = params.pop("mask_bbox_pct", None)
    eff_inpaint: dict[str, Any] = {}
    if isinstance(transient_inpaint, dict):
        eff_inpaint.update(transient_inpaint)
    if isinstance(ephemeral_inpaint, dict):
        eff_inpaint.update(ephemeral_inpaint)
    if popped_mask_url and not eff_inpaint.get("mask_url"):
        eff_inpaint["mask_url"] = popped_mask_url
    if popped_mask_bbox is not None and eff_inpaint.get("mask_bbox_pct") is None:
        eff_inpaint["mask_bbox_pct"] = popped_mask_bbox
    node_id = node.id
    canvas_id = node.canvas_id

    lock_token = await acquire_node_lock(node_id)
    if lock_token is None:
        raise RuntimeError(f"Node {node_id} is currently locked by another running task.")

    stop_renew = asyncio.Event()
    lock_lost = asyncio.Event()

    async def _lock_heartbeat() -> None:
        while not stop_renew.is_set():
            try:
                await asyncio.wait_for(stop_renew.wait(), timeout=60.0)
            except TimeoutError:
                ok = await renew_node_lock(node_id, lock_token, ttl_seconds=300)
                if not ok:
                    lock_lost.set()
                    return

    renew_task = asyncio.create_task(_lock_heartbeat())

    async def on_progress(pct: int, msg: str) -> None:
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                node_id=node_id,
                data={"status": "generating", "progress": pct, "message": msg},
            ),
        )

    try:
        if not allow_sandbox:
            assert_registry_can_generate(models, modality=node.node_type, model_spec=model_spec)

        # Restrict direct LLM provider to authorized user-key providers (never `.env` openai fallback)
        if node.node_type == "text" and model_spec and not allow_sandbox:
            prov_prefix = model_spec.split(":", 1)[0].strip().lower() if ":" in model_spec else ""
            if prov_prefix and prov_prefix not in ("volcengine", "deepseek"):
                raise ValueError(f"不支持的模型提供方: {prov_prefix}")

        canvas = await db.get(Canvas, canvas_id)
        owner_user_id = requester_user_id or (canvas.user_id if canvas else None)
        folder = (
            await db.get(CanvasFolder, canvas.folder_id)
            if (canvas is not None and canvas.folder_id)
            else None
        )
        production_bible = merge_production_bible(
            (folder.settings or {}).get("production_bible") if folder is not None else None,
            (canvas.settings or {}).get("production_bible") if canvas is not None else None,
        )
        all_cards = merge_character_cards(
            list((folder.settings or {}).get("character_cards") or []) if folder is not None else [],
            list((canvas.settings or {}).get("character_cards") or []) if canvas is not None else [],
        )
        combined_char_ids: list[str] = []
        for raw_cid_src in (params.get("character_ids"), ephemeral_char_ids_raw):
            if isinstance(raw_cid_src, str) and raw_cid_src.strip():
                combined_char_ids.append(raw_cid_src.strip())
            elif isinstance(raw_cid_src, (list, tuple, set)):
                for cid_item in raw_cid_src:
                    cid_s = str(cid_item or "").strip()
                    if cid_s:
                        combined_char_ids.append(cid_s)
        explicit_char_ids = list(dict.fromkeys(combined_char_ids)) or None
        matched_cards = match_character_cards_in_prompt(prompt, all_cards, explicit_char_ids)

        slotted_ctx = await _collect_slotted_upstream_context(
            db, canvas_id, node_id, storage=storage, requester_user_id=owner_user_id
        )
        upstream_text = slotted_ctx.upstream_text
        upstream_images = slotted_ctx.all_edge_images
        upstream_videos = slotted_ctx.upstream_videos
        upstream_audios = slotted_ctx.upstream_audios

        # Cap upstream context to <= 400 chars for image/video/agent generation, and never inject into spoken TTS!
        capped_upstream_text = (
            upstream_text[:400]
            if (node.node_type in ("image", "video") or execution_mode == "agent")
            else upstream_text
        )
        effective_prompt = (
            f"{prompt}\n\n参考上下文:\n{capped_upstream_text}"
            if (inject_upstream_text and capped_upstream_text and node.node_type != "audio")
            else prompt
        )
        character_ref_images: list[str] = []

        if matched_cards and node.node_type in ("image", "video"):
            anchor_lines: list[str] = []
            card_raw_refs: list[str] = []
            for mc in matched_cards:
                cname = str(mc.get("name") or "").strip()
                cdesc = str(mc.get("description") or "").strip()
                cneg = str(mc.get("negative_prompt") or "").strip()
                if cname and (cdesc or cneg):
                    inner = f"角色设定锚点 · {cname}：{cdesc}" if cdesc else f"角色设定锚点 · {cname}"
                    if cneg:
                        inner = f"{inner}；禁止项：{cneg}"
                    anchor_lines.append(f"[{inner}]")
                live_card_urls = await resolve_character_card_live_urls(db, canvas_id, mc)
                for rurl in live_card_urls:
                    if rurl:
                        card_raw_refs.append(str(rurl))
            if anchor_lines:
                effective_prompt = f"{effective_prompt}\n\n" + "\n".join(anchor_lines)
            if card_raw_refs:
                resolved_card_refs = await _resolve_ref_tokens_to_provider_urls(
                    card_raw_refs,
                    db=db,
                    canvas_id=canvas_id,
                    context_node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                )
                if resolved_card_refs:
                    character_ref_images = list(dict.fromkeys(resolved_card_refs))

        if node.node_type in ("image", "video") and production_bible:
            bible_style = str(production_bible.get("visual_style") or "").strip()
            if bible_style and bible_style[:80] not in effective_prompt:
                effective_prompt = f"{effective_prompt}\n\n[全片视觉风格：{bible_style[:300]}]"
            bible_neg = str(production_bible.get("negative_constraints") or "").strip()
            if bible_neg and bible_neg[:80] not in effective_prompt:
                effective_prompt = f"{effective_prompt}\n\n[全片画面禁令：{bible_neg[:300]}]"

        all_ref_images = list(dict.fromkeys([*upstream_images, *character_ref_images]))

        prev_output = dict(node.output or {})
        prev_versions: list[dict[str, Any]] = list(prev_output.get("versions") or [])
        has_prior_output = bool(prev_versions or prev_output.get("url") or prev_output.get("text"))
        next_ver = max(
            int(node.version or 0) if has_prior_output else 0,
            *(int(v.get("version") or 0) for v in prev_versions if isinstance(v, dict)),
            0,
        ) + 1

        node.status = "generating"
        node.execution_mode = execution_mode
        new_cfg = {**dict(node.config or {}), "prompt": prompt, "model": model_spec, "params": params}
        node.config = new_cfg
        flag_modified(node, "config")
        await db.commit()
        await on_progress(15, "正在准备上下文与生成参数...")

        settings = models.settings
        has_volc_speech = bool(
            settings.volcengine_speech_api_key
            or (settings.volcengine_speech_app_id and settings.volcengine_speech_access_token)
        )
        explicit_ds_audio = bool(model_spec and model_spec.strip().lower().startswith("deepseek:"))
        has_real_key_for_node = (
            bool(settings.volcengine_ark_api_key or settings.deepseek_api_key)
            if node.node_type == "text"
            else bool(has_volc_speech or (settings.deepseek_api_key and (not allow_sandbox or explicit_ds_audio)))
            if node.node_type == "audio"
            else bool(settings.volcengine_ark_api_key)
        )
        use_sandbox = allow_sandbox and not has_real_key_for_node
        explicit_ratio = str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
        bible_default_ratio = str((production_bible or {}).get("default_ratio") or "").strip()
        ratio = explicit_ratio or bible_default_ratio or "16:9"
        if node.node_type == "video":
            ratio = _SEEDANCE_VIDEO_RATIO_FALLBACKS.get(ratio, ratio)
            if ratio not in _SEEDANCE_SUPPORTED_VIDEO_RATIOS:
                ratio = "16:9"
        transparent_bg = bool(
            params.get("transparent_bg")
            or ("抠图" in prompt and "不要抠图" not in prompt and "勿抠图" not in prompt)
        )
        if (
            "watermark" in params
            and params["watermark"] is not None
            and not isinstance(params["watermark"], dict)
        ):
            watermark = _coerce_bool(params["watermark"])
        elif owner_user_id:
            owner_user = await db.scalar(
                select(User)
                .where(User.id == owner_user_id)
                .execution_options(populate_existing=True)
            )
            watermark = (
                _coerce_bool((owner_user.preferences or {}).get("ai_watermark"), False)
                if owner_user is not None
                else False
            )
        else:
            watermark = False
        is_draft = (
            bool(params.get("is_draft", False))
            if not isinstance(params.get("is_draft"), str)
            else params["is_draft"].lower() in ("1", "true", "yes")
        )
        # `is_draft=True` MUST take priority over any stale `resolution="720p"` in `node.config.params`!
        resolution = "480p" if is_draft else str(params.get("resolution") or "720p")
        if resolution.lower() == "480p":
            resolution = "480p"

        result_entry: dict[str, Any] = {}
        extra_layer_entries: list[dict[str, Any]] = []
        raw_audio_subtitle: Any = None
        raw_audio_duration: Any = None

        if use_sandbox:
            await asyncio.sleep(0.35)
            await on_progress(55, "本地沙盒引擎正在合成结果...")
            await asyncio.sleep(0.35)

            if node.node_type == "text":
                thinking_effort = str(params.get("thinking_effort") or "fast")
                txt = synthesize_sandbox_text(prompt, upstream_text)
                mode_label = "专家深度推理" if thinking_effort == "expert" else "快速思考"
                sandbox_reasoning = (
                    f"已按「{mode_label}」模式分析提示词与上游上下文并整理结构化回复。"
                    if thinking_effort != "off"
                    else None
                )
                result_entry = {
                    "text": txt,
                    "reasoning": sandbox_reasoning,
                    "provider": "sandbox",
                    "model_id": model_spec or "sandbox:doubao-seed-2-1-preview",
                }
                node.summary = txt.splitlines()[0].lstrip("# ").strip()[:100]

            elif node.node_type in ("image", "video"):
                tag_prompt = f"[Draft 480P] {prompt}" if (node.node_type == "video" and is_draft) else prompt
                svg_bytes = synthesize_sandbox_svg(
                    tag_prompt,
                    kind=node.node_type,
                    ratio=ratio,
                    version=next_ver,
                    watermark=watermark,
                    transparent_bg=transparent_bg,
                )
                result_entry = await _persist_media_result(
                    db,
                    node,
                    storage,
                    None,
                    svg_bytes,
                    "image/svg+xml",
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                )
                result_entry["model_id"] = model_spec or (
                    "sandbox:seedream-5.5" if node.node_type == "image" else "sandbox:seedance-2.5"
                )
                result_entry["ratio"] = ratio
                result_entry["watermark"] = watermark
                if node.node_type == "video":
                    result_entry["is_draft"] = is_draft
                    result_entry["resolution"] = resolution
                elif node.node_type == "image" and _coerce_bool(
                    params.get("layer_decomposition"), False
                ):
                    for l_idx, l_label in enumerate(("主体前景层", "环境背景层"), start=1):
                        layer_svg = synthesize_sandbox_svg(
                            f"{prompt} · {l_label}",
                            kind="image",
                            ratio=ratio,
                            version=next_ver,
                            watermark=watermark,
                            transparent_bg=True,
                        )
                        l_entry = await _persist_media_result(
                            db,
                            node,
                            storage,
                            None,
                            layer_svg,
                            "image/svg+xml",
                            owner_user_id=owner_user_id,
                            prompt=f"{prompt} (图层 #{l_idx} · {l_label})",
                        )
                        l_entry["model_id"] = model_spec or "sandbox:seedream-5.5"
                        l_entry["ratio"] = ratio
                        l_entry["watermark"] = watermark
                        extra_layer_entries.append(l_entry)
                node.summary = f"{'图像' if node.node_type == 'image' else '视频'} v{next_ver}: {prompt[:72]}"

            elif node.node_type == "audio":
                wav_bytes = synthesize_sandbox_wav(prompt)
                result_entry = await _persist_media_result(
                    db,
                    node,
                    storage,
                    None,
                    wav_bytes,
                    "audio/wav",
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                )
                sb_voice = resolve_voice_preset(
                    params.get("voice_id")
                    or params.get("voice_type")
                    or params.get("speaker")
                    or params.get("voice")
                )
                sb_purpose = str(
                    params.get("purpose")
                    or ("voice" if (sb_voice or params.get("subtitles")) else "music")
                ).strip().lower()
                if sb_purpose in ("voice", "tts", "speech", "narration", "dialogue"):
                    result_entry["transcript"] = prompt
                result_entry["purpose"] = sb_purpose
                result_entry["model_id"] = model_spec or "sandbox:seed-audio-1.0"
                sb_dur = await _resolve_audio_duration_seconds(
                    None,
                    audio_bytes=wav_bytes,
                    audio_url=result_entry.get("url"),
                    mime_type="audio/wav",
                    prompt=prompt,
                    db=db,
                    node=node,
                    storage=storage,
                    owner_user_id=owner_user_id,
                )
                raw_audio_duration = sb_dur
                result_entry["duration"] = sb_dur
                node.summary = f"音频 v{next_ver}: {prompt[:72]}"
            else:
                raise ValueError(f"Unsupported node_type: {node.node_type}")
        else:
            if node.node_type == "text":
                use_deepseek_llm = (
                    (model_spec and model_spec.lower().startswith("deepseek"))
                    or (not settings.volcengine_ark_api_key and bool(settings.deepseek_api_key))
                )
                if use_deepseek_llm:
                    provider, model_id = models.resolve_agent_llm(model_spec or "deepseek:deepseek-flash")
                else:
                    provider, model_id = models.resolve_llm(model_spec)
                thinking_effort = str(params.get("thinking_effort") or "fast")
                thinking_enabled: bool | None = False if thinking_effort in ("off", "none") else True
                llm_extra_params: dict[str, Any] = {}
                for allowed_key in ("temperature", "top_p", "max_output_tokens", "max_tokens"):
                    if params.get(allowed_key) is not None:
                        llm_extra_params[allowed_key] = params[allowed_key]
                if use_deepseek_llm:
                    llm_extra_params["thinking_effort"] = thinking_effort
                elif thinking_enabled and "doubao-seed-2" in model_id:
                    llm_extra_params["reasoning"] = {
                        "effort": "high" if thinking_effort in ("expert", "high", "max") else "low"
                    }
                res = await provider.generate_text(
                    TextGenerationRequest(
                        model_id=model_id,
                        prompt=effective_prompt,
                        system_prompt=(
                            str(params["system_prompt"])[:4000] if params.get("system_prompt") else None
                        ),
                        image_urls=all_ref_images,
                        video_urls=upstream_videos,
                        audio_urls=upstream_audios,
                        thinking_enabled=thinking_enabled,
                        params=llm_extra_params,
                    )
                )
                result_entry = {
                    "text": res.text,
                    "reasoning": res.reasoning,
                    "provider": res.provider,
                    "model_id": res.model_id,
                }
                node.summary = res.text[:120]

            elif node.node_type == "image":
                provider, model_id = models.resolve_image(model_spec)
                raw_refs = params.get("reference_images")
                explicit_refs: list[str] = []
                if isinstance(raw_refs, list) and raw_refs:
                    explicit_refs = await _resolve_ref_tokens_to_provider_urls(
                        raw_refs,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    ref_imgs = (
                        list(dict.fromkeys([*explicit_refs, *all_ref_images]))
                        if explicit_refs
                        else list(all_ref_images)
                    )
                else:
                    ref_imgs = list(all_ref_images)

                resolved_mask: str | None = None
                raw_mask_url = eff_inpaint.get("mask_url") or params.get("mask_url")
                if raw_mask_url:
                    mask_urls = await _resolve_ref_tokens_to_provider_urls(
                        [raw_mask_url],
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    resolved_mask = mask_urls[0] if mask_urls else None

                raw_bbox = eff_inpaint.get("mask_bbox_pct") or params.get("mask_bbox_pct")
                if isinstance(raw_bbox, dict):
                    if "x0" in raw_bbox or "x1" in raw_bbox:
                        x0 = round(_safe_num(raw_bbox.get("x0", 0), 0.0))
                        x1 = round(_safe_num(raw_bbox.get("x1", 100), 100.0))
                        y0 = round(_safe_num(raw_bbox.get("y0", 0), 0.0))
                        y1 = round(_safe_num(raw_bbox.get("y1", 100), 100.0))
                    else:
                        bx = _safe_num(raw_bbox.get("x", 0), 0.0)
                        by = _safe_num(raw_bbox.get("y", 0), 0.0)
                        bw = _safe_num(raw_bbox.get("w", 100), 100.0)
                        bh = _safe_num(raw_bbox.get("h", 100), 100.0)
                        scale = 100.0 if max(bx, by, bw, bh) <= 1.0 else 1.0
                        x0 = round(bx * scale)
                        x1 = round((bx + bw) * scale)
                        y0 = round(by * scale)
                        y1 = round((by + bh) * scale)
                    x0 = max(0, min(100, x0))
                    x1 = max(x0, min(100, x1))
                    y0 = max(0, min(100, y0))
                    y1 = max(y0, min(100, y1))
                    inpaint_constraint = (
                        f"[局部重绘选区约束：仅修改画面左起 {x0}%~{x1}%、上起 {y0}%~{y1}% 涂抹区域，"
                        "其余未涂抹背景与主体像素严格保持原图不变]"
                    )
                    effective_prompt = f"{effective_prompt}\n\n{inpaint_constraint}"
                    if resolved_mask is None:
                        from PIL import ImageDraw as _PILImageDraw

                        ratio_dims = {
                            "1:1": (1024, 1024),
                            "16:9": (1024, 576),
                            "9:16": (576, 1024),
                            "4:3": (1024, 768),
                            "3:4": (768, 1024),
                            "3:2": (1024, 682),
                            "2:3": (682, 1024),
                            "4:5": (820, 1024),
                            "21:9": (1024, 438),
                        }
                        mw, mh = ratio_dims.get(str(ratio or "").strip(), (1024, 1024))
                        mask_img = Image.new("RGB", (mw, mh), (0, 0, 0))
                        draw = _PILImageDraw.Draw(mask_img)
                        px0 = max(0, min(mw - 1, int(round(mw * (x0 / 100.0)))))
                        py0 = max(0, min(mh - 1, int(round(mh * (y0 / 100.0)))))
                        px1 = max(px0 + 1, min(mw, int(round(mw * (x1 / 100.0)))))
                        py1 = max(py0 + 1, min(mh, int(round(mh * (y1 / 100.0)))))
                        draw.rectangle([px0, py0, px1 - 1, py1 - 1], fill=(255, 255, 255))
                        mask_buf = io.BytesIO()
                        mask_img.save(mask_buf, format="PNG")
                        resolved_mask = (
                            "data:image/png;base64,"
                            + base64.b64encode(mask_buf.getvalue()).decode("ascii")
                        )

                inpaint_base_raw_url: str | None = None
                if resolved_mask or isinstance(raw_bbox, dict):
                    inpaint_base_raw_url = str(
                        eff_inpaint.get("source_image_url")
                        or (raw_refs[0] if isinstance(raw_refs, list) and raw_refs else "")
                        or prev_output.get("url")
                        or (slotted_ctx.raw_edge_image_urls[0] if slotted_ctx.raw_edge_image_urls else "")
                        or (upstream_images[0] if upstream_images else "")
                    ).strip() or None
                    if inpaint_base_raw_url:
                        base_provider_urls = await _resolve_ref_tokens_to_provider_urls(
                            [inpaint_base_raw_url],
                            db=db,
                            canvas_id=canvas_id,
                            context_node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                        )
                        if base_provider_urls:
                            # Keep source image strictly as `参考图1` so `mask_image_url` is inserted
                            # at index 1 (`参考图2`), while preserving `character_ref_images` and all
                            # other reference images at index 2+ (`参考图3+`)!
                            ref_imgs = list(
                                dict.fromkeys(
                                    [
                                        base_provider_urls[0],
                                        *explicit_refs,
                                        *character_ref_images,
                                        *upstream_images,
                                    ]
                                )
                            )

                if resolved_mask:
                    inpaint_cn_instruction = (
                        "参考图1为原画面，参考图2白色区域为唯一允许重绘修改的蒙版区域，"
                        "黑色区域严禁改动，保持原构图与光影一致"
                    )
                    if inpaint_cn_instruction not in effective_prompt:
                        effective_prompt = f"{effective_prompt}\n\n{inpaint_cn_instruction}"

                ref_imgs = ref_imgs[:9] if resolved_mask else ref_imgs[:10]
                img_size = str(params.get("size") or params.get("resolution") or "2K")
                layer_decomp = _coerce_bool(params.get("layer_decomposition"), False)
                layer_opts = (
                    dict(params["layer_decomposition_options"])
                    if isinstance(params.get("layer_decomposition_options"), dict)
                    else None
                )
                img_extra_params: dict[str, Any] = {}
                coerced_img_seed = _coerce_seed_int(params.get("seed"))
                if coerced_img_seed is not None:
                    img_extra_params["seed"] = coerced_img_seed
                for allowed_key in (
                    "optimize_prompt_options",
                    "sequential_image_generation",
                    "sequential_image_generation_options",
                ):
                    if params.get(allowed_key) is not None:
                        img_extra_params[allowed_key] = params[allowed_key]
                res = await provider.generate_image(
                    ImageGenerationRequest(
                        model_id=model_id,
                        prompt=effective_prompt,
                        reference_image_urls=ref_imgs,
                        mask_image_url=resolved_mask,
                        size=img_size,
                        ratio=ratio,
                        background="transparent" if transparent_bg else "auto",
                        watermark=watermark,
                        layer_decomposition=layer_decomp,
                        layer_decomposition_options=layer_opts,
                        params=img_extra_params,
                    ),
                    on_progress=on_progress,
                )

                persist_url: str | None = res.media_url
                persist_bytes: bytes | None = res.media_bytes
                persist_mime: str = res.mime_type
                if resolved_mask and inpaint_base_raw_url:
                    orig_b = await _load_media_bytes_for_processing(
                        inpaint_base_raw_url,
                        db=db,
                        node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    gen_b = (
                        res.media_bytes
                        if res.media_bytes
                        else await _load_media_bytes_for_processing(
                            res.media_url,
                            db=db,
                            node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                        )
                    )
                    mask_b = await _load_media_bytes_for_processing(
                        resolved_mask,
                        db=db,
                        node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    if orig_b and gen_b and mask_b:
                        comp = await asyncio.to_thread(
                            _run_pillow_inpaint_composite,
                            orig_b,
                            gen_b,
                            mask_b,
                            transparent_bg=transparent_bg,
                        )
                        if comp is not None:
                            persist_url = None
                            persist_bytes, persist_mime = comp

                result_entry = await _persist_media_result(
                    db,
                    node,
                    storage,
                    persist_url,
                    persist_bytes,
                    persist_mime,
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                )
                result_entry["model_id"] = model_id
                result_entry["ratio"] = ratio
                result_entry["resolution"] = img_size
                result_entry["watermark"] = watermark
                img_meta = dict(res.metadata or {})
                if img_meta.get("seed") is not None:
                    meta_img_seed = _coerce_seed_int(img_meta["seed"])
                    result_entry["seed"] = (
                        meta_img_seed if meta_img_seed is not None else img_meta["seed"]
                    )
                elif coerced_img_seed is not None:
                    result_entry["seed"] = coerced_img_seed
                img_vtid = (
                    img_meta.get("vendor_task_id")
                    or img_meta.get("task_id")
                    or img_meta.get("id")
                    or getattr(res, "vendor_task_id", None)
                )
                if img_vtid:
                    result_entry["vendor_task_id"] = str(img_vtid)
                if res.extra_media_urls:
                    child_tag = "图层" if layer_decomp else "分镜"
                    for l_idx, extra_u in enumerate(res.extra_media_urls[:8], start=1):
                        if not extra_u:
                            continue
                        extra_bytes = await _load_media_bytes_for_processing(
                            extra_u,
                            db=db,
                            node=node,
                            storage=storage,
                            requester_user_id=owner_user_id,
                        )
                        extra_dims = await asyncio.to_thread(
                            _probe_image_dimensions_sync, extra_bytes
                        )
                        l_entry = await _persist_media_result(
                            db,
                            node,
                            storage,
                            None if extra_bytes else extra_u,
                            extra_bytes,
                            res.mime_type,
                            owner_user_id=owner_user_id,
                            prompt=f"{prompt} ({child_tag} #{l_idx})",
                        )
                        l_entry["model_id"] = model_id
                        l_entry["ratio"] = ratio
                        l_entry["resolution"] = img_size
                        l_entry["watermark"] = watermark
                        if extra_dims is not None:
                            l_entry["width"], l_entry["height"] = extra_dims
                        extra_layer_entries.append(l_entry)
                node.summary = f"图像 v{next_ver}: {prompt[:80]}"

            elif node.node_type == "video":
                provider, model_id = models.resolve_video(model_spec)
                explicit_mode_val = params.get("omni_reference_task_type") or params.get(
                    "video_mode"
                )
                raw_mode = str(explicit_mode_val or "").strip().lower()
                raw_vref_imgs = params.get("reference_images")
                explicit_vref_imgs = (
                    await _resolve_ref_tokens_to_provider_urls(
                        raw_vref_imgs,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    if isinstance(raw_vref_imgs, list) and raw_vref_imgs
                    else []
                )
                slot_first_frame = slotted_ctx.slot_first_frame
                slot_last_frame = slotted_ctx.slot_last_frame
                unslotted_edge_images = slotted_ctx.unslotted_edge_images
                slotted_ref_images = slotted_ctx.slotted_ref_images

                raw_vref_vids = params.get("reference_videos")
                explicit_vref_vids = (
                    await _resolve_ref_tokens_to_provider_urls(
                        raw_vref_vids,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    if isinstance(raw_vref_vids, list) and raw_vref_vids
                    else []
                )
                merged_vref_vids = list(dict.fromkeys([*explicit_vref_vids, *upstream_videos]))

                raw_vref_auds = params.get("reference_audios")
                explicit_vref_auds = (
                    await _resolve_ref_tokens_to_provider_urls(
                        raw_vref_auds,
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                    )
                    if isinstance(raw_vref_auds, list) and raw_vref_auds
                    else []
                )
                merged_vref_auds = list(dict.fromkeys([*explicit_vref_auds, *upstream_audios]))

                raw_safe_ff = await _resolve_ref_tokens_to_provider_urls(
                    [params.get("first_frame_url") or params.get("first_frame")],
                    db=db,
                    canvas_id=canvas_id,
                    context_node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                )
                raw_safe_lf = await _resolve_ref_tokens_to_provider_urls(
                    [params.get("last_frame_url") or params.get("last_frame")],
                    db=db,
                    canvas_id=canvas_id,
                    context_node=node,
                    storage=storage,
                    requester_user_id=owner_user_id,
                )
                safe_ff = [
                    u
                    for u in raw_safe_ff
                    if u not in slotted_ref_images and (not slot_last_frame or u != slot_last_frame)
                ]
                safe_lf = [
                    u
                    for u in raw_safe_lf
                    if u not in slotted_ref_images and (not slot_first_frame or u != slot_first_frame)
                ]

                is_edit_or_extend = raw_mode in ("edit", "extend")
                is_explicit_reference = raw_mode == "reference"
                is_first_last_mode = raw_mode == "first_last"
                has_explicit_frame_urls = bool(safe_ff or safe_lf)
                has_frame_slots = bool(slot_first_frame or slot_last_frame)
                has_omni_drive_slots = bool(
                    slotted_ctx.has_slot_audio_drive or slotted_ctx.has_slot_video_ref
                )

                # Route `reference` or `audio_drive`/`video_ref` slots to omni-reference without stale frame URL hijack!
                has_standalone_char_first_frame = (
                    is_first_last_mode
                    and not has_explicit_frame_urls
                    and not has_frame_slots
                    and not unslotted_edge_images
                    and not explicit_vref_imgs
                    and not slotted_ref_images
                    and not merged_vref_vids
                    and not merged_vref_auds
                    and bool(character_ref_images)
                )
                if is_edit_or_extend or is_explicit_reference:
                    use_frame_roles = False
                elif has_omni_drive_slots and not (is_first_last_mode and has_frame_slots):
                    use_frame_roles = False
                else:
                    use_frame_roles = (
                        has_frame_slots
                        or has_explicit_frame_urls
                        or (is_first_last_mode and bool(unslotted_edge_images))
                        or has_standalone_char_first_frame
                    )

                first_frame: str | None = None
                last_frame: str | None = None
                if use_frame_roles:
                    # Live edge `slot_first_frame` / `slot_last_frame` ALWAYS take priority over
                    # static `params.first_frame_url` / `params.last_frame_url` (`R-07`).
                    if slot_first_frame:
                        first_frame = slot_first_frame
                    elif safe_ff:
                        first_frame = safe_ff[0]
                    elif unslotted_edge_images:
                        first_frame = unslotted_edge_images[0]
                    elif has_standalone_char_first_frame:
                        first_frame = character_ref_images[0]

                    manual_unslotted_images = slotted_ctx.manual_unslotted_edge_images
                    if slot_last_frame:
                        last_frame = slot_last_frame
                    elif safe_lf:
                        last_frame = safe_lf[0]
                    elif is_first_last_mode:
                        if not slot_first_frame and not safe_ff and len(manual_unslotted_images) > 1:
                            last_frame = manual_unslotted_images[1]
                        elif (
                            (slot_first_frame or safe_ff)
                            and manual_unslotted_images
                            and manual_unslotted_images[0] != first_frame
                        ):
                            last_frame = manual_unslotted_images[0]

                    if first_frame is None and last_frame is None:
                        use_frame_roles = False

                merged_omni_ref_imgs = list(
                    dict.fromkeys(
                        [
                            *(raw_safe_ff if is_edit_or_extend else []),
                            *explicit_vref_imgs,
                            *slotted_ref_images,
                            *([slot_first_frame] if slot_first_frame else []),
                            *([slot_last_frame] if slot_last_frame else []),
                            *unslotted_edge_images,
                            *character_ref_images,
                        ]
                    )
                )
                # Seedance 2.5 `TaskTypeConstraint`: `first_frame`/`last_frame` CANNOT coexist with `reference_*`!
                ref_images = [] if use_frame_roles else merged_omni_ref_imgs
                ref_videos = [] if use_frame_roles else merged_vref_vids
                ref_audios = [] if use_frame_roles else merged_vref_auds
                has_any_omni_refs = bool(ref_images or ref_videos or ref_audios)
                if use_frame_roles:
                    omni_task_type: Any = None
                elif raw_mode in ("auto", "edit", "extend"):
                    omni_task_type = raw_mode
                elif raw_mode == "reference":
                    omni_task_type = "reference" if has_any_omni_refs else None
                elif slotted_ctx.has_slot_video_ref and ref_videos:
                    omni_task_type = "auto"
                elif has_any_omni_refs and (
                    raw_mode in ("", "reference", "first_last") or slotted_ctx.has_slot_audio_drive
                ):
                    omni_task_type = "reference"
                else:
                    omni_task_type = None
                has_explicit_duration = (
                    "duration" in params
                    and params.get("duration") is not None
                    and str(params.get("duration")).strip() != ""
                )
                if (
                    not has_explicit_duration
                    and not use_frame_roles
                    and slotted_ctx.max_audio_drive_duration_sec > 0
                ):
                    duration_sec = max(
                        4, min(12, int(math.ceil(slotted_ctx.max_audio_drive_duration_sec)))
                    )
                else:
                    dur_m = re.search(r"\d+", str(params.get("duration") or "5"))
                    duration_sec = max(4, min(12, int(dur_m.group(0)) if dur_m else 5))
                gen_audio = bool(params.get("generate_audio", params.get("with_audio", True)))
                want_last_frame = _coerce_bool(params.get("return_last_frame"), True)
                video_extra_params: dict[str, Any] = {}
                coerced_vid_seed = _coerce_seed_int(params.get("seed"))
                if coerced_vid_seed is not None:
                    video_extra_params["seed"] = coerced_vid_seed
                for allowed_key in ("service_tier", "camera_fixed"):
                    if params.get(allowed_key) is not None:
                        video_extra_params[allowed_key] = params[allowed_key]
                res = await provider.generate_video(
                    VideoGenerationRequest(
                        model_id=model_id,
                        prompt=effective_prompt,
                        first_frame_url=first_frame,
                        last_frame_url=last_frame,
                        reference_image_urls=ref_images,
                        reference_video_urls=ref_videos,
                        reference_audio_urls=ref_audios,
                        ratio=ratio,
                        duration_seconds=duration_sec,
                        resolution=resolution,
                        omni_reference_task_type=omni_task_type,
                        generate_audio=gen_audio,
                        return_last_frame=want_last_frame,
                        draft=is_draft,
                        watermark=watermark,
                        params=video_extra_params,
                    ),
                    on_progress=on_progress,
                )
                result_entry = await _persist_media_result(
                    db,
                    node,
                    storage,
                    res.media_url,
                    res.media_bytes,
                    res.mime_type,
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                )
                vid_meta = dict(res.metadata or {})
                lf_vendor_url = vid_meta.get("last_frame_url")
                if isinstance(lf_vendor_url, str) and lf_vendor_url:
                    try:
                        if lf_vendor_url.startswith("data:"):
                            import base64 as _b64

                            hdr_f, _, b64_f = lf_vendor_url.partition(",")
                            f_mime = "image/png"
                            if ";" in hdr_f and hdr_f.startswith("data:"):
                                parsed_fm = hdr_f[5:].split(";", 1)[0].strip()
                                if parsed_fm:
                                    f_mime = parsed_fm
                            f_key = storage.build_object_key(
                                category=f"canvas/{node.canvas_id}/frames",
                                content_type=f_mime,
                            )
                            stored_frame = await storage.put_bytes(
                                _b64.b64decode(b64_f), object_key=f_key, content_type=f_mime
                            )
                        else:
                            stored_frame = await storage.mirror_from_url(
                                lf_vendor_url, category=f"canvas/{node.canvas_id}/frames"
                            )
                        result_entry["thumbnail_url"] = stored_frame.public_url
                        result_entry["last_frame_url"] = stored_frame.public_url
                    except Exception:
                        pass
                if vid_meta.get("seed") is not None:
                    meta_vid_seed = _coerce_seed_int(vid_meta["seed"])
                    result_entry["seed"] = (
                        meta_vid_seed if meta_vid_seed is not None else vid_meta["seed"]
                    )
                elif coerced_vid_seed is not None:
                    result_entry["seed"] = coerced_vid_seed
                vid_vtid = (
                    vid_meta.get("vendor_task_id")
                    or vid_meta.get("task_id")
                    or vid_meta.get("id")
                    or getattr(res, "vendor_task_id", None)
                )
                if vid_vtid:
                    result_entry["vendor_task_id"] = str(vid_vtid)
                result_entry["model_id"] = model_id
                result_entry["ratio"] = ratio
                result_entry["duration"] = duration_sec
                result_entry["is_draft"] = is_draft
                result_entry["resolution"] = resolution
                result_entry["watermark"] = watermark
                node.summary = f"视频 v{next_ver}: {prompt[:80]}"

            elif node.node_type == "audio":
                raw_fmt = str(params.get("format") or "wav")
                audio_fmt: Any = raw_fmt if raw_fmt in ("wav", "mp3", "pcm", "ogg_opus") else "wav"
                speed_ratio = _safe_num(params.get("speed_ratio", params.get("speed", 1.0)), 1.0)
                volume_ratio = _safe_num(params.get("volume_ratio", params.get("volume", 1.0)), 1.0)
                speech_rate = max(-50, min(100, int(round((speed_ratio - 1.0) * 100))))
                loudness_rate = max(-50, min(100, int(round((volume_ratio - 1.0) * 1.0 * 100))))
                pitch_rate = max(-12, min(12, int(round(_safe_num(params.get("pitch", 0), 0.0)))))
                enable_subtitle = bool(params.get("subtitles", False))
                watermark_cfg = params.get("watermark") if isinstance(params.get("watermark"), dict) else {}
                raw_voice = (
                    params.get("voice_id")
                    or params.get("voice_type")
                    or params.get("speaker")
                    or params.get("voice")
                )
                voice_id_val = resolve_voice_preset(raw_voice)
                if not voice_id_val and matched_cards:
                    for mc in matched_cards:
                        cand_v = resolve_voice_preset(mc.get("voice_id"))
                        if cand_v:
                            voice_id_val = cand_v
                            break
                if voice_id_val:
                    voice_id_val = VOICE_PRESET_MAP.get(voice_id_val, voice_id_val)
                purpose_val = str(
                    params.get("purpose")
                    or ("voice" if (voice_id_val or enable_subtitle) else "music")
                ).strip().lower()
                is_voice_purpose = purpose_val in (
                    "voice",
                    "tts",
                    "speech",
                    "narration",
                    "dialogue",
                )
                if upstream_audios and voice_id_val:
                    voice_id_val = None
                if not has_real_key_for_node:
                    if not allow_sandbox:
                        assert_registry_can_generate(models, modality="audio", model_spec=model_spec)
                    wav_bytes = synthesize_sandbox_wav(prompt)
                    result_entry = await _persist_media_result(
                        db,
                        node,
                        storage,
                        None,
                        wav_bytes,
                        "audio/wav",
                        owner_user_id=owner_user_id,
                        prompt=prompt,
                    )
                    if is_voice_purpose:
                        result_entry["transcript"] = prompt
                    result_entry["purpose"] = purpose_val
                    result_entry["model_id"] = "sandbox:seed-audio-1.0"
                    aud_dur_sec = await _resolve_audio_duration_seconds(
                        None,
                        audio_bytes=wav_bytes,
                        audio_url=result_entry.get("url"),
                        mime_type="audio/wav",
                        prompt=prompt,
                        db=db,
                        node=node,
                        storage=storage,
                        owner_user_id=owner_user_id,
                    )
                    raw_audio_duration = aud_dur_sec
                    result_entry["duration"] = aud_dur_sec
                else:
                    provider, model_id = models.resolve_audio(model_spec)
                    tts_text = (
                        f"[纯音乐氛围配乐] {prompt}"
                        if (
                            provider.provider_name != "deepseek"
                            and purpose_val == "music"
                            and not voice_id_val
                            and "音乐" not in prompt
                            and "配乐" not in prompt
                        )
                        else prompt
                    )
                    audio_req = AudioGenerationRequest(
                        model_id=model_id,
                        text=tts_text,
                        voice_id=voice_id_val,
                        reference_audio_urls=upstream_audios,
                        reference_image_url=(
                            None
                            if (upstream_audios or voice_id_val)
                            else (
                                upstream_images[0]
                                if upstream_images
                                else (all_ref_images[0] if all_ref_images else None)
                            )
                        ),
                        audio_format=audio_fmt,
                        speech_rate=speech_rate,
                        loudness_rate=loudness_rate,
                        pitch_rate=pitch_rate,
                        enable_subtitle=enable_subtitle,
                        params={"watermark": watermark_cfg},
                    )
                    res = await provider.generate_audio(
                        audio_req,
                        on_progress=on_progress,
                    )
                    raw_audio_subtitle = (res.metadata or {}).get("subtitle")
                    vendor_audio_duration = (res.metadata or {}).get("duration")
                    result_entry = await _persist_media_result(
                        db,
                        node,
                        storage,
                        res.media_url,
                        res.media_bytes,
                        res.mime_type,
                        owner_user_id=owner_user_id,
                        prompt=prompt,
                    )
                    if is_voice_purpose:
                        result_entry["transcript"] = prompt
                    result_entry["purpose"] = purpose_val
                    result_entry["model_id"] = model_id
                    aud_dur_sec = await _resolve_audio_duration_seconds(
                        vendor_audio_duration,
                        audio_bytes=res.media_bytes,
                        audio_url=result_entry.get("url") or res.media_url,
                        mime_type=res.mime_type or f"audio/{audio_fmt}",
                        prompt=prompt,
                        db=db,
                        node=node,
                        storage=storage,
                        owner_user_id=owner_user_id,
                    )
                    raw_audio_duration = aud_dur_sec
                    result_entry["duration"] = aud_dur_sec
                node.summary = f"音频 v{next_ver}: {prompt[:80]}"
            else:
                raise ValueError(f"Unsupported node_type: {node.node_type}")

        if lock_lost.is_set():
            raise RuntimeError(f"Node {node_id} lock expired during generation; aborting commit.")

        if run_id or task_id:
            if run_id:
                from app.core.redis import is_run_cancelled

                if await is_run_cancelled(run_id):
                    raise ExecutionCancelledError("任务已被停止或撤销，放弃写入结果")
            if task_id:
                from app.models.task import TaskItem

                cur_t_status = await db.scalar(
                    select(TaskItem.status)
                    .where(TaskItem.id == task_id)
                    .execution_options(populate_existing=True)
                )
                if cur_t_status == "cancelled":
                    raise ExecutionCancelledError("任务已取消，放弃写入结果")
            still_exists = await db.scalar(
                select(CanvasNode.id)
                .where(CanvasNode.id == node_id)
                .execution_options(populate_existing=True)
            )
            if still_exists is None:
                raise ExecutionCancelledError("目标节点已被删除或撤销，放弃写入结果")

        version_item = {
            "version": next_ver,
            "prompt": prompt,
            "created_at": datetime.now(UTC).isoformat(),
            **result_entry,
        }
        updated_versions = [*prev_versions, version_item]
        merged_output: dict[str, Any] = {
            **result_entry,
            "prompt": prompt,
            "active_version": next_ver,
            "versions": updated_versions,
            "error": None,
        }

        node.status = "done"
        node.output = merged_output
        node.version = next_ver
        flag_modified(node, "output")

        if canvas and not canvas.cover_url and node.node_type == "image" and result_entry.get("url"):
            canvas.cover_url = str(result_entry["url"])

        # When Seed Audio 1.0 has subtitles=True, update existing or create connected '音频字幕' Text node!
        spawned_sub_node: CanvasNode | None = None
        spawned_sub_edge: CanvasEdge | None = None
        updated_group_for_sub: CanvasNode | None = None
        pushed_nodes_for_sub: list[CanvasNode] = []
        updated_subtitle_group_before: dict[str, Any] | None = None
        if node.node_type == "audio" and bool(params.get("subtitles")):
            sub_text = _build_subtitle_markdown(
                prompt, raw_subtitle=raw_audio_subtitle, total_duration=raw_audio_duration
            )
            out_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            CanvasEdge.canvas_id == canvas_id,
                            CanvasEdge.source_node_id == node_id,
                        )
                    )
                ).all()
            )
            existing_sub: CanvasNode | None = None
            for oe in out_edges:
                cand_nd = await db.get(CanvasNode, oe.target_node_id)
                if cand_nd and cand_nd.node_type == "text" and "音频字幕" in (cand_nd.title or ""):
                    existing_sub = cand_nd
                    break

            if existing_sub is not None:
                sub_ver = int(existing_sub.version or 1) + 1
                sub_out = dict(existing_sub.output or {})
                sub_vers = list(sub_out.get("versions") or [])
                sub_vers.append(
                    {
                        "version": sub_ver,
                        "prompt": "音频自动字幕",
                        "created_at": datetime.now(UTC).isoformat(),
                        "text": sub_text,
                    }
                )
                sub_out.update({"text": sub_text, "active_version": sub_ver, "versions": sub_vers})
                existing_sub.output = sub_out
                existing_sub.version = sub_ver
                existing_sub.status = "done"
                existing_sub.summary = f"音频字幕: {prompt[:60]}"
                flag_modified(existing_sub, "output")
                spawned_sub_node = existing_sub
                merged_output["spawned_subtitle_node_id"] = existing_sub.id
                node.output = merged_output
                flag_modified(node, "output")
            else:
                from app.agents.canvas_ops import (
                    _compute_semantic_position,
                    _find_containing_group,
                    _recompute_group_bounds,
                )

                all_cvs_nodes = list(
                    (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == canvas_id))).all()
                )
                sub_x, sub_y = _compute_semantic_position(
                    placement="right_of",
                    anchor_node=node,
                    nodes=all_cvs_nodes,
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=None,
                )
                sub_id = generate_id("nod")
                spawned_sub_node = CanvasNode(
                    id=sub_id,
                    canvas_id=canvas_id,
                    node_type="text",
                    title=f"{node.title or '音频'} · 音频字幕",
                    status="done",
                    execution_mode="manual",
                    position_x=sub_x,
                    position_y=sub_y,
                    width=300.0,
                    height=260.0,
                    config={"prompt": f"字幕: {prompt[:60]}", "card_color": "amber"},
                    output={
                        "prompt": f"字幕: {prompt[:60]}",
                        "text": sub_text,
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "prompt": "音频自动字幕",
                                "created_at": datetime.now(UTC).isoformat(),
                                "text": sub_text,
                            }
                        ],
                    },
                    summary=f"音频字幕: {prompt[:60]}",
                    version=1,
                )
                spawned_sub_edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=node_id,
                    target_node_id=sub_id,
                )
                db.add(spawned_sub_node)
                db.add(spawned_sub_edge)
                await db.flush()
                merged_output["spawned_subtitle_node_id"] = sub_id
                merged_output["spawned_subtitle_edge_id"] = spawned_sub_edge.id
                node.output = merged_output
                flag_modified(node, "output")

                parent_grp = _find_containing_group(node_id, all_cvs_nodes)
                if parent_grp is not None:
                    before_sub_grp = {
                        "id": parent_grp.id,
                        "title": parent_grp.title,
                        "status": parent_grp.status,
                        "position_x": float(parent_grp.position_x),
                        "position_y": float(parent_grp.position_y),
                        "width": float(parent_grp.width) if parent_grp.width is not None else None,
                        "height": float(parent_grp.height) if parent_grp.height is not None else None,
                        "config": copy.deepcopy(dict(parent_grp.config or {})),
                        "output": copy.deepcopy(dict(parent_grp.output or {})),
                        "summary": parent_grp.summary or "",
                        "version": int(parent_grp.version or 1),
                    }
                    gcfg = dict(parent_grp.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if sub_id not in mids:
                        mids.append(sub_id)
                        gcfg["member_node_ids"] = mids
                        parent_grp.config = gcfg
                        flag_modified(parent_grp, "config")
                        by_id_map = {cn.id: cn for cn in [*all_cvs_nodes, spawned_sub_node]}
                        pushed_nodes_for_sub = _recompute_group_bounds(parent_grp, by_id_map)
                        updated_group_for_sub = parent_grp
                        updated_subtitle_group_before = before_sub_grp
                        merged_output["updated_subtitle_group_id"] = updated_group_for_sub.id
                        node.output = merged_output
                        flag_modified(node, "output")

        spawned_layer_nodes: list[CanvasNode] = []
        spawned_layer_edges: list[CanvasEdge] = []
        updated_group_for_layers: CanvasNode | None = None
        pushed_nodes_for_layers: list[CanvasNode] = []
        updated_layer_group_before: dict[str, Any] | None = None
        if node.node_type == "image" and extra_layer_entries:
            from app.agents.canvas_ops import (
                _find_containing_group,
                _recompute_group_bounds,
            )

            all_cvs_nodes_for_layers = list(
                (
                    await db.scalars(
                        select(CanvasNode).where(CanvasNode.canvas_id == canvas_id)
                    )
                ).all()
            )
            layer_now_iso = datetime.now(UTC).isoformat()
            base_img_title = (node.title or "图片").strip()[:150] or "图片"
            is_layer_mode = _coerce_bool(params.get("layer_decomposition"), False)

            base_card_w = float(node.width or 280.0)
            first_px_w = _safe_num(extra_layer_entries[0].get("width"), 0.0)
            first_px_h = _safe_num(extra_layer_entries[0].get("height"), 0.0)
            aspect_f = (
                (first_px_w / first_px_h)
                if (first_px_w > 0 and first_px_h > 0)
                else _ratio_to_aspect_float(ratio)
            )
            derived_card_h = (
                float(node.height or 260.0)
                if is_layer_mode
                else round(max(180.0, min(500.0, (base_card_w / max(0.3, aspect_f)) + 44.0)), 1)
            )

            non_group_obstacles = [
                cn
                for cn in all_cvs_nodes_for_layers
                if cn.id != node_id and not is_group_node(cn)
            ]
            strip_y = float(node.position_y)
            layer_base_x = float(node.position_x) + 340.0
            if is_layer_mode and non_group_obstacles:
                for _shift_try in range(20):
                    has_collision = False
                    for l_i in range(len(extra_layer_entries)):
                        cx0 = layer_base_x
                        cy0 = strip_y + (l_i * 250.0)
                        for obs in non_group_obstacles:
                            ox0 = float(obs.position_x)
                            oy0 = float(obs.position_y)
                            ow0 = float(obs.width or 280.0)
                            oh0 = float(obs.height or 260.0)
                            if (
                                cx0 < ox0 + ow0 + 24.0
                                and cx0 + base_card_w + 24.0 > ox0
                                and cy0 < oy0 + oh0 + 24.0
                                and cy0 + derived_card_h + 24.0 > oy0
                            ):
                                has_collision = True
                                break
                        if has_collision:
                            break
                    if not has_collision:
                        break
                    layer_base_x += base_card_w + 48.0
            elif not is_layer_mode and non_group_obstacles:
                for _shift_try in range(20):
                    has_collision = False
                    for s_i in range(1, len(extra_layer_entries) + 1):
                        cx0 = float(node.position_x) + s_i * (base_card_w + 48.0)
                        cy0 = strip_y
                        for obs in non_group_obstacles:
                            ox0 = float(obs.position_x)
                            oy0 = float(obs.position_y)
                            ow0 = float(obs.width or 280.0)
                            oh0 = float(obs.height or 260.0)
                            if (
                                cx0 < ox0 + ow0 + 24.0
                                and cx0 + base_card_w + 24.0 > ox0
                                and cy0 < oy0 + oh0 + 24.0
                                and cy0 + derived_card_h + 24.0 > oy0
                            ):
                                has_collision = True
                                break
                        if has_collision:
                            break
                    if not has_collision:
                        break
                    strip_y += derived_card_h + 48.0

            for idx, l_entry in enumerate(extra_layer_entries, start=1):
                layer_id = generate_id("nod")
                if is_layer_mode:
                    layer_title = f"{base_img_title} · 图层 #{idx}"[:200]
                    layer_prompt = f"{prompt} (图层 #{idx})"
                    child_params: dict[str, Any] = {"ratio": ratio, "transparent_bg": True}
                    child_summary = f"图层 #{idx}: {prompt[:64]}"
                    pos_x = round(layer_base_x, 1)
                    pos_y = round(strip_y + ((idx - 1) * 250.0), 1)
                    card_w = float(node.width or 280.0)
                    card_h = float(node.height or 260.0)
                else:
                    layer_title = f"{base_img_title} · 分镜 #{idx}"[:200]
                    layer_prompt = f"{prompt} (分镜 #{idx})"
                    child_params = {"ratio": ratio}
                    if transparent_bg:
                        child_params["transparent_bg"] = True
                    child_summary = f"分镜 #{idx}: {prompt[:64]}"
                    card_w = base_card_w
                    px_w = _safe_num(l_entry.get("width"), 0.0)
                    px_h = _safe_num(l_entry.get("height"), 0.0)
                    item_ar = (px_w / px_h) if (px_w > 0 and px_h > 0) else aspect_f
                    card_h = round(
                        max(180.0, min(500.0, (card_w / max(0.3, item_ar)) + 44.0)), 1
                    )
                    pos_x = round(float(node.position_x) + idx * (card_w + 48.0), 1)
                    pos_y = round(strip_y, 1)

                layer_ver_item = {
                    "version": 1,
                    "prompt": layer_prompt,
                    "created_at": layer_now_iso,
                    **l_entry,
                }
                layer_nd = CanvasNode(
                    id=layer_id,
                    canvas_id=canvas_id,
                    node_type="image",
                    title=layer_title,
                    status="done",
                    execution_mode=execution_mode,
                    position_x=pos_x,
                    position_y=pos_y,
                    width=card_w,
                    height=card_h,
                    config={
                        "prompt": layer_prompt[:500],
                        "model": l_entry.get("model_id"),
                        "params": child_params,
                    },
                    output={
                        **l_entry,
                        "prompt": layer_prompt[:500],
                        "active_version": 1,
                        "versions": [layer_ver_item],
                        "error": None,
                    },
                    summary=child_summary,
                    version=1,
                )
                layer_ed = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=node_id,
                    target_node_id=layer_id,
                )
                db.add(layer_nd)
                db.add(layer_ed)
                spawned_layer_nodes.append(layer_nd)
                spawned_layer_edges.append(layer_ed)

            await db.flush()
            merged_output["spawned_layer_node_ids"] = [ln.id for ln in spawned_layer_nodes]
            merged_output["spawned_layer_edge_ids"] = [le.id for le in spawned_layer_edges]
            node.output = merged_output
            flag_modified(node, "output")

            parent_grp_layers = _find_containing_group(node_id, all_cvs_nodes_for_layers)
            if parent_grp_layers is not None:
                before_layer_grp = {
                    "id": parent_grp_layers.id,
                    "title": parent_grp_layers.title,
                    "status": parent_grp_layers.status,
                    "position_x": float(parent_grp_layers.position_x),
                    "position_y": float(parent_grp_layers.position_y),
                    "width": (
                        float(parent_grp_layers.width)
                        if parent_grp_layers.width is not None
                        else None
                    ),
                    "height": (
                        float(parent_grp_layers.height)
                        if parent_grp_layers.height is not None
                        else None
                    ),
                    "config": copy.deepcopy(dict(parent_grp_layers.config or {})),
                    "output": copy.deepcopy(dict(parent_grp_layers.output or {})),
                    "summary": parent_grp_layers.summary or "",
                    "version": int(parent_grp_layers.version or 1),
                }
                gcfg = dict(parent_grp_layers.config or {})
                mids = list(gcfg.get("member_node_ids") or [])
                added_any = False
                for ln in spawned_layer_nodes:
                    if ln.id not in mids:
                        mids.append(ln.id)
                        added_any = True
                if added_any:
                    gcfg["member_node_ids"] = mids
                    parent_grp_layers.config = gcfg
                    flag_modified(parent_grp_layers, "config")
                    by_id_map = {
                        cn.id: cn
                        for cn in [*all_cvs_nodes_for_layers, *spawned_layer_nodes]
                    }
                    pushed_nodes_for_layers = _recompute_group_bounds(parent_grp_layers, by_id_map)
                    updated_group_for_layers = parent_grp_layers
                    updated_layer_group_before = before_layer_grp
                    merged_output["updated_layer_group_id"] = updated_group_for_layers.id
                    node.output = merged_output
                    flag_modified(node, "output")

        await db.commit()

        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.output",
                canvas_id=canvas_id,
                node_id=node_id,
                data={
                    "status": "done",
                    "progress": 100,
                    "output": merged_output,
                    "summary": node.summary,
                    "version": next_ver,
                    "prompt": prompt,
                },
            ),
        )

        if (
            spawned_sub_node is not None
            or spawned_layer_nodes
            or pushed_nodes_for_sub
            or pushed_nodes_for_layers
        ):
            from app.agents.canvas_ops import serialize_edge_for_sse, serialize_node_for_sse

            patch_nodes: list[dict[str, Any]] = []
            patch_edges: list[dict[str, Any]] = []
            seen_patch_nids: set[str] = set()

            for sn in [
                *([spawned_sub_node] if spawned_sub_node is not None else []),
                *spawned_layer_nodes,
                *([updated_group_for_sub] if updated_group_for_sub is not None else []),
                *([updated_group_for_layers] if updated_group_for_layers is not None else []),
                *pushed_nodes_for_sub,
                *pushed_nodes_for_layers,
            ]:
                if sn.id not in seen_patch_nids:
                    seen_patch_nids.add(sn.id)
                    patch_nodes.append(serialize_node_for_sse(sn))

            if spawned_sub_edge is not None:
                patch_edges.append(serialize_edge_for_sse(spawned_sub_edge))
            for led in spawned_layer_edges:
                patch_edges.append(serialize_edge_for_sse(led))

            await _safe_publish(
                canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=canvas_id,
                    data={
                        "nodes": patch_nodes,
                        "edges": patch_edges,
                    },
                ),
            )

        if updated_layer_group_before is not None or updated_subtitle_group_before is not None:
            ret_out = dict(merged_output)
            if updated_layer_group_before is not None:
                ret_out["_updated_layer_group_before"] = updated_layer_group_before
            if updated_subtitle_group_before is not None:
                ret_out["_updated_subtitle_group_before"] = updated_subtitle_group_before
            return ret_out

        return merged_output

    except ExecutionCancelledError:
        try:
            await db.rollback()
        except Exception:
            pass
        raise

    except asyncio.CancelledError:
        try:
            await db.rollback()
            fresh_node = await db.get(CanvasNode, node_id)
            if fresh_node is not None and fresh_node.status == "generating":
                fresh_node.status = "failed"
                fresh_node.output = {**dict(fresh_node.output or {}), "error": "任务执行超时或被系统取消"}
                flag_modified(fresh_node, "output")
                await db.commit()
        except Exception:
            pass
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                node_id=node_id,
                data={"status": "failed", "error": "任务执行超时或被系统取消"},
            ),
        )
        raise

    except Exception as exc:
        try:
            await db.rollback()
            fresh_node = await db.get(CanvasNode, node_id)
            if fresh_node is not None:
                fresh_node.status = "failed"
                err_out = {**dict(fresh_node.output or {}), "error": str(exc)}
                fresh_node.output = err_out
                flag_modified(fresh_node, "output")
                await db.commit()
        except Exception:
            pass
        await _safe_publish(
            canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=canvas_id,
                node_id=node_id,
                data={"status": "failed", "error": str(exc)},
            ),
        )
        raise
    finally:
        stop_renew.set()
        renew_task.cancel()
        try:
            await renew_task
        except asyncio.CancelledError:
            pass
        await release_node_lock(node_id, lock_token)


async def _persist_media_result(
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    media_url: str | None,
    media_bytes: bytes | None,
    mime_type: str,
    *,
    owner_user_id: str | None = None,
    prompt: str = "",
) -> dict[str, Any]:
    """Always mirror vendor/generated media into our configured StorageProvider so URLs never expire."""
    if media_url and media_url.startswith("data:"):
        import base64 as _b64

        header, _, b64_payload = media_url.partition(",")
        data_mime = mime_type
        if ";" in header and header.startswith("data:"):
            parsed_m = header[5:].split(";", 1)[0].strip()
            if parsed_m:
                data_mime = parsed_m
        raw_data = _b64.b64decode(b64_payload)
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            content_type=data_mime,
        )
        stored = await storage.put_bytes(raw_data, object_key=key, content_type=data_mime)
    elif media_url:
        stored = await storage.mirror_from_url(media_url, category=f"canvas/{node.canvas_id}")
    elif media_bytes is not None:
        ext = ".svg" if mime_type == "image/svg+xml" else ".wav" if mime_type == "audio/wav" else None
        filename = f"{node.id}{ext}" if ext else None
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            filename=filename,
            content_type=mime_type,
        )
        stored = await storage.put_bytes(media_bytes, object_key=key, content_type=mime_type)
    else:
        raise RuntimeError("Provider returned neither media_url nor media_bytes.")

    asset = Asset(
        canvas_id=node.canvas_id,
        media_type=node.node_type,
        storage_provider=stored.provider,
        object_key=stored.object_key,
        public_url=stored.public_url,
        thumbnail_url=stored.thumbnail_url or stored.public_url,
        mime_type=stored.content_type,
        file_size=stored.size,
        meta={
            "user_id": owner_user_id,
            "source_node_id": node.id,
            "title": node.title or node.node_type,
            "prompt": prompt[:500],
            "saved": False,
        },
    )
    db.add(asset)
    await db.flush()
    return {
        "url": stored.public_url,
        "thumbnail_url": stored.thumbnail_url or stored.public_url,
        "object_key": stored.object_key,
        "mime_type": stored.content_type,
        "size_bytes": stored.size,
        "asset_id": asset.id,
    }
