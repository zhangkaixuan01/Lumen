"""Subtitle formatting, fallback extraction and derived text node persistence."""

from __future__ import annotations

import copy
import logging
import math
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm.exc import StaleDataError

from app.agents.ops.event_snapshots import _node_snapshot
from app.core.media_versions import append_edit
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.orchestration.generation_rules import _MAX_NODE_VERSIONS, _safe_num
from app.orchestration.media_processing import _SUBTITLE_SRT_EXCERPT_CHARS, _SUBTITLE_SRT_INLINE_LIMIT_BYTES
from app.services.subtitle_timing import SubtitleTimingError, _format_srt_ts
from app.storage import StorageProvider
from app.storage.media import upload_media_bytes

logger = logging.getLogger(__name__)


async def _maybe_offload_large_srt(
    srt_text: str,
    *,
    storage: StorageProvider,
    canvas_id: str,
    node_id: str,
    suffix: str,
) -> tuple[str, str | None]:
    """If SRT exceeds 100 KB, store full file in object storage and return (compact_excerpt, url)."""
    raw_bytes = srt_text.encode("utf-8")
    if len(raw_bytes) <= _SUBTITLE_SRT_INLINE_LIMIT_BYTES:
        return srt_text, None
    try:
        key = storage.build_object_key(
            category=f"canvas/{canvas_id}/subtitles",
            filename=f"{node_id}_{suffix}.srt",
            content_type="text/plain; charset=utf-8",
        )
        stored = await upload_media_bytes(storage, raw_bytes, object_key=key, content_type="text/plain; charset=utf-8")
        excerpt = srt_text[:_SUBTITLE_SRT_EXCERPT_CHARS].rstrip() + "\n\n... (完整 SRT 字幕已转存至 subtitle_srt_url)"
        return excerpt, stored.public_url
    except Exception as srt_exc:
        logger.warning("Failed offloading large SRT for node %s: %s", node_id, srt_exc)
        return srt_text[:_SUBTITLE_SRT_EXCERPT_CHARS], None


_SA15_CONSTRAINT_LINE_RE = re.compile(r"【[^】]*(?:录音约束|约束|朗读规则|整体要求)[^】]*】[^\n]*")
_SA15_NON_DIALOGUE_HEADER_RE = re.compile(
    r"^[ \t]*\[(?:整体要求|Speakers?|说话人|角色设定|角色|Background|背景"
    r"|环境音|音效|配乐|BGM|全局设定|声音设计|音频规格)[^\]]*\][ \t\r]*$",
    re.IGNORECASE | re.MULTILINE,
)
_SA15_DIALOGUE_HEADER_RE = re.compile(
    r"^[ \t]*\[(?:Timeline|时间轴|台词|Dialogue|对白|旁白|正文)[^\]]*\][ \t\r]*$",
    re.IGNORECASE | re.MULTILINE,
)
_SA15_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\s*(?:\[\s*(?:spk\d+|说话人[^\]]{0,16})\s*\]\s*)?"
    r"\[\s*\d+(?:\.\d+)?s?(?:\s*[-:~：]\s*\d+(?:\.\d+)?s?)?\s*\]\s*",
    re.IGNORECASE,
)
_AUDIO_SPOKEN_TITLE_CUE_RE = re.compile(r"(?:配音|旁白|独白|台词|对白|人声)")
_AUDIO_NEGATED_SPOKEN_RE = re.compile(r"(?:无|不含|不要|没有|禁|零)\s*(?:人声|配音|旁白|独白|台词|对白)")
_AUDIO_NEGATED_BGM_RE = re.compile(
    r"(?:无|不含|不要|没有|禁|零)\s*(?:配乐|bgm|纯音乐|音乐|伴奏|旋律)",
    re.IGNORECASE,
)
_AUDIO_SFX_CUE_RE = re.compile(
    r"(?:音效|拟音|环境音|雨声|雷声|脚步|刺啦|爆炸|\bsfx\b|\bfoley\b|\bambience\b)",
    re.IGNORECASE,
)
_AUDIO_BGM_CUE_RE = re.compile(
    r"(?:配乐|\bbgm\b|纯音乐|伴奏|旋律)",
    re.IGNORECASE,
)


