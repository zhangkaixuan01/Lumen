"""Render prepared media jobs in dependency order, without acquiring canvas transaction locks."""

from __future__ import annotations

import asyncio
import copy
import io
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from PIL import Image

from app.agents.deps import AgentDeps
from app.agents.ops.batch_rules import _cleanup_uploaded_keys, _infer_video_mime_type
from app.agents.ops.timeline_rules import (
    _align_script_cues_sync,
    _extract_script_from_media_spec,
    _infer_rough_cut_default_sub_style,
    _make_sfx_resolver,
    _vspec_to_media_ref_info,
)
from app.core.canvas_values import _safe_float
from app.services.usage_audit import audit_scope
from app.storage.auth import (
    is_internal_storage_url,
)
from app.storage.media import upload_media_file

STAGE_B_OP_TIMEOUT_SEC = 90.0


async def render_media_jobs(
    deps: AgentDeps,
    stage_a_jobs: dict[int, dict[str, Any]],
    staged_media: dict[int, dict[str, Any]],
    all_uploaded_keys: list[str],
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    from app.services.audio_clip import (
        _run_audio_concat_sync,
        _run_audio_process_sync,
        _run_extract_audio_from_video_sync,
        probe_audio_duration_sync,
    )
    from app.services.audio_clip_dialogue import edited_dialogue
    from app.services.clip_range import clip_window, valid_clip_span
    from app.services.image_studio import (
        MAX_STUDIO_IMAGE_PIXELS,
        SubprocessCancelToken,
        activate_subprocess_cancel_token,
        load_studio_media_bytes_sync,
        load_studio_media_to_path_sync,
        process_image_studio_sync,
        reset_subprocess_cancel_token,
    )
    from app.services.rough_cut import render_rough_cut_media_sync
    from app.services.video_clip import (
        _run_video_clips_pipeline_sync,
        extract_video_frame_sync,
        probe_video_stream_sync,
    )

    # ---------------- STAGE B: Lock-Free Worker Thread Media Stage ----------------
    staged_ref_outputs: dict[str, dict[str, Any]] = {}
    staged_tl_specs: dict[str, dict[str, Any]] = {}

    def _hydrate_from_staged_ref(spec: dict[str, Any]) -> dict[str, Any]:
        b_ref = spec.get("from_stage_b_ref")
        if b_ref and b_ref in staged_ref_outputs:
            merged = dict(spec)
            merged.update(staged_ref_outputs[b_ref])
            return merged
        return spec

    def _is_stage_b_internal_authorized(
        src_url: str | None,
        src_obj_key: str | None = None,
    ) -> bool:
        return bool(is_internal_storage_url(str(src_url or ""), deps.storage) or str(src_obj_key or "").strip())

    stage_b_loop = asyncio.get_running_loop()

    for idx in sorted(stage_a_jobs.keys()):
        job = stage_a_jobs[idx]
        op_type = job["op"]
        op_uploaded_keys: list[str] = []
        cancel_token = SubprocessCancelToken()
        ctx_tok = activate_subprocess_cancel_token(cancel_token)

        try:
            with tempfile.TemporaryDirectory(prefix=f"lumen_stageb_{op_type}_") as tmp_str:
                tmp_dir = Path(tmp_str)
                try:
                    if op_type == "video_clip":
                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        if job["mode"] == "extract_audio":
                            out_fmt_vc = job.get("output_format", "wav")

                            def _do_video_extract_audio(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt_vc: Literal["mp3", "wav"] = out_fmt_vc,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                src_path = load_studio_media_to_path_sync(
                                    tspec["url"],
                                    tmp_dir,
                                    filename_prefix="src_vid_aud",
                                    default_ext=".mp4",
                                    storage=deps.storage,
                                    object_key=tspec.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        tspec["url"], tspec.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                ed_raw = job.get("end_sec")
                                eff_ed = float(ed_raw) if (ed_raw is not None and float(ed_raw) > 0) else None
                                return _run_extract_audio_from_video_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_path=src_path,
                                    start_sec=float(job.get("start_sec") or 0.0),
                                    eff_end=eff_ed,
                                    volume_gain_db=float(job.get("volume_gain_db") or 0.0),
                                    normalize_loudness=bool(job.get("normalize_loudness", False)),
                                    output_format=out_fmt_vc,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes_vc, aud_dur_vc = await asyncio.wait_for(
                                asyncio.to_thread(_do_video_extract_audio),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime_vc = "audio/mpeg" if out_fmt_vc == "mp3" else "audio/wav"
                            a_key_vc = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"extracted_audio.{out_fmt_vc}",
                                content_type=a_mime_vc,
                            )
                            stored_a_vc = await deps.storage.put_bytes(
                                aud_bytes_vc, object_key=a_key_vc, content_type=a_mime_vc
                            )
                            op_uploaded_keys.append(stored_a_vc.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "extract_audio",
                                "save_as_new": True,
                                "stored": stored_a_vc,
                                "mime_type": a_mime_vc,
                                "output_format": out_fmt_vc,
                                "duration": round(aud_dur_vc, 2),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            a_payload_vc = {
                                "url": stored_a_vc.public_url,
                                "object_key": stored_a_vc.object_key,
                            }
                            if job.get("ref"):
                                staged_ref_outputs[str(job["ref"])] = a_payload_vc
                            for r_name in job.get("refs") or []:
                                if r_name:
                                    staged_ref_outputs[str(r_name)] = a_payload_vc
                            continue

                        sub_ref_name = job.get("sub_stage_b_ref")
                        sub_text_eff = job["sub_text"]
                        if not sub_text_eff and sub_ref_name and sub_ref_name in staged_ref_outputs:
                            sub_text_eff = str(staged_ref_outputs[sub_ref_name].get("text") or "")

                        def _do_video_clip(
                            tspec: dict[str, Any] = tspec,
                            tmp_dir: Path = tmp_dir,
                            job: dict[str, Any] = job,
                            sub_text_eff: str = sub_text_eff,
                        ) -> list[tuple[str, bytes, bytes | None, float]]:
                            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                            src_path = load_studio_media_to_path_sync(
                                tspec["url"],
                                tmp_dir,
                                filename_prefix="src_vid",
                                default_ext=".mp4",
                                storage=deps.storage,
                                object_key=tspec.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec["url"], tspec.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            has_audio, total_dur = probe_video_stream_sync(ffmpeg_exe, src_path)
                            eff_total = total_dur if total_dur > 0 else 5.0
                            mode = job["mode"]
                            clip_specs_run: list[tuple[float, float, str]] = []
                            if mode == "split":
                                raw_segs = job.get("segments")
                                if raw_segs:
                                    for s_i, seg in enumerate(raw_segs[:8]):
                                        if isinstance(seg, dict):
                                            st = max(0.0, _safe_float(seg.get("start_sec"), 0.0))
                                            ed = _safe_float(seg.get("end_sec"), eff_total)
                                            st, ed = clip_window(st, ed, eff_total)
                                            stitle = (
                                                str(seg.get("title") or "").strip()[:200]
                                                or f"{tspec['title']} · 片段 {s_i + 1}"
                                            )
                                            clip_specs_run.append((st, ed, stitle))
                                if not clip_specs_run:
                                    sc = job["split_count"]
                                    if not valid_clip_span(0, eff_total, count=sc):
                                        raise ValueError("原视频时长过短，无法拆分为指定段数")
                                    seg_len = eff_total / sc
                                    for s_i in range(sc):
                                        st = round(s_i * seg_len, 3)
                                        ed = eff_total if s_i == sc - 1 else round((s_i + 1) * seg_len, 3)
                                        clip_specs_run.append(
                                            (st, max(st + 0.2, ed), f"{tspec['title']} · 片段 {s_i + 1}")
                                        )
                            else:
                                st, ed = clip_window(job["start_sec"], job["end_sec"], eff_total)
                                if mode == "trim" and total_dur > 0 and st == 0 and ed >= round(total_dur, 3):
                                    raise ValueError("裁剪范围覆盖整段视频，未生成副本。请核对实测时长和保留范围。")
                                suffix = "字幕版" if mode == "burn_subtitles" else "裁剪"
                                clip_specs_run.append((st, ed, f"{tspec['title']} · {suffix}"))

                            return _run_video_clips_pipeline_sync(
                                ffmpeg_exe=ffmpeg_exe,
                                src_video_path=src_path,
                                has_audio=has_audio,
                                clip_specs=clip_specs_run,
                                raw_subtitle_text=sub_text_eff or "",
                                require_subtitles=mode == "burn_subtitles",
                                through_eof=job["end_sec"] is None and not job.get("segments"),
                                work_dir=tmp_dir,
                            )

                        raw_clips = await asyncio.wait_for(
                            asyncio.to_thread(_do_video_clip),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        uploaded_segments: list[dict[str, Any]] = []
                        for seg_idx, (seg_title, mp4_bytes, thumb_bytes, seg_dur) in enumerate(raw_clips):
                            v_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/video_clips",
                                filename=f"clip_{seg_idx + 1}.mp4",
                                content_type="video/mp4",
                            )
                            stored_v = await deps.storage.put_bytes(
                                mp4_bytes, object_key=v_key, content_type="video/mp4"
                            )
                            op_uploaded_keys.append(stored_v.object_key)
                            thumb_url = stored_v.public_url
                            thumb_object_key: str | None = None
                            if thumb_bytes:
                                t_key = deps.storage.build_object_key(
                                    category=f"canvas/{deps.canvas_id}/video_clips",
                                    filename=f"clip_{seg_idx + 1}_thumb.png",
                                    content_type="image/png",
                                )
                                stored_t = await deps.storage.put_bytes(
                                    thumb_bytes, object_key=t_key, content_type="image/png"
                                )
                                op_uploaded_keys.append(stored_t.object_key)
                                thumb_url = stored_t.public_url
                                thumb_object_key = stored_t.object_key
                            uploaded_segments.append(
                                {
                                    "title": seg_title,
                                    "stored": stored_v,
                                    "thumbnail_url": thumb_url,
                                    "thumbnail_object_key": thumb_object_key,
                                    "duration": seg_dur,
                                }
                            )

                        staged_media[idx] = {
                            "ok": True,
                            "mode": job["mode"],
                            "save_as_new": job["save_as_new"],
                            "segments": uploaded_segments,
                            "sub_node_id": job["sub_node_id"],
                            "uploaded_keys": op_uploaded_keys,
                        }
                        if uploaded_segments:
                            s0 = uploaded_segments[0]["stored"]
                            s0_payload = {
                                "url": s0.public_url,
                                "object_key": s0.object_key,
                                "last_frame_url": "",
                            }
                            if job.get("inplace_ref"):
                                staged_ref_outputs[str(job["inplace_ref"])] = s0_payload
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = s0_payload
                        for r_i, r_name in enumerate(job["refs"]):
                            if r_i < len(uploaded_segments):
                                si = uploaded_segments[r_i]["stored"]
                                staged_ref_outputs[r_name] = {
                                    "url": si.public_url,
                                    "object_key": si.object_key,
                                    "last_frame_url": "",
                                }

                    elif op_type in ("extract_video_frame", "extend_video"):
                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        which = "last" if op_type == "extend_video" else job["which"]
                        ts_sec = None if op_type == "extend_video" else job["timestamp_sec"]
                        if op_type == "extend_video":
                            job_exact = True
                            job_smart_sharp = False
                        else:
                            job_exact = bool(job.get("exact", False))
                            job_smart_sharp = bool(job.get("smart_sharp", not job_exact))
                        fast_last_url = (
                            tspec.get("last_frame_url") or ""
                            if (
                                which == "last"
                                and ts_sec is None
                                and (op_type == "extend_video" or (not job_exact and not job_smart_sharp))
                            )
                            else ""
                        )

                        sample_info: dict = {}

                        def _do_extract_frame(
                            fast_last_url: str = fast_last_url,
                            tspec: dict[str, Any] = tspec,
                            tmp_dir: Path = tmp_dir,
                            which: str = which,
                            ts_sec: float | None = ts_sec,
                            job_exact: bool = job_exact,
                            job_smart_sharp: bool = job_smart_sharp,
                            sample_info: dict = sample_info,
                        ) -> tuple[bytes, int, int, str]:
                            if fast_last_url:
                                try:
                                    img_bytes, mime = load_studio_media_bytes_sync(
                                        fast_last_url,
                                        storage=deps.storage,
                                        authorized_internal=_is_stage_b_internal_authorized(fast_last_url),
                                        event_loop=stage_b_loop,
                                    )
                                    Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
                                    with Image.open(io.BytesIO(img_bytes)) as im:
                                        w, h = im.width, im.height
                                    norm_mime = mime if mime.startswith("image/") else "image/png"
                                    return img_bytes, w, h, norm_mime
                                except Exception:
                                    pass
                            src_path = load_studio_media_to_path_sync(
                                tspec["url"],
                                tmp_dir,
                                filename_prefix="src_vid",
                                default_ext=".mp4",
                                storage=deps.storage,
                                object_key=tspec.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec["url"], tspec.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            png_bytes, w, h = extract_video_frame_sync(
                                src_path,
                                which=which,
                                timestamp_sec=ts_sec,
                                exact=job_exact,
                                smart_sharp=job_smart_sharp,
                                **({"sample_info": sample_info} if job_exact else {}),
                            )
                            return png_bytes, w, h, "image/png"

                        frame_bytes, fw, fh, fmime = await asyncio.wait_for(
                            asyncio.to_thread(_do_extract_frame),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        ext = ".jpg" if fmime == "image/jpeg" else ".png"
                        f_key = deps.storage.build_object_key(
                            category=f"canvas/{deps.canvas_id}/frames",
                            filename=f"frame_{which}{ext}",
                            content_type=fmime,
                        )
                        stored_f = await deps.storage.put_bytes(frame_bytes, object_key=f_key, content_type=fmime)
                        op_uploaded_keys.append(stored_f.object_key)
                        staged_media[idx] = {
                            "ok": True,
                            "mode": "last_frame" if op_type == "extend_video" else None,
                            "degraded_from_native": bool(job.get("degraded_from_native", False)),
                            "stored": stored_f,
                            "width": fw,
                            "height": fh,
                            "mime_type": fmime,
                            "which": which,
                            "timestamp_sec": ts_sec,
                            "source_identity": job.get("source_identity"),
                            "exact": job_exact,
                            "frame_sample": sample_info,
                            "uploaded_keys": op_uploaded_keys,
                        }
                        frame_ref_b = job.get("frame_ref") if op_type == "extend_video" else job.get("ref")
                        if frame_ref_b:
                            staged_ref_outputs[str(frame_ref_b)] = {
                                "url": stored_f.public_url,
                                "object_key": stored_f.object_key,
                            }

                    elif op_type == "audio_clip":
                        if job["mode"] == "concat":
                            out_fmt = job["output_format"]
                            hydrated_specs = [
                                _hydrate_from_staged_ref(cs) for cs in list(job.get("target_specs") or [])
                            ]

                            def _do_audio_concat(
                                specs_in: list[dict[str, Any]] = hydrated_specs,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt: str = out_fmt,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                in_paths: list[Path] = []
                                for ci, cs in enumerate(specs_in):
                                    c_path = load_studio_media_to_path_sync(
                                        cs["url"],
                                        tmp_dir,
                                        filename_prefix=f"src_cat_{ci}",
                                        default_ext=".wav",
                                        storage=deps.storage,
                                        object_key=cs.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            cs["url"], cs.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    in_paths.append(c_path)
                                return _run_audio_concat_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_paths=in_paths,
                                    gap_sec=float(job.get("gap_sec", 0.3)),
                                    volume_gain_db=float(job.get("volume_gain_db", 0.0)),
                                    normalize_loudness=bool(job.get("normalize_loudness", False)),
                                    output_format=out_fmt,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes, aud_dur = await asyncio.wait_for(
                                asyncio.to_thread(_do_audio_concat),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                            a_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"audio_concat.{out_fmt}",
                                content_type=a_mime,
                            )
                            stored_a = await deps.storage.put_bytes(aud_bytes, object_key=a_key, content_type=a_mime)
                            op_uploaded_keys.append(stored_a.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "concat",
                                "save_as_new": True,
                                "stored": stored_a,
                                "mime_type": a_mime,
                                "duration": round(aud_dur, 2),
                                "target_tokens": list(job.get("target_tokens") or []),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = {
                                    "url": stored_a.public_url,
                                    "object_key": stored_a.object_key,
                                }
                            continue

                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        if job["mode"] == "extract_audio":
                            out_fmt = job["output_format"]

                            def _do_audio_extract_from_video(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt: Literal["mp3", "wav"] = out_fmt,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                in_path = load_studio_media_to_path_sync(
                                    tspec["url"],
                                    tmp_dir,
                                    filename_prefix="src_vid_ea",
                                    default_ext=".mp4",
                                    storage=deps.storage,
                                    object_key=tspec.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        tspec["url"], tspec.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                ed_raw = job.get("end_sec")
                                eff_ed = float(ed_raw) if (ed_raw is not None and float(ed_raw) > 0) else None
                                return _run_extract_audio_from_video_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_path=in_path,
                                    start_sec=float(job.get("start_sec") or 0.0),
                                    eff_end=eff_ed,
                                    volume_gain_db=float(job.get("volume_gain_db") or 0.0),
                                    normalize_loudness=bool(job.get("normalize_loudness", False)),
                                    output_format=out_fmt,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes, aud_dur = await asyncio.wait_for(
                                asyncio.to_thread(_do_audio_extract_from_video),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                            a_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"extracted_audio.{out_fmt}",
                                content_type=a_mime,
                            )
                            stored_a = await deps.storage.put_bytes(aud_bytes, object_key=a_key, content_type=a_mime)
                            op_uploaded_keys.append(stored_a.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "extract_audio",
                                "save_as_new": True,
                                "stored": stored_a,
                                "mime_type": a_mime,
                                "output_format": out_fmt,
                                "duration": round(aud_dur, 2),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = {
                                    "url": stored_a.public_url,
                                    "object_key": stored_a.object_key,
                                }
                            continue

                        if job["mode"] in ("process", "extend_pause"):
                            out_fmt = job["output_format"]

                            def _do_audio_proc(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt: str = out_fmt,
                            ) -> tuple[bytes, float, dict[str, Any]]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                in_path = load_studio_media_to_path_sync(
                                    tspec["url"],
                                    tmp_dir,
                                    filename_prefix="src_aud",
                                    default_ext=".wav",
                                    storage=deps.storage,
                                    object_key=tspec.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        tspec["url"], tspec.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                if job.get("pause"):
                                    from app.services.pause_edit import extend_pause_sync

                                    return extend_pause_sync(in_path, tmp_dir, *job["pause"], tspec.get("output") or {})
                                dur = probe_audio_duration_sync(ffmpeg_exe, in_path)
                                eff_total = dur if dur > 0 else 10.0
                                st, ed = clip_window(job["start_sec"], job["end_sec"], eff_total)
                                data, processed_duration = _run_audio_process_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_path=in_path,
                                    start_sec=st,
                                    eff_end=ed,
                                    through_eof=job["end_sec"] is None,
                                    fade_in_sec=job["fade_in_sec"],
                                    fade_out_sec=job["fade_out_sec"],
                                    volume_gain_db=job["volume_gain_db"],
                                    normalize_loudness=job["normalize_loudness"],
                                    pitch_semitones=float(job.get("pitch_semitones") or 0.0),
                                    speed=float(job.get("speed") or 1.0),
                                    output_format=out_fmt,
                                    work_dir=tmp_dir,
                                )

                                dialogue = edited_dialogue(
                                    tspec.get("output") or {},
                                    start=st,
                                    end=job["end_sec"],
                                    duration=dur,
                                    speed=float(job.get("speed") or 1),
                                    output_duration=processed_duration,
                                )
                                return data, processed_duration, dialogue

                            aud_bytes, aud_dur, dialogue = await asyncio.wait_for(
                                asyncio.to_thread(_do_audio_proc),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            if change := dialogue.get("pause_edit"):
                                job["applied_ops"] = [
                                    f"句中间隙 {change['original_sec']:.3f}s → {change['new_sec']:.3f}s，"
                                    f"增加 {change['delta_sec']:.3f}s（-40 dB，最短 0.18s），"
                                    f"请在 {change['at_sec']:.3f}s 试听接缝"
                                ]
                            a_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                            a_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"audio_clip.{out_fmt}",
                                content_type=a_mime,
                            )
                            stored_a = await deps.storage.put_bytes(aud_bytes, object_key=a_key, content_type=a_mime)
                            op_uploaded_keys.append(stored_a.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "process",
                                "dialogue": dialogue,
                                "pause_version": job.get("pause_version"),
                                "pause_source_url": tspec["url"] if job.get("pause") else None,
                                "save_as_new": job["save_as_new"],
                                "stored": stored_a,
                                "mime_type": a_mime,
                                "duration": round(aud_dur, 2),
                                "applied_ops": list(job.get("applied_ops") or []),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            a_payload = {
                                "output": {
                                    "duration": aud_dur,
                                    "purpose": (tspec.get("output") or {}).get("purpose"),
                                    **dialogue,
                                },
                                "url": stored_a.public_url,
                                "object_key": stored_a.object_key,
                            }
                            if job.get("inplace_ref"):
                                staged_ref_outputs[str(job["inplace_ref"])] = a_payload
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = a_payload
                        else:
                            # `extract_subtitles` (lock-free Stage B delegating to shared 3-tier Ark waterfall!)
                            async def _run_sub_extract_stage_b(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                            ) -> tuple[str, float, float]:
                                from types import SimpleNamespace

                                from app.services.audio_clip import (
                                    extract_subtitles_via_ark_waterfall,
                                )

                                a_out_spec = dict(tspec.get("output") or {})
                                a_cfg_spec = dict(tspec.get("config") or {})

                                def _load_and_probe_aud() -> tuple[Path, float]:
                                    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                    in_path = load_studio_media_to_path_sync(
                                        tspec["url"],
                                        tmp_dir,
                                        filename_prefix="src_aud_sub",
                                        default_ext=".wav",
                                        storage=deps.storage,
                                        object_key=tspec.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            tspec["url"], tspec.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    dur = probe_audio_duration_sync(ffmpeg_exe, in_path)
                                    fallback_d = _safe_float(a_out_spec.get("duration"), 0.0)
                                    if fallback_d > 3600.0:
                                        fallback_d /= 1000.0
                                    eff_d = dur if dur > 0 else max(0.0, fallback_d)
                                    return in_path, eff_d

                                existing_srt_tgt = str(a_out_spec.get("subtitle_srt") or "").strip()
                                existing_srt_src = str(a_out_spec.get("subtitle_source_srt") or "").strip()
                                in_path: Path | None = None
                                if (existing_srt_tgt or existing_srt_src) and not job["dialogue_hint"]:
                                    eff_dur = max(0.0, _safe_float(a_out_spec.get("duration"), 0.0))
                                    if eff_dur > 3600.0:
                                        eff_dur /= 1000.0
                                    if eff_dur <= 0.0:
                                        in_path, eff_dur = await asyncio.to_thread(_load_and_probe_aud)
                                else:
                                    in_path, eff_dur = await asyncio.to_thread(_load_and_probe_aud)

                                node_proxy = SimpleNamespace(
                                    id=str(tspec.get("id") or ""),
                                    title=str(tspec.get("title") or "音频"),
                                    node_type="audio",
                                    output=a_out_spec,
                                    config=a_cfg_spec,
                                )
                                eff_models = job.get("user_models") or deps.models
                                srt_md, _dialogue_txt = await extract_subtitles_via_ark_waterfall(
                                    models=eff_models,
                                    storage=deps.storage,
                                    node=node_proxy,
                                    audio_url=str(tspec.get("url") or ""),
                                    dialogue_hint=job["dialogue_hint"],
                                    probed_duration=eff_dur,
                                    local_fallback_path=in_path,
                                )
                                if not (srt_md or "").strip():
                                    raise ValueError(
                                        "未能从音频识别出人声台词（若为纯器乐或未配置语音识别密钥，"
                                        "可通过 dialogue_hint 传入台词文本生成时间轴 SRT）"
                                    )
                                return srt_md, eff_dur, 0.0

                            srt_text, sub_dur, sub_llm_cost = await asyncio.wait_for(
                                _run_sub_extract_stage_b(),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "extract_subtitles",
                                "srt_text": srt_text,
                                "duration": round(sub_dur, 2),
                                "llm_cost_cny": sub_llm_cost,
                                "uploaded_keys": [],
                            }
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = {"text": srt_text}

                    elif op_type == "image_process":
                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        im_mode = job["mode"]

                        def _do_img_proc(
                            tspec: dict[str, Any] = tspec,
                            im_mode: str = im_mode,
                            job: dict[str, Any] = job,
                        ) -> list[tuple[bytes, int, int, str]]:
                            img_bytes, _ = load_studio_media_bytes_sync(
                                tspec["url"],
                                storage=deps.storage,
                                object_key=tspec.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec["url"], tspec.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            return process_image_studio_sync(
                                img_bytes,
                                mode=im_mode,
                                grid=job["grid"],
                                crop_pct=job["crop_pct"],
                                target_size=job["target_size"],
                                relight_opts=job.get("relight_opts"),
                            )

                        tiles = await asyncio.wait_for(
                            asyncio.to_thread(_do_img_proc),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        uploaded_tiles: list[dict[str, Any]] = []
                        for t_i, (t_bytes, tw, th, tmime) in enumerate(tiles):
                            t_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/image_studio",
                                filename=f"{im_mode}_{t_i + 1}.png",
                                content_type=tmime,
                            )
                            stored_tile = await deps.storage.put_bytes(t_bytes, object_key=t_key, content_type=tmime)
                            op_uploaded_keys.append(stored_tile.object_key)
                            uploaded_tiles.append(
                                {
                                    "stored": stored_tile,
                                    "width": tw,
                                    "height": th,
                                    "mime_type": tmime,
                                }
                            )
                        staged_media[idx] = {
                            "ok": True,
                            "mode": im_mode,
                            "grid": job["grid"],
                            "save_as_new": job["save_as_new"],
                            "tiles": uploaded_tiles,
                            "uploaded_keys": op_uploaded_keys,
                        }
                        if im_mode == "split_grid":
                            tile_refs_b: list[str | None] = list(job.get("tile_refs") or [])
                            for t_i, ut in enumerate(uploaded_tiles):
                                sti = ut["stored"]
                                t_payload = {
                                    "url": sti.public_url,
                                    "object_key": sti.object_key,
                                }
                                staged_ref_outputs[f"__sgtile_{idx}_{t_i}"] = t_payload
                                if t_i < len(tile_refs_b) and tile_refs_b[t_i]:
                                    staged_ref_outputs[str(tile_refs_b[t_i])] = t_payload
                        elif uploaded_tiles:
                            st0 = uploaded_tiles[0]["stored"]
                            st0_payload = {
                                "url": st0.public_url,
                                "object_key": st0.object_key,
                            }
                            if job.get("inplace_ref"):
                                staged_ref_outputs[str(job["inplace_ref"])] = st0_payload
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = st0_payload
                            for r_i, r_name in enumerate(job["refs"]):
                                if r_i < len(uploaded_tiles):
                                    sti = uploaded_tiles[r_i]["stored"]
                                    staged_ref_outputs[r_name] = {
                                        "url": sti.public_url,
                                        "object_key": sti.object_key,
                                    }

                    elif op_type == "export_rough_cut":
                        from app.services.sfx_catalog import resolve_sfx_path
                        from app.services.timeline_spec import (
                            XFADE_TRANSITIONS,
                            apply_timeline_ops,
                            build_initial_timeline_spec,
                            collect_timeline_media_refs,
                            compute_timeline_layout,
                            spec_to_storage_dict,
                        )

                        hydrated_clips = [_hydrate_from_staged_ref(cs) for cs in job["clip_specs"]]
                        hydrated_aud = _hydrate_from_staged_ref(job["aud_spec"]) if job["aud_spec"] else None
                        hydrated_bgm = _hydrate_from_staged_ref(job["bgm_spec"]) if job["bgm_spec"] else None
                        hydrated_per_vo = [
                            (_hydrate_from_staged_ref(vs) if vs else None) for vs in job["per_clip_vo_specs"]
                        ]
                        hydrated_sfx_nodes: dict[str, dict[str, Any]] = {
                            sn_k: _hydrate_from_staged_ref(sn_sp)
                            for sn_k, sn_sp in dict(job.get("sfx_node_specs") or {}).items()
                        }
                        sub_txt_rc = job["sub_text"]
                        if not sub_txt_rc and job["sub_spec"]:
                            hs = _hydrate_from_staged_ref(job["sub_spec"])
                            sub_txt_rc = str(hs.get("text") or "")

                        rc_ratio_hints: list[str] = []
                        rc_dim_hints: list[tuple[int, int]] = []
                        rc_dim_hints_by_nid: dict[str, tuple[int, int]] = {}
                        for h_cs in hydrated_clips:
                            h_out = dict(h_cs.get("output") or {})
                            h_params = dict(((h_cs.get("config") or {}).get("params")) or {})
                            r_h = str(h_out.get("ratio") or h_params.get("ratio") or "").strip()
                            if r_h:
                                rc_ratio_hints.append(r_h)
                            ow_h = _safe_float(h_out.get("width"), 0.0)
                            oh_h = _safe_float(h_out.get("height"), 0.0)
                            if ow_h > 0 and oh_h > 0:
                                dims_hw = (int(round(ow_h)), int(round(oh_h)))
                                rc_dim_hints.append(dims_hw)
                                rc_dim_hints_by_nid[str(h_cs["id"])] = dims_hw

                        def _do_rough_cut(
                            hydrated_clips: list[dict[str, Any]] = hydrated_clips,
                            hydrated_per_vo: list[dict[str, Any] | None] = hydrated_per_vo,
                            hydrated_aud: dict[str, Any] | None = hydrated_aud,
                            hydrated_bgm: dict[str, Any] | None = hydrated_bgm,
                            hydrated_sfx_nodes: dict[str, dict[str, Any]] = hydrated_sfx_nodes,
                            sub_txt_rc: str = sub_txt_rc,
                            tmp_dir: Path = tmp_dir,
                            job: dict[str, Any] = job,
                            rc_ratio_hints: list[str] = rc_ratio_hints,
                            rc_dim_hints: list[tuple[int, int]] = rc_dim_hints,
                            rc_dim_hints_by_nid: dict[str, tuple[int, int]] = rc_dim_hints_by_nid,
                            cancel_token: Any = cancel_token,
                        ) -> tuple[Path, float, int, int, str, dict[str, Any] | None, dict[str, Any]]:
                            ffmpeg_exe_rc = imageio_ffmpeg.get_ffmpeg_exe()
                            c_paths: list[Path] = []
                            clip_infos_b: list[Any] = []
                            for c_i, cs in enumerate(hydrated_clips):
                                is_img_c = cs.get("node_type") == "image"
                                cp = load_studio_media_to_path_sync(
                                    cs["url"],
                                    tmp_dir,
                                    filename_prefix=f"rc_clip_{c_i:02d}",
                                    default_ext=".png" if is_img_c else ".mp4",
                                    storage=deps.storage,
                                    object_key=cs.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        cs["url"], cs.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                c_paths.append(cp)
                                c_info = _vspec_to_media_ref_info(cs)
                                if not is_img_c and c_info.duration_sec is None:
                                    _, p_dur = probe_video_stream_sync(ffmpeg_exe_rc, cp)
                                    if p_dur > 0:
                                        c_info.duration_sec = round(p_dur, 3)
                                clip_infos_b.append(c_info)

                            vo_paths: list[Path | None] = []
                            per_vo_infos_b: list[Any] = []
                            for c_i, vs in enumerate(hydrated_per_vo):
                                if vs and vs.get("url"):
                                    vp = load_studio_media_to_path_sync(
                                        vs["url"],
                                        tmp_dir,
                                        filename_prefix=f"rc_cvo_{c_i:02d}",
                                        default_ext=".wav",
                                        storage=deps.storage,
                                        object_key=vs.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            vs["url"], vs.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    vo_paths.append(vp)
                                    v_info = _vspec_to_media_ref_info(vs)
                                    if v_info.duration_sec is None:
                                        vd = probe_audio_duration_sync(ffmpeg_exe_rc, vp)
                                        if vd > 0:
                                            v_info.duration_sec = round(vd, 3)
                                    per_vo_infos_b.append(v_info)
                                else:
                                    vo_paths.append(None)
                                    per_vo_infos_b.append(None)

                            a_path: Path | None = None
                            aud_info_b: Any = None
                            if hydrated_aud and hydrated_aud.get("url"):
                                a_path = load_studio_media_to_path_sync(
                                    hydrated_aud["url"],
                                    tmp_dir,
                                    filename_prefix="rc_global_vo",
                                    default_ext=".wav",
                                    storage=deps.storage,
                                    object_key=hydrated_aud.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        hydrated_aud["url"], hydrated_aud.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                aud_info_b = _vspec_to_media_ref_info(hydrated_aud)
                                if aud_info_b.duration_sec is None:
                                    ad = probe_audio_duration_sync(ffmpeg_exe_rc, a_path)
                                    if ad > 0:
                                        aud_info_b.duration_sec = round(ad, 3)

                            b_path: Path | None = None
                            bgm_info_b: Any = None
                            if hydrated_bgm and hydrated_bgm.get("url"):
                                b_path = load_studio_media_to_path_sync(
                                    hydrated_bgm["url"],
                                    tmp_dir,
                                    filename_prefix="rc_bgm_node",
                                    default_ext=".mp3",
                                    storage=deps.storage,
                                    object_key=hydrated_bgm.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        hydrated_bgm["url"], hydrated_bgm.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                bgm_info_b = _vspec_to_media_ref_info(hydrated_bgm)
                                if bgm_info_b.duration_sec is None:
                                    bd = probe_audio_duration_sync(ffmpeg_exe_rc, b_path)
                                    if bd > 0:
                                        bgm_info_b.duration_sec = round(bd, 3)
                            elif job["bgm_url"]:
                                b_path = load_studio_media_to_path_sync(
                                    job["bgm_url"],
                                    tmp_dir,
                                    filename_prefix="rc_bgm_url",
                                    default_ext=".mp3",
                                    storage=deps.storage,
                                    authorized_internal=_is_stage_b_internal_authorized(job["bgm_url"]),
                                    event_loop=stage_b_loop,
                                )

                            sfx_node_paths: dict[str, Path] = {}
                            sfx_node_infos: dict[str, Any] = {}
                            for s_i, (sn_id, sn_sp) in enumerate(hydrated_sfx_nodes.items()):
                                if sn_sp.get("url"):
                                    sp_path = load_studio_media_to_path_sync(
                                        sn_sp["url"],
                                        tmp_dir,
                                        filename_prefix=f"rc_sfx_{s_i:02d}",
                                        default_ext=".mp3",
                                        storage=deps.storage,
                                        object_key=sn_sp.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            sn_sp["url"], sn_sp.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    sfx_node_paths[sn_id] = sp_path
                                    sn_info = _vspec_to_media_ref_info(sn_sp)
                                    if sn_info.duration_sec is None:
                                        sd = probe_audio_duration_sync(ffmpeg_exe_rc, sp_path)
                                        if sd > 0:
                                            sn_info.duration_sec = round(sd, 3)
                                    sfx_node_infos[sn_id] = sn_info

                            info_by_key: dict[str, Any] = {
                                **{ci.node_id: ci for ci in clip_infos_b},
                                **{vi.node_id: vi for vi in per_vo_infos_b if vi is not None},
                                **({aud_info_b.node_id: aud_info_b} if aud_info_b is not None else {}),
                                **({bgm_info_b.node_id: bgm_info_b} if bgm_info_b is not None else {}),
                                **sfx_node_infos,
                            }
                            for tok_snap, snap_info in dict(job.get("resolver_snapshot") or {}).items():
                                snap_nid = getattr(snap_info, "node_id", None)
                                if snap_nid and snap_nid in info_by_key:
                                    info_by_key.setdefault(tok_snap, info_by_key[snap_nid])
                                else:
                                    info_by_key.setdefault(tok_snap, snap_info)
                            for sn_id, sn_sp in hydrated_sfx_nodes.items():
                                if sn_sp.get("ref") and sn_id in info_by_key:
                                    info_by_key[str(sn_sp["ref"])] = info_by_key[sn_id]

                            has_explicit_cues_b = job.get("explicit_cues") is not None
                            auto_align_req_b = bool(job.get("auto_align_subtitles", False))
                            is_srt_sub_txt = bool(sub_txt_rc and "-->" in sub_txt_rc)
                            eff_sub_style_b = str(job.get("raw_sub_style") or "").strip() or (
                                _infer_rough_cut_default_sub_style(job["ratio"], rc_ratio_hints, rc_dim_hints)
                            )

                            built_spec = build_initial_timeline_spec(
                                video=clip_infos_b,
                                per_clip_voice=per_vo_infos_b,
                                global_voice=aud_info_b,
                                bgm=bgm_info_b,
                                bgm_volume_db=job["bgm_volume_db"],
                                subtitle_text=(sub_txt_rc if (not has_explicit_cues_b and is_srt_sub_txt) else ""),
                                subtitle_node_id=(str(job["sub_spec"]["id"]) if job["sub_spec"] else None),
                                transition=job["norm_transition"],
                                resolution=job["resolution"],
                                ratio=job["ratio"],
                                clip_audio_mode=job.get("clip_audio_mode", "duck"),
                            )

                            eff_post_ops_b: list[dict[str, Any]] = [
                                dict(op_it) for op_it in list(job.get("post_init_ops") or [])
                            ]
                            if has_explicit_cues_b:
                                for op_it in eff_post_ops_b:
                                    if str(op_it.get("op") or op_it.get("type") or "") == "set_subtitle":
                                        op_it["style_preset"] = eff_sub_style_b
                            elif (sub_txt_rc and not is_srt_sub_txt) or (auto_align_req_b and not is_srt_sub_txt):
                                script_for_align = sub_txt_rc.strip()
                                if not script_for_align and auto_align_req_b:
                                    script_for_align = _extract_script_from_media_spec(hydrated_aud, is_video=False)
                                    if not script_for_align and len(hydrated_per_vo) == 1 and hydrated_per_vo[0]:
                                        script_for_align = _extract_script_from_media_spec(
                                            hydrated_per_vo[0], is_video=False
                                        )
                                    if not script_for_align and len(hydrated_clips) == 1:
                                        script_for_align = _extract_script_from_media_spec(
                                            hydrated_clips[0],
                                            is_video=(hydrated_clips[0].get("node_type") == "video"),
                                        )
                                if script_for_align:
                                    tl_total_dur_b = compute_timeline_layout(built_spec).total_duration_sec
                                    align_media_p: Path | None = a_path
                                    if align_media_p is None and len(vo_paths) == 1:
                                        align_media_p = vo_paths[0]
                                    if (
                                        align_media_p is None
                                        and c_paths
                                        and hydrated_clips[0].get("node_type") == "video"
                                    ):
                                        align_media_p = c_paths[0]
                                    aligned_cues_b = _align_script_cues_sync(
                                        script_for_align,
                                        align_media_p,
                                        tl_total_dur_b,
                                        ffmpeg_exe_rc,
                                    )
                                    if aligned_cues_b:
                                        eff_post_ops_b = [
                                            op_it
                                            for op_it in eff_post_ops_b
                                            if str(op_it.get("op") or op_it.get("type") or "") != "set_subtitle"
                                        ]
                                        eff_post_ops_b.insert(
                                            0,
                                            {
                                                "op": "set_subtitle",
                                                "enabled": True,
                                                "style_preset": eff_sub_style_b,
                                                "cues": aligned_cues_b,
                                                **(
                                                    {"source_node_id": str(job["sub_spec"]["id"])}
                                                    if job.get("sub_spec")
                                                    else {}
                                                ),
                                            },
                                        )
                            elif is_srt_sub_txt:
                                has_sub_op = False
                                for op_it in eff_post_ops_b:
                                    if str(op_it.get("op") or op_it.get("type") or "") == "set_subtitle":
                                        op_it["style_preset"] = eff_sub_style_b
                                        op_it.setdefault("enabled", True)
                                        has_sub_op = True
                                if not has_sub_op:
                                    eff_post_ops_b.insert(
                                        0,
                                        {
                                            "op": "set_subtitle",
                                            "enabled": True,
                                            "style_preset": eff_sub_style_b,
                                        },
                                    )

                            if eff_post_ops_b:
                                post_res = apply_timeline_ops(
                                    built_spec,
                                    eff_post_ops_b,
                                    node_resolver=lambda tok: (
                                        info_by_key.get(str(tok).strip())
                                        or info_by_key.get(str(tok).strip().lstrip("@").strip())
                                    ),
                                    sfx_resolver=_make_sfx_resolver(),
                                )
                                built_spec = post_res.spec
                            built_spec = built_spec.model_copy(update={"revision": 1}, deep=True)
                            built_spec_dict = spec_to_storage_dict(built_spec)

                            has_image_clips = any(cs.get("node_type") == "image" for cs in hydrated_clips)
                            has_any_subtitles = bool(
                                sub_txt_rc
                                or has_explicit_cues_b
                                or auto_align_req_b
                                or (
                                    built_spec.subtitle is not None
                                    and built_spec.subtitle.enabled
                                    and bool(built_spec.subtitle.cues)
                                )
                            )
                            needs_tl_renderer = bool(
                                has_image_clips
                                or has_any_subtitles
                                or eff_post_ops_b
                                or job["norm_transition"] in XFADE_TRANSITIONS
                            )
                            if needs_tl_renderer:
                                from app.services.timeline_renderer import render_timeline_media_sync
                                from app.services.timeline_spec import TimelineBgmSpec

                                media_paths_rc: dict[str, Path] = {}
                                for cs, cp in zip(hydrated_clips, c_paths, strict=True):
                                    media_paths_rc[str(cs["id"])] = cp
                                for vs, vp in zip(hydrated_per_vo, vo_paths, strict=True):
                                    if vs and vp is not None:
                                        media_paths_rc[str(vs["id"])] = vp
                                if hydrated_aud and a_path is not None:
                                    media_paths_rc[str(hydrated_aud["id"])] = a_path
                                render_spec = built_spec
                                if hydrated_bgm and b_path is not None:
                                    media_paths_rc[str(hydrated_bgm["id"])] = b_path
                                elif b_path is not None:
                                    render_spec = built_spec.model_copy(deep=True)
                                    render_spec.bgm = TimelineBgmSpec(
                                        source_type="canvas_node",
                                        node_id="__legacy_bgm_url__",
                                        title="配乐",
                                        volume_db=max(-36.0, min(0.0, float(job["bgm_volume_db"]))),
                                        fade_in_sec=0.0,
                                    )
                                    media_paths_rc["__legacy_bgm_url__"] = b_path
                                media_paths_rc.update(sfx_node_paths)
                                for mref in collect_timeline_media_refs(built_spec):
                                    if mref.sfx_id and mref.key not in media_paths_rc:
                                        sfx_p = resolve_sfx_path(mref.sfx_id)
                                        if sfx_p is None:
                                            raise RuntimeError(f"内置音效文件不存在：{mref.sfx_id}")
                                        media_paths_rc[mref.key] = sfx_p

                                tl_res = render_timeline_media_sync(
                                    spec=render_spec,
                                    media_paths=media_paths_rc,
                                    work_dir=tmp_dir,
                                    quality="final",
                                    cancel_token=cancel_token,
                                    node_dim_hints=rc_dim_hints_by_nid or None,
                                )
                                return (
                                    tl_res.path,
                                    float(tl_res.duration_sec),
                                    int(tl_res.width),
                                    int(tl_res.height),
                                    str(tl_res.ratio),
                                    dict(tl_res.qc or {}),
                                    built_spec_dict,
                                )

                            rough_qc: dict[str, Any] = {}
                            out_b, out_dur, out_w, out_h, out_ratio = render_rough_cut_media_sync(
                                return_path=True,
                                qc=rough_qc,
                                clip_paths=c_paths,
                                audio_path=a_path,
                                bgm_path=b_path,
                                bgm_volume_db=job["bgm_volume_db"],
                                raw_subtitle_text=sub_txt_rc,
                                resolution=job["resolution"],
                                ratio=job["ratio"],
                                transition=job["transition"],
                                work_dir=tmp_dir,
                                clip_audio_mode=job.get("clip_audio_mode", "duck"),
                                clip_voiceover_paths=vo_paths,
                                node_ratio_hints=rc_ratio_hints,
                                node_dim_hints=rc_dim_hints,
                            )
                            return out_b, out_dur, out_w, out_h, out_ratio, rough_qc, built_spec_dict

                        (
                            rc_path,
                            rc_dur,
                            rc_w,
                            rc_h,
                            rc_ratio,
                            rc_qc,
                            rc_spec_dict,
                        ) = await asyncio.wait_for(
                            asyncio.to_thread(_do_rough_cut),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        rc_key = deps.storage.build_object_key(
                            category=f"canvas/{deps.canvas_id}/rough_cuts",
                            filename="rough_cut.mp4",
                            content_type="video/mp4",
                        )
                        stored_rc = await upload_media_file(
                            deps.storage, rc_path, object_key=rc_key, content_type="video/mp4"
                        )
                        op_uploaded_keys.append(stored_rc.object_key)

                        def _spec_stage_c_ref(sp_obj: dict[str, Any] | None) -> tuple[str, tuple[int, int] | None]:
                            if not sp_obj:
                                return "", None
                            sp_id = str(sp_obj.get("id") or "")
                            if not sp_id.startswith("virt_"):
                                return sp_id, None
                            tok_c = str(sp_obj.get("ref") or sp_obj.get("from_stage_b_ref") or "")
                            if tok_c.startswith("__"):
                                tok_c = str(sp_obj.get("ref") or "")
                            op_idx_s = sp_obj.get("source_op_idx")
                            sub_idx_s = int(sp_obj.get("source_sub_idx") or 0)
                            op_ref = (int(op_idx_s), sub_idx_s) if op_idx_s is not None else None
                            return tok_c, op_ref

                        clip_tokens_rc: list[str] = []
                        clip_op_refs_rc: list[tuple[int, int] | None] = []
                        virt_ref_map_rc: dict[str, tuple[str, tuple[int, int] | None]] = {}
                        for cs in hydrated_clips:
                            ct_val, cop_val = _spec_stage_c_ref(cs)
                            clip_tokens_rc.append(ct_val)
                            clip_op_refs_rc.append(cop_val)
                            if str(cs.get("id") or "").startswith("virt_"):
                                virt_ref_map_rc[str(cs["id"])] = (ct_val, cop_val)
                        for vs in hydrated_per_vo:
                            if vs and str(vs.get("id") or "").startswith("virt_"):
                                virt_ref_map_rc[str(vs["id"])] = _spec_stage_c_ref(vs)
                        aud_tok_rc, aud_op_ref_rc = _spec_stage_c_ref(hydrated_aud)
                        if hydrated_aud and str(hydrated_aud.get("id") or "").startswith("virt_"):
                            virt_ref_map_rc[str(hydrated_aud["id"])] = (aud_tok_rc, aud_op_ref_rc)
                        bgm_tok_rc, bgm_op_ref_rc = _spec_stage_c_ref(hydrated_bgm)
                        if hydrated_bgm and str(hydrated_bgm.get("id") or "").startswith("virt_"):
                            virt_ref_map_rc[str(hydrated_bgm["id"])] = (bgm_tok_rc, bgm_op_ref_rc)
                        sub_tok_rc, sub_op_ref_rc = _spec_stage_c_ref(job["sub_spec"])
                        if job["sub_spec"] and str(job["sub_spec"].get("id") or "").startswith("virt_"):
                            virt_ref_map_rc[str(job["sub_spec"]["id"])] = (sub_tok_rc, sub_op_ref_rc)
                        sfx_stage_c_refs: list[tuple[str, tuple[int, int] | None]] = []
                        for sn_id, sn_sp in hydrated_sfx_nodes.items():
                            sn_ref_pair = _spec_stage_c_ref(sn_sp)
                            sfx_stage_c_refs.append(sn_ref_pair)
                            if sn_id.startswith("virt_"):
                                virt_ref_map_rc[sn_id] = sn_ref_pair

                        staged_media[idx] = {
                            "ok": True,
                            "stored": stored_rc,
                            "duration": round(rc_dur, 2),
                            "width": rc_w,
                            "height": rc_h,
                            "ratio": rc_ratio,
                            "resolution": job["resolution"],
                            "qc": rc_qc,
                            "rc_warnings": list(job.get("rc_warnings") or []),
                            "timeline_spec_dict": rc_spec_dict,
                            "virt_ref_map": virt_ref_map_rc,
                            "sfx_stage_c_refs": sfx_stage_c_refs,
                            "clip_ids": [cs["id"] for cs in hydrated_clips if not str(cs["id"]).startswith("virt_")],
                            "clip_tokens": clip_tokens_rc,
                            "clip_op_refs": clip_op_refs_rc,
                            "clip_count": len(hydrated_clips),
                            "first_thumb": str(
                                hydrated_clips[0]["output"].get("thumbnail_url")
                                or (
                                    hydrated_clips[0].get("url")
                                    if hydrated_clips[0].get("node_type") == "image"
                                    else ""
                                )
                                or stored_rc.public_url
                            ),
                            "aud_node_id": aud_tok_rc or None,
                            "aud_op_ref": aud_op_ref_rc,
                            "bgm_node_id": bgm_tok_rc or None,
                            "bgm_op_ref": bgm_op_ref_rc,
                            "sub_node_id": sub_tok_rc or None,
                            "sub_op_ref": sub_op_ref_rc,
                            "uploaded_keys": op_uploaded_keys,
                        }
                        b_ref_key = job.get("stage_b_ref") or job["ref"]
                        if b_ref_key:
                            staged_ref_outputs[str(b_ref_key)] = {
                                "url": stored_rc.public_url,
                                "object_key": stored_rc.object_key,
                                "timeline_spec": copy.deepcopy(rc_spec_dict),
                            }
                            staged_tl_specs[str(b_ref_key)] = copy.deepcopy(rc_spec_dict)
                        if job["ref"] and job["ref"] != b_ref_key:
                            staged_ref_outputs[job["ref"]] = {
                                "url": stored_rc.public_url,
                                "object_key": stored_rc.object_key,
                                "timeline_spec": copy.deepcopy(rc_spec_dict),
                            }
                            staged_tl_specs[job["ref"]] = copy.deepcopy(rc_spec_dict)

                    elif op_type == "video_breakdown":
                        from app.services.video_breakdown import (
                            VideoBreakdownAnalyzeRequest,
                            run_video_breakdown_pipeline_lockfree,
                        )

                        tspec_vb = _hydrate_from_staged_ref(job["target_spec"])

                        async def _do_video_breakdown(
                            tspec_vb: dict[str, Any] = tspec_vb,
                            tmp_dir: Path = tmp_dir,
                            job: dict[str, Any] = job,
                            op_uploaded_keys: list[str] = op_uploaded_keys,
                        ) -> dict[str, Any]:
                            src_path_vb = await asyncio.to_thread(
                                load_studio_media_to_path_sync,
                                tspec_vb["url"],
                                tmp_dir,
                                filename_prefix="src_vb",
                                default_ext=".mp4",
                                storage=deps.storage,
                                object_key=tspec_vb.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec_vb["url"], tspec_vb.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            vout_vb = dict(tspec_vb.get("output") or {})
                            fb_ratio_vb = str(
                                vout_vb.get("ratio")
                                or ((tspec_vb.get("config") or {}).get("params") or {}).get("ratio")
                                or "16:9"
                            )
                            vb_req = VideoBreakdownAnalyzeRequest(
                                max_shots=job["max_shots"],
                                sensitivity=job["sensitivity"],
                                adaptation_hint=job["adaptation_hint"],
                            )
                            with audit_scope(node_id=tspec_vb.get("id")):
                                return await run_video_breakdown_pipeline_lockfree(
                                    canvas_id=deps.canvas_id,
                                    raw_url=str(tspec_vb["url"] or ""),
                                    vout=vout_vb,
                                    fallback_ratio=fb_ratio_vb,
                                    src_video_path=src_path_vb,
                                    src_mime_type=_infer_video_mime_type(
                                        tspec_vb.get("mime_type"),
                                        str(tspec_vb.get("url") or ""),
                                        src_path_vb,
                                    ),
                                    src_video_bytes=None,
                                    payload=vb_req,
                                    models=deps.models,
                                    store=deps.storage,
                                    work_dir=tmp_dir,
                                    uploaded_keys_out=op_uploaded_keys,
                                    total_budget_sec=STAGE_B_OP_TIMEOUT_SEC - 6.0,
                                )

                        vb_res = await asyncio.wait_for(
                            _do_video_breakdown(),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        staged_media[idx] = {
                            "ok": True,
                            **vb_res,
                            "uploaded_keys": op_uploaded_keys,
                        }

                    elif op_type == "edit_timeline":
                        from app.services.media_anchors import get_media_anchors_for_path
                        from app.services.sfx_catalog import resolve_sfx_path
                        from app.services.timeline_spec import (
                            TimelineOpsResult,
                            apply_timeline_ops,
                            bump_revision,
                            clamp_to_media,
                            collect_timeline_media_refs,
                            map_source_anchors_to_timeline,
                            normalize_timeline_spec,
                            spec_to_storage_dict,
                        )

                        hydrated_media_tl: dict[str, dict[str, Any]] = {
                            m_nid: _hydrate_from_staged_ref(m_sp) for m_nid, m_sp in dict(job["media_vspecs"]).items()
                        }
                        resolver_map_b = dict(job["resolver_snapshot"])
                        for m_nid, m_sp in hydrated_media_tl.items():
                            resolver_map_b[m_nid] = _vspec_to_media_ref_info(m_sp)
                            if m_sp.get("ref"):
                                resolver_map_b[str(m_sp["ref"])] = resolver_map_b[m_nid]

                        base_spec_b = job["base_spec"]
                        in_tl_ref = job.get("target_from_stage_b_tl_ref")
                        if in_tl_ref:
                            upstream_tl_dict = staged_tl_specs.get(in_tl_ref)
                            if upstream_tl_dict is None and in_tl_ref in staged_ref_outputs:
                                upstream_tl_dict = staged_ref_outputs[in_tl_ref].get("timeline_spec")
                            if not isinstance(upstream_tl_dict, dict):
                                raise RuntimeError("前置时间轴操作未成功完成，无法继续后续时间轴编辑")
                            base_spec_b, _ = normalize_timeline_spec(upstream_tl_dict)

                        def _b_node_resolver(
                            ref_tok: str,
                            _rmap: dict[str, Any] = resolver_map_b,
                        ) -> Any:
                            tok_s = str(ref_tok or "").strip()
                            return _rmap.get(tok_s) or _rmap.get(tok_s.lstrip("@").strip())

                        media_paths_tl: dict[str, Path] = {}
                        dim_hints_tl: dict[str, tuple[int, int]] = {}
                        for m_nid, m_sp in hydrated_media_tl.items():
                            m_out = dict(m_sp.get("output") or {})
                            mw = _safe_float(m_out.get("width"), 0.0)
                            mh = _safe_float(m_out.get("height"), 0.0)
                            if mw > 0 and mh > 0:
                                dim_hints_tl[m_nid] = (int(round(mw)), int(round(mh)))

                        if job["needs_anchors"] or job["render"]:

                            def _load_tl_media_sync(
                                hydrated_media_tl: dict[str, dict[str, Any]] = hydrated_media_tl,
                                tmp_dir: Path = tmp_dir,
                            ) -> dict[str, Path]:
                                loaded: dict[str, Path] = {}
                                for m_i, (m_nid, m_sp) in enumerate(hydrated_media_tl.items()):
                                    m_ntype = m_sp.get("node_type")
                                    if m_ntype not in ("video", "audio", "image") or not m_sp.get("url"):
                                        continue
                                    ext = ".mp4" if m_ntype == "video" else (".png" if m_ntype == "image" else ".mp3")
                                    p_local = load_studio_media_to_path_sync(
                                        m_sp["url"],
                                        tmp_dir,
                                        filename_prefix=f"tl_media_{m_i:02d}",
                                        default_ext=ext,
                                        storage=deps.storage,
                                        object_key=m_sp.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            m_sp["url"], m_sp.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    loaded[m_nid] = p_local
                                return loaded

                            node_paths_loaded = await asyncio.wait_for(
                                asyncio.to_thread(_load_tl_media_sync),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            media_paths_tl.update(node_paths_loaded)
                            for orig_k, sim_k in dict(job.get("resolved_nid_remap") or {}).items():
                                if sim_k in media_paths_tl:
                                    media_paths_tl[orig_k] = media_paths_tl[sim_k]

                        anchors_by_key_tl: dict[str, dict[str, Any]] = {}
                        if job["needs_anchors"]:
                            for m_nid, p_loc in list(media_paths_tl.items()):
                                m_sp = hydrated_media_tl.get(m_nid)
                                if m_sp is None or m_sp.get("node_type") not in ("video", "audio"):
                                    continue
                                kind_a: Literal["video", "audio"] = (
                                    "video" if m_sp.get("node_type") == "video" else "audio"
                                )
                                cache_src = str(m_sp.get("object_key") or m_sp.get("url") or m_nid)
                                try:
                                    anc = await get_media_anchors_for_path(p_loc, kind=kind_a, cache_key_src=cache_src)
                                    anchors_by_key_tl[m_nid] = anc
                                except Exception:
                                    pass
                            for orig_k, sim_k in dict(job.get("resolved_nid_remap") or {}).items():
                                if sim_k in anchors_by_key_tl:
                                    anchors_by_key_tl[orig_k] = anchors_by_key_tl[sim_k]
                            from app.services.sfx_catalog import resolve_sfx
                            from app.services.timeline_spec import normalize_sfx_uri

                            builtin_sfx_for_anc: set[str] = set()
                            for mref_a in collect_timeline_media_refs(base_spec_b):
                                if mref_a.sfx_id:
                                    builtin_sfx_for_anc.add(mref_a.sfx_id)
                            for op_a in job["tl_ops_list"]:
                                raw_sfx_a = str(op_a.get("sfx_id") or "").strip()
                                if raw_sfx_a:
                                    sfx_ent = resolve_sfx(raw_sfx_a)
                                    norm_u = sfx_ent.uri if sfx_ent is not None else normalize_sfx_uri(raw_sfx_a)
                                    if norm_u:
                                        builtin_sfx_for_anc.add(norm_u)
                            for sfx_uri_a in sorted(builtin_sfx_for_anc):
                                if sfx_uri_a in anchors_by_key_tl:
                                    continue
                                sfx_p_a = resolve_sfx_path(sfx_uri_a)
                                if sfx_p_a is not None:
                                    try:
                                        anchors_by_key_tl[sfx_uri_a] = await get_media_anchors_for_path(
                                            sfx_p_a, kind="audio", cache_key_src=sfx_uri_a
                                        )
                                    except Exception:
                                        pass

                        if job["tl_ops_list"]:
                            ops_res_b = apply_timeline_ops(
                                base_spec_b,
                                job["tl_ops_list"],
                                node_resolver=_b_node_resolver,
                                sfx_resolver=_make_sfx_resolver(),
                                anchor_provider=(
                                    (lambda cur_s, _anc=anchors_by_key_tl: map_source_anchors_to_timeline(cur_s, _anc))
                                    if job["needs_anchors"]
                                    else None
                                ),
                            )
                        else:
                            ops_res_b = TimelineOpsResult(
                                spec=base_spec_b.model_copy(deep=True),
                                change_summary=["保持当前时间轴草稿并执行渲染"],
                                warnings=[],
                            )

                        eff_spec_b = ops_res_b.spec
                        all_tl_warns = [*job["norm_warnings"], *ops_res_b.warnings]

                        if job["render"]:
                            from app.services.timeline_renderer import render_timeline_media_sync

                            for mref in collect_timeline_media_refs(eff_spec_b):
                                if mref.sfx_id and mref.key not in media_paths_tl:
                                    sfx_p = resolve_sfx_path(mref.sfx_id)
                                    if sfx_p is None:
                                        raise RuntimeError(f"内置音效文件不存在：{mref.sfx_id}")
                                    media_paths_tl[mref.key] = sfx_p

                            eff_spec_b, clamp_warns = clamp_to_media(eff_spec_b, resolver_map_b)
                            all_tl_warns.extend(clamp_warns)

                            def _do_render_timeline(
                                eff_spec_b: Any = eff_spec_b,
                                media_paths_tl: dict[str, Path] = media_paths_tl,
                                tmp_dir: Path = tmp_dir,
                                quality_val: Literal["final", "proxy"] = job["quality"],
                                cancel_token: Any = cancel_token,
                                dim_hints_tl: dict[str, tuple[int, int]] = dim_hints_tl,
                            ) -> tuple[Path, Any]:
                                r_res = render_timeline_media_sync(
                                    spec=eff_spec_b,
                                    media_paths=media_paths_tl,
                                    work_dir=tmp_dir,
                                    quality=quality_val,
                                    cancel_token=cancel_token,
                                    node_dim_hints=dim_hints_tl or None,
                                )
                                return r_res.path, r_res

                            tl_mp4_path, tl_render_res = await asyncio.wait_for(
                                asyncio.to_thread(_do_render_timeline),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            tl_cat = (
                                f"previews/canvas/{deps.canvas_id}/timeline"
                                if job["quality"] == "proxy"
                                else f"canvas/{deps.canvas_id}/rough_cuts"
                            )
                            tl_obj_key = deps.storage.build_object_key(
                                category=tl_cat,
                                filename="timeline_render.mp4",
                                content_type="video/mp4",
                            )
                            stored_tl = await upload_media_file(
                                deps.storage, tl_mp4_path, object_key=tl_obj_key, content_type="video/mp4"
                            )
                            op_uploaded_keys.append(stored_tl.object_key)
                            first_v_nid = eff_spec_b.video_clips[0].node_id
                            first_v_sp = hydrated_media_tl.get(first_v_nid) or {}
                            first_thumb_tl = str(
                                (first_v_sp.get("output") or {}).get("thumbnail_url")
                                or (first_v_sp.get("url") if first_v_sp.get("node_type") == "image" else "")
                                or stored_tl.public_url
                            )
                            staged_media[idx] = {
                                "ok": True,
                                "rendered": True,
                                "quality": job["quality"],
                                "stored": stored_tl,
                                "duration": round(float(tl_render_res.duration_sec), 2),
                                "width": int(tl_render_res.width),
                                "height": int(tl_render_res.height),
                                "ratio": str(tl_render_res.ratio),
                                "qc": dict(tl_render_res.qc or {}),
                                "first_thumb": first_thumb_tl,
                                "spec": eff_spec_b,
                                "base_revision": int(base_spec_b.revision),
                                "expected_revision": job["expected_revision"],
                                "target_op_ref": job["target_op_ref"],
                                "change_summary": list(ops_res_b.change_summary),
                                "warnings": list(dict.fromkeys(all_tl_warns)),
                                "virt_ref_map": job["virt_ref_map"],
                                "resolved_nid_remap": job.get("resolved_nid_remap") or {},
                                "uploaded_keys": op_uploaded_keys,
                            }
                            out_tl_ref = job.get("out_stage_b_tl_ref")
                            bumped_for_ref_dict: dict[str, Any] | None = None
                            if out_tl_ref or job.get("out_stage_b_ref"):
                                bumped_for_ref = bump_revision(
                                    eff_spec_b.model_copy(update={"revision": int(base_spec_b.revision)}, deep=True)
                                )
                                bumped_for_ref_dict = spec_to_storage_dict(bumped_for_ref)
                            if out_tl_ref and bumped_for_ref_dict is not None:
                                staged_tl_specs[str(out_tl_ref)] = bumped_for_ref_dict
                            out_b_ref = job.get("out_stage_b_ref")
                            if out_b_ref and job["quality"] == "final" and bumped_for_ref_dict is not None:
                                staged_ref_outputs[str(out_b_ref)] = {
                                    "url": stored_tl.public_url,
                                    "object_key": stored_tl.object_key,
                                    "timeline_spec": copy.deepcopy(bumped_for_ref_dict),
                                }
                        else:
                            staged_media[idx] = {
                                "ok": True,
                                "rendered": False,
                                "spec": eff_spec_b,
                                "base_revision": int(base_spec_b.revision),
                                "expected_revision": job["expected_revision"],
                                "target_op_ref": job["target_op_ref"],
                                "change_summary": list(ops_res_b.change_summary),
                                "warnings": list(dict.fromkeys(all_tl_warns)),
                                "virt_ref_map": job["virt_ref_map"],
                                "resolved_nid_remap": job.get("resolved_nid_remap") or {},
                                "uploaded_keys": [],
                            }
                            out_tl_ref = job.get("out_stage_b_tl_ref")
                            if out_tl_ref:
                                bumped_for_ref = bump_revision(
                                    eff_spec_b.model_copy(update={"revision": int(base_spec_b.revision)}, deep=True)
                                )
                                staged_tl_specs[str(out_tl_ref)] = spec_to_storage_dict(bumped_for_ref)
                finally:
                    # Kill & reap any timed-out child `ffmpeg` processes BEFORE `TemporaryDirectory` cleanup!
                    if cancel_token.has_active_procs():
                        try:
                            await asyncio.shield(asyncio.to_thread(cancel_token.cancel_and_kill_all, 3.0))
                        except BaseException:
                            cancel_token.cancel_and_kill_all(0.2)
                    else:
                        cancel_token.cancel_and_kill_all(0.2)

        except asyncio.CancelledError:
            cancel_token.cancel_and_kill_all(0.2)
            raise
        except (TimeoutError, subprocess.TimeoutExpired):
            await _cleanup_uploaded_keys(deps, op_uploaded_keys)
            op_uploaded_keys.clear()
            staged_media[idx] = {
                "ok": False,
                "error": f"媒体后期运算超时（>{int(STAGE_B_OP_TIMEOUT_SEC)}s），请缩小片段或分辨率后重试",
            }
        except Exception as exc:
            await _cleanup_uploaded_keys(deps, op_uploaded_keys)
            op_uploaded_keys.clear()
            staged_media[idx] = {"ok": False, "error": str(exc)}
        finally:
            # This includes early continues and partially uploaded, interrupted jobs.
            # prepare_media owns batch-wide cleanup until the caller gets this list.
            all_uploaded_keys.extend(op_uploaded_keys)
            reset_subprocess_cancel_token(ctx_tok)

    return staged_media, all_uploaded_keys