def _infer_audio_purpose_when_empty(
    *,
    node_title: str | None,
    prompt_text: str | None,
    has_voice_signal: bool,
) -> str:
    clean_title = _AUDIO_NEGATED_SPOKEN_RE.sub("", str(node_title or ""))
    if has_voice_signal or bool(_AUDIO_SPOKEN_TITLE_CUE_RE.search(clean_title)):
        return "voice"
    combined_tp = f"{node_title or ''}\n{prompt_text or ''}"
    clean_tp_bgm = _AUDIO_NEGATED_BGM_RE.sub("", combined_tp)
    if bool(_AUDIO_SFX_CUE_RE.search(combined_tp)) and not bool(_AUDIO_BGM_CUE_RE.search(clean_tp_bgm)):
        return "sfx"
    return "music"


_SA15_SPEAKER_PREFIX_RE = re.compile(r"^\s*(?:@?[^\s：:（(]{1,24})(?:\s*[（(][^）)]{1,40}[）)])?\s*[：:]\s*")
_SA15_QUOTED_DIALOGUE_RE = re.compile(r"“([^”]+)”|\"([^\"]+)\"|「([^」]+)」|『([^』]+)』")
_SA15_END_OF_TIMESTAMP_RE = re.compile(r"<\s*end_of_timestamp\s*>", re.IGNORECASE)
_SA15_PAREN_CUE_RE = re.compile(r"[（(][^）)]{0,80}[）)]")
_SA15_PUNCT_SPACE_RE = re.compile(r"[\s，,。\.、；;：:！!？\?—\-…·~～/\\|]+")
_SA15_SPEAKER_VERB_QUOTE_RE = re.compile(
    r"^\s*(?:@?[^\s，,。\.！？!?；;：:]{1,16})(?:[（(][^）)]{1,40}[）)])?"
    r"[^\n，,。\.！？!?；;]{0,12}(?:说道|开口道|轻声道|低声道|大喊|喊道|问道|答道|念道|喃喃道|说|喊|问|念|唱|低语)"
    r"\s*[：:]?\s*(?:“[^”]+”|\"[^\"]+\"|「[^」]+」|『[^』]+』)\s*[。！？!?.…]*\s*$",
    re.MULTILINE,
)
_SA15_META_INSTRUCTION_LINE_RE = re.compile(
    r"(?:"
    r"只朗读引号内台词|其余指示不朗读|不要朗读|切勿朗读|勿朗读|禁止|严禁|避免|不得|切忌"
    r"|^\s*(?:[-*•\d.、]+\s*)?(?:要求|整体要求|约束|录音约束|朗读规则|规则|注意|提示|风格|氛围|背景|环境音|音效|配乐|BGM|音色|语速|情绪|人设|设定|说明|备注)\s*[：:]"
    r")",
    re.IGNORECASE,
)
_SA15_UNQUOTED_META_LINE_RE = re.compile(
    r"(?:"
    r"只朗读引号内台词|其余指示不朗读|不要朗读|切勿朗读|勿朗读"
    r"|^\s*(?:[-*•\d.、]+\s*)?(?:要求|整体要求|约束|录音约束|朗读规则|规则|注意|提示|风格|氛围|背景|环境音|音效|配乐|BGM|音色|语速|情绪|人设|设定|说明|备注)\s*[：:]"
    r")",
    re.IGNORECASE,
)


def _extract_dialogue_for_subtitle_fallback(text: str, *, force_strip: bool = False) -> str:
    """Strip Seed Audio 1.5 stage directions/headers and extract quoted dialogue lines for SRT fallback."""
    raw = _SA15_END_OF_TIMESTAMP_RE.sub("", (text or "")).strip()
    if not raw:
        return ""
    has_script_markers = bool(
        _SA15_CONSTRAINT_LINE_RE.search(raw)
        or _SA15_NON_DIALOGUE_HEADER_RE.search(raw)
        or _SA15_DIALOGUE_HEADER_RE.search(raw)
        or re.search(r"\[\s*\d+(?:\.\d+)?s?\s*[-:~：]\s*\d+(?:\.\d+)?s?\s*\]", raw)
        or re.search(
            r"^\s*(?:@?[^\s：:（(]{1,24})(?:\s*[（(][^）)]{1,40}[）)])?\s*[：:]\s*(?:“[^”]+”|\"[^\"]+\"|「[^」]+」|『[^』]+』)\s*[。！？!?.…]*\s*$",
            raw,
            re.MULTILINE,
        )
    )
    looks_like_script = force_strip or has_script_markers
    if not looks_like_script:
        return raw

    cleaned = _SA15_CONSTRAINT_LINE_RE.sub("", raw)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    has_explicit_dialogue_section = any(
        _SA15_DIALOGUE_HEADER_RE.match(ln) or _SA15_TIMESTAMP_PREFIX_RE.match(ln) for ln in lines
    )
    in_meta_section = False
    kept_lines: list[str] = []
    for st in lines:
        if _SA15_NON_DIALOGUE_HEADER_RE.match(st):
            in_meta_section = True
            continue
        if _SA15_DIALOGUE_HEADER_RE.match(st):
            in_meta_section = False
            continue
        if in_meta_section:
            # Stay inside metadata block unless a timestamped or genuine untimestamped dialogue line starts
            line_quotes = [
                next((g for g in m.groups() if g), "").strip() for m in _SA15_QUOTED_DIALOGUE_RE.finditer(st)
            ]
            meaningful_quotes = [
                q for q in line_quotes if q and q not in ("只朗读引号内台词", "只朗读引号内台词，其余指示不朗读")
            ]
            if not meaningful_quotes:
                continue
            if _SA15_TIMESTAMP_PREFIX_RE.match(st):
                in_meta_section = False
            else:
                if has_explicit_dialogue_section:
                    continue
                after_speaker = _SA15_SPEAKER_PREFIX_RE.sub("", st).strip()
                if not after_speaker or after_speaker[0] not in ("“", '"', "「", "『"):
                    continue
                outside_full = _SA15_QUOTED_DIALOGUE_RE.sub("", st).strip()
                if _SA15_META_INSTRUCTION_LINE_RE.search(outside_full):
                    continue
                outside_after_speaker = _SA15_QUOTED_DIALOGUE_RE.sub("", after_speaker).strip()
                residual = _SA15_PAREN_CUE_RE.sub("", outside_after_speaker)
                residual = _SA15_PUNCT_SPACE_RE.sub("", residual)
                if residual:
                    continue
                in_meta_section = False
        kept_lines.append(st)

    candidate_text = "\n".join(kept_lines).strip()
    should_extract_quotes_exclusively = has_script_markers or bool(_SA15_SPEAKER_VERB_QUOTE_RE.search(candidate_text))
    if should_extract_quotes_exclusively:
        extracted_lines: list[str] = []
        for st in kept_lines:
            if st.startswith("[") and st.endswith("]"):
                continue
            line_quotes = [
                next((g for g in m.groups() if g), "").strip() for m in _SA15_QUOTED_DIALOGUE_RE.finditer(st)
            ]
            meaningful_quotes = [
                q for q in line_quotes if q and q not in ("只朗读引号内台词", "只朗读引号内台词，其余指示不朗读")
            ]
            if meaningful_quotes:
                outside_full = _SA15_QUOTED_DIALOGUE_RE.sub("", st).strip()
                if _SA15_META_INSTRUCTION_LINE_RE.search(outside_full):
                    continue
                extracted_lines.extend(meaningful_quotes)
                continue
            s1 = _SA15_TIMESTAMP_PREFIX_RE.sub("", st).strip()
            if not s1 or _SA15_UNQUOTED_META_LINE_RE.search(s1):
                continue
            if has_script_markers:
                s1 = _SA15_SPEAKER_PREFIX_RE.sub("", s1).strip()
            if s1 and "只朗读引号内台词" not in s1:
                extracted_lines.append(s1)
        if extracted_lines:
            return "\n".join(extracted_lines)

    stripped_lines: list[str] = []
    for st in kept_lines:
        if st.startswith("[") and st.endswith("]"):
            continue
        s1 = _SA15_TIMESTAMP_PREFIX_RE.sub("", st).strip()
        if has_script_markers:
            s1 = _SA15_SPEAKER_PREFIX_RE.sub("", s1).strip()
        if s1 and "只朗读引号内台词" not in s1:
            stripped_lines.append(s1)
    return "\n".join(stripped_lines).strip() or cleaned.strip() or raw


def _subtitle_entries(raw: Any) -> list[Any]:
    entries = (
        (raw.get("sentences") or raw.get("utterances") or raw.get("segments") or raw.get("list"))
        if isinstance(raw, dict)
        else raw
    )
    return entries if isinstance(entries, list) else []


def has_timed_raw_subtitle(raw: Any) -> bool:
    return any(
        isinstance(row, dict)
        and str(row.get("text") or row.get("word") or "").strip()
        and any(k in row for k in ("start_time", "begin_time", "end_time", "start", "end"))
        for row in _subtitle_entries(raw)
    )


def _compact_audio_subtitle_payload(raw_subtitle: Any) -> dict[str, Any] | None:
    """Keep incomplete native timings detectable after storage, without persisting invalid JSON."""
    if not has_timed_raw_subtitle(raw_subtitle):
        return None
    from_ms_key = isinstance(raw_subtitle, dict) and (raw_subtitle.get("sentences") or raw_subtitle.get("utterances"))
    compact: list[dict[str, Any]] = []

    def stamp(value: Any) -> Any:
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            if math.isfinite(_safe_num(value, math.nan)):
                return value
        return None

    for item in _subtitle_entries(raw_subtitle):
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or item.get("word") or "").strip()
        if not txt:
            continue
        if len(compact) >= 400 or len(txt) > 400:
            # Keep bounded metadata, never present a partial sentence list as a complete track.
            return {"timing_error": "原生字幕过长，缓存不完整，请使用完整字幕或补充台词"}
        has_ms_field = any(k in item for k in ("start_time", "begin_time", "end_time"))
        st = stamp(item.get("start_time", item.get("begin_time", item.get("start"))))
        ed = stamp(item.get("end_time", item.get("end")))
        if from_ms_key or has_ms_field:
            compact.append({"text": txt, "start_time": st, "end_time": ed})
        else:
            compact.append({"text": txt, "start": st, "end": ed})
    return {"sentences": compact} if (from_ms_key or "start_time" in compact[0]) else {"segments": compact}


def _is_raw_int_ts(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    if isinstance(val, str):
        return val.strip().isdigit()
    return False


def _build_subtitle_markdown(
    text: str,
    *,
    raw_subtitle: Any = None,
    total_duration: Any = None,
    strip_stage_directions: bool = False,
) -> str:
    """Build timecoded SRT subtitle lines, preferring real Volcengine TTS sentence/utterance timestamps."""
    lines = ["# 音频字幕 (SRT 时间轴)\n"]
    segments: list[tuple[float, float, str]] = []
    utterances = _subtitle_entries(raw_subtitle)

    tot_dur_hint = _safe_num(total_duration, 0.0)

    # Validate *before* any lossy transformations. A malformed native track
    # must not publish a credible-looking subset of the spoken words.
    timed = has_timed_raw_subtitle(raw_subtitle)
    raw_entries: list[tuple[float, float, str, bool, bool]] = []
    for utt in utterances:
        if not isinstance(utt, dict):
            continue
        seg_txt = str(utt.get("text") or utt.get("word") or "").strip()
        if not seg_txt:
            continue
        has_ms_field = any(k in utt for k in ("start_time", "begin_time", "end_time"))
        raw_start = utt.get("start_time", utt.get("begin_time", utt.get("start")))
        raw_end = utt.get("end_time", utt.get("end"))
        if timed:
            st_f, ed_f = _safe_num(raw_start, -1.0), _safe_num(raw_end, -1.0)
            if (
                isinstance(raw_start, bool)
                or isinstance(raw_end, bool)
                or not math.isfinite(st_f)
                or not math.isfinite(ed_f)
                or st_f < 0
                or ed_f <= st_f
                or (raw_entries and st_f < raw_entries[-1][0])
            ):
                raise SubtitleTimingError("原生字幕起止时间无效或倒序", f"[{raw_start}-{raw_end}] {seg_txt}")
            is_int_pair = _is_raw_int_ts(raw_start) and _is_raw_int_ts(raw_end)
            raw_entries.append((st_f, ed_f, seg_txt, has_ms_field, is_int_pair))

    if raw_entries:
        max_raw_ts = max(max(st, ed) for st, ed, _, _, _ in raw_entries)
        any_ms_field = any(flag for _, _, _, flag, _ in raw_entries)
        all_raw_int = all(is_int for _, _, _, _, is_int in raw_entries)
        if tot_dur_hint > 0.0:
            if max_raw_ts <= tot_dur_hint * 1.5:
                use_ms = False
            elif max_raw_ts > max(tot_dur_hint * 2.5, 10.0):
                use_ms = True
            else:
                use_ms = False
        else:
            use_ms = (any_ms_field and all_raw_int) or (all_raw_int and max_raw_ts >= 100.0) or (max_raw_ts >= 3600.0)
        for st_f, ed_f, seg_txt, _, _ in raw_entries:
            if use_ms:
                st_f /= 1000.0
                ed_f /= 1000.0
            if round(st_f * 1000) >= round(ed_f * 1000) or (tot_dur_hint > 0 and ed_f > tot_dur_hint + 0.05):
                raise SubtitleTimingError("原生字幕时长无效", f"[{st_f}-{ed_f}] {seg_txt}")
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

    spoken_source = _extract_dialogue_for_subtitle_fallback(text, force_strip=strip_stage_directions)
    clauses = [c.strip() for c in re.split(r"[。！？!?；;\n]+", spoken_source.strip()) if c.strip()]
    if not clauses:
        clauses = [spoken_source.strip() or "（无台词内容）"]
    tot_dur = _safe_num(total_duration, 0.0)
    total_chars = max(1, sum(len(c) for c in clauses))
    cur_sec = 0.0
    # Reserve space for every remaining clause. The previous per-cue minimum
    # could push the last line beyond the end, especially on very short clips.
    min_cue = min(0.1, tot_dur / len(clauses))
    for idx, cl in enumerate(clauses, start=1):
        if tot_dur > 0.0:
            latest = tot_dur - (len(clauses) - idx) * min_cue
            dur = max(min_cue, tot_dur * len(cl) / total_chars)
            end_sec = tot_dur if idx == len(clauses) else min(latest, cur_sec + dur)
        else:
            dur = max(1.8, min(6.0, len(cl) * 0.28))
            end_sec = cur_sec + dur
        lines.append(f"{idx}")
        lines.append(f"{_format_srt_ts(cur_sec)} --> {_format_srt_ts(end_sec)}")
        lines.append(f"{cl}\n")
        cur_sec = end_sec
    return "\n".join(lines)


async def editable_linked_subtitle(db: AsyncSession, canvas_id: str, node_id: str) -> CanvasNode | None:
    """Manual extraction and generation can update only an unlocked, idle subtitle on this canvas."""
    rows = await db.scalars(
        select(CanvasNode)
        .join(CanvasEdge, CanvasEdge.target_node_id == CanvasNode.id)
        .where(
            CanvasEdge.canvas_id == canvas_id,
            CanvasEdge.source_node_id == node_id,
            CanvasNode.canvas_id == canvas_id,
            CanvasNode.node_type == "text",
            CanvasNode.title.contains("音频字幕"),
        )
        .order_by(CanvasNode.id)
        .with_for_update(of=CanvasNode)
        .execution_options(populate_existing=True)
    )
    for subtitle in rows:
        if not (subtitle.config or {}).get("locked") and subtitle.status not in ("queued", "planning", "generating"):
            return subtitle
    return None


async def _persist_audio_subtitle(
    db: AsyncSession,
    node: CanvasNode,
    merged_output: dict[str, Any],
    prompt: str,
    sub_text: str,
    *,
    edit: dict[str, Any] | None = None,
) -> tuple[
    CanvasNode, CanvasNode | None, CanvasEdge | None, CanvasNode | None, list[CanvasNode], dict[str, Any] | None
]:
    """Version or create the linked subtitle node and preserve layout changes for undo."""
    canvas_id, node_id = node.canvas_id, node.id
    spawned_sub_node = spawned_sub_edge = updated_group_for_sub = updated_subtitle_group_before = None
    pushed_nodes_for_sub = []
    existing_sub = await editable_linked_subtitle(db, canvas_id, node_id)
    if existing_sub is not None:
        snapshot = _node_snapshot(existing_sub)
        sub_out = dict(existing_sub.output or {})
        existing_sub.version = append_edit(
            sub_out,
            {"prompt": "音频自动字幕", "created_at": datetime.now(UTC).isoformat(), "text": sub_text},
            existing_sub.version,
            limit=_MAX_NODE_VERSIONS,
        )
        existing_sub.output = sub_out
        existing_sub.status = "done"
        existing_sub.summary = f"音频字幕: {prompt[:60]}"
        flag_modified(existing_sub, "output")
        if edit is not None:
            # Capture the guard before releasing the row lock. A subsequent
            # collaborator's write must never become our undo baseline.
            existing_sub.updated_at = datetime.now(UTC)
            edit.update(
                kind="update_node",
                node_id=existing_sub.id,
                title=existing_sub.title,
                before=snapshot,
                after_updated_at=existing_sub.updated_at.isoformat(),
                after_version=existing_sub.version,
            )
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
            (
                await db.scalars(
                    select(CanvasNode)
                    .options(
                        load_only(
                            CanvasNode.id,
                            CanvasNode.node_type,
                            CanvasNode.position_x,
                            CanvasNode.position_y,
                            CanvasNode.width,
                            CanvasNode.height,
                            CanvasNode.config,
                        )
                    )
                    .where(CanvasNode.canvas_id == canvas_id)
                )
            ).all()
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
            title=f"{(node.title or '音频')[:193]} · 音频字幕",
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
            parent_grp = await db.scalar(
                select(CanvasNode).where(CanvasNode.id == parent_grp.id).execution_options(populate_existing=True)
            )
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
                await db.flush()
                rehydrate_sub_ids = list(dict.fromkeys([node_id, sub_id]))
                sub_edge_id = spawned_sub_edge.id if spawned_sub_edge is not None else None
                cand_pushed_sub: list[CanvasNode] = []
                sub_grp_ok = False
                try:
                    async with db.begin_nested():
                        mids.append(sub_id)
                        gcfg["member_node_ids"] = mids
                        parent_grp.config = gcfg
                        flag_modified(parent_grp, "config")
                        by_id_map = {cn.id: cn for cn in [*all_cvs_nodes, spawned_sub_node]}
                        cand_pushed_sub = _recompute_group_bounds(parent_grp, by_id_map)
                        await db.flush()
                        sub_grp_ok = True
                except StaleDataError as grp_stale_exc:
                    logger.warning(
                        "Subtitle group bounds push hit StaleDataError on canvas %s; "
                        "preserving primary node output: %s",
                        canvas_id,
                        grp_stale_exc,
                    )
                    pushed_nodes_for_sub = []
                    updated_group_for_sub = None
                    updated_subtitle_group_before = None
                    rehydrated_sub = {
                        cn.id: cn
                        for cn in (
                            await db.scalars(
                                select(CanvasNode)
                                .where(CanvasNode.id.in_(rehydrate_sub_ids))
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    }
                    if node_id in rehydrated_sub:
                        node = rehydrated_sub[node_id]
                    if sub_id in rehydrated_sub:
                        spawned_sub_node = rehydrated_sub[sub_id]
                    if sub_edge_id is not None:
                        rehydrated_sub_edge = await db.scalar(
                            select(CanvasEdge)
                            .where(CanvasEdge.id == sub_edge_id)
                            .execution_options(populate_existing=True)
                        )
                        if rehydrated_sub_edge is not None:
                            spawned_sub_edge = rehydrated_sub_edge
                if sub_grp_ok:
                    pushed_nodes_for_sub = cand_pushed_sub
                    updated_group_for_sub = parent_grp
                    updated_subtitle_group_before = before_sub_grp
                    merged_output["updated_subtitle_group_id"] = updated_group_for_sub.id
                    node.output = merged_output
                    flag_modified(node, "output")
    return (
        node,
        spawned_sub_node,
        spawned_sub_edge,
        updated_group_for_sub,
        pushed_nodes_for_sub,
        updated_subtitle_group_before,
    )
