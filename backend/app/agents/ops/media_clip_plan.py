"""Plan transformations and their input references in batch order."""

from __future__ import annotations

import math
import re
from typing import Any, Literal

from app.agents.execution_scope import current_scope
from app.agents.ops.batch_rules import (
    _coerce_timeline_bool,
    _extract_audio_purpose_from_spec,
    _normalize_extend_direction,
    _parse_extract_audio_time_range,
    _resolve_split_grid_refs,
)
from app.agents.ops.media_graph import MediaPlan, clone_spec
from app.agents.ops.ops_catalog import VALID_IMAGE_PROCESS_MODES
from app.agents.ops.serializers import _check_node_writable
from app.core.canvas_values import _as_str_list, _safe_float, _safe_int
from app.core.media_versions import effective_version
from app.core.model_catalog import normalize_node_model_spec


def trim_bounds(op: dict[str, Any]) -> tuple[float, float | None]:
    """Trim takes a real interval. Unknown spellings must not result in a full-length copy."""

    def seconds(key: str, default: float | None) -> float | None:
        value = op.get(key)
        if value is None:
            return default
        num = _safe_float(value, -1.0)
        if isinstance(value, bool) or not math.isfinite(num) or num < 0:
            raise ValueError(f"{key} 必须为非负秒数")
        return num

    if any(
        k in op
        for k in (
            "start",
            "end",
            "from",
            "to",
            "from_sec",
            "to_sec",
            "duration_sec",
            "in_sec",
            "out_sec",
            "duration",
            "end_time",
            "start_time",
            "trim_start",
            "trim_end",
            "segments",
        )
    ):
        raise ValueError("裁剪仅接受 start_sec 和 end_sec，表示保留的起止时间")
    start = seconds("start_sec", 0.0) or 0.0
    end = seconds("end_sec", None)
    if (not start and end is None) or (end is not None and end <= start):
        raise ValueError("裁剪需用 start_sec 和 end_sec 指明保留范围，终点须晚于起点")
    return start, end


def frame_position(
    op: dict[str, Any],
) -> tuple[Literal["timestamp", "first", "last", "before"], float | None, bool, bool]:
    raw = op.get("timestamp_sec")
    if "which" in op and (not isinstance(op["which"], str) or not op["which"].strip()):
        raise ValueError("取帧位置无效，请指定 first、last、timestamp 或 before。")
    which = str(op.get("which") or ("timestamp" if raw is not None else "last")).strip().lower()
    if any(key in op for key in ("time", "time_sec", "timestamp", "at_sec", "frame_index", "frame_sec")):
        raise ValueError("请仅用 timestamp_sec 指定取帧时间（秒）。")
    if which not in ("first", "last", "timestamp", "before") or (which in ("timestamp", "before")) != (raw is not None):
        raise ValueError("取帧位置冲突或缺失，请使用 first、last 或 timestamp / before 配合 timestamp_sec。")
    if raw is not None:
        if isinstance(raw, bool) or not isinstance(raw, (float, int, str)):
            raise ValueError("指定时间必须是非负秒数。")
        try:
            ts = float(raw)
        except (ValueError, OverflowError) as exc:
            raise ValueError("指定时间必须是非负秒数。") from exc
        if not math.isfinite(ts) or ts < 0:
            raise ValueError("指定时间必须是非负秒数。")
    else:
        ts = None
    if ts is None and "which" not in op and ("timestamp_sec" in op or _coerce_timeline_bool(op.get("exact"))):
        raise ValueError("请明确指定首帧、尾帧或精确时间，不能默认取尾帧。")
    if which == "before" and (ts is None or ts == 0):
        raise ValueError("事件前一帧需要大于零的事件时间。")
    if which == "before" and not _coerce_timeline_bool(op.get("exact"), default=True):
        raise ValueError("事件前一帧必须精确取帧，不能指定 exact=false。")
    exact = which == "before" or _coerce_timeline_bool(op.get("exact"), default=ts is not None)
    return which, ts, exact, not exact and _coerce_timeline_bool(op.get("smart_sharp"), default=True)


async def plan_video(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    from app.services.video_clip import (
        is_svg_video_output,
    )

    deps = plan.deps
    if op_name == "video_clip":
        tspec = plan.resolve(str(raw_op.get("target") or ""))
        if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
            plan.results[idx] = {"ok": False, "error": "未找到目标视频节点"}
            return
        mode = str(raw_op.get("mode") or "trim").strip().lower()
        if mode not in ("trim", "split", "burn_subtitles", "extract_audio"):
            plan.results[idx] = {"ok": False, "error": f"不支持的 video_clip 模式: {mode}"}
            return
        scope = current_scope(deps)
        save_as_new = (
            mode in ("split", "extract_audio") or scope.preserve_source or bool(raw_op.get("save_as_new", False))
        )
        if not save_as_new and tspec["orm_node"] is not None:
            w_err = await _check_node_writable(tspec["orm_node"], deps)
            if w_err:
                plan.results[idx] = {"ok": False, "error": w_err, "refused": True}
                return
        if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(tspec["output"]):
            plan.results[idx] = {"ok": False, "error": "目标视频节点尚未生成真实视频文件"}
            return
        auth_err = await plan.authorize(tspec)
        if auth_err:
            plan.results[idx] = {"ok": False, "error": auth_err, "refused": True}
            return

        sub_text = str(raw_op.get("subtitle_srt") or "").strip()
        sub_nid: str | None = None
        sub_stage_b_ref: str | None = None
        sub_tok = str(raw_op.get("subtitle_target") or raw_op.get("subtitle_node_id") or "").strip()
        if sub_tok and not sub_text:
            sspec = plan.resolve(sub_tok)
            if sspec is None or sspec["is_group"]:
                plan.results[idx] = {"ok": False, "error": f"未找到字幕节点 ({sub_tok})"}
                return
            sub_text = sspec["text"] or sspec["transcript"] or sspec["prompt"]
            sub_stage_b_ref = sspec.get("from_stage_b_ref")
            sub_nid = sspec["id"] if not str(sspec["id"]).startswith("virt_") else None
        if mode == "burn_subtitles" and not sub_text.strip() and not sub_stage_b_ref:
            plan.results[idx] = {"ok": False, "error": "burn_subtitles 需要提供字幕节点或 subtitle_srt"}
            return

        vc_out_fmt_raw = str(raw_op.get("output_format") or "wav").strip().lower()
        vc_out_fmt: Literal["mp3", "wav"] = "mp3" if vc_out_fmt_raw == "mp3" else "wav"
        vc_vol_gain = max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0)))
        vc_norm_loud = bool(raw_op.get("normalize_loudness", False))

        if mode == "extract_audio":
            vc_start_sec, vc_end_sec, vc_range_err = _parse_extract_audio_time_range(raw_op)
            if vc_range_err:
                plan.results[idx] = {"ok": False, "error": vc_range_err}
                return
        elif mode == "trim":
            try:
                vc_start_sec, vc_end_sec = trim_bounds(raw_op)
            except ValueError as exc:
                plan.results[idx] = {"ok": False, "error": str(exc)}
                return
        else:
            vc_start_sec = max(0.0, _safe_float(raw_op.get("start_sec"), 0.0))
            vc_end_sec = _safe_float(raw_op.get("end_sec"), -1.0) if raw_op.get("end_sec") is not None else None

        job_tspec = clone_spec(tspec)
        ref_vc_a = str(raw_op.get("ref") or "").strip() or None
        refs_vc_a = _as_str_list(raw_op.get("refs"))
        inplace_ref_vc = f"__inplace_{idx}" if not save_as_new else None
        plan.jobs[idx] = {
            "op": "video_clip",
            "mode": mode,
            "save_as_new": save_as_new,
            "inplace_ref": inplace_ref_vc,
            "target_spec": job_tspec,
            "start_sec": vc_start_sec,
            "end_sec": vc_end_sec,
            "split_count": max(2, min(8, _safe_int(raw_op.get("split_count"), 3))),
            "segments": raw_op.get("segments") if isinstance(raw_op.get("segments"), list) else None,
            "sub_text": sub_text,
            "sub_stage_b_ref": sub_stage_b_ref,
            "sub_node_id": sub_nid,
            "volume_gain_db": vc_vol_gain,
            "normalize_loudness": vc_norm_loud,
            "output_format": vc_out_fmt,
            "ref": ref_vc_a,
            "refs": refs_vc_a,
        }
        if not save_as_new and inplace_ref_vc:
            upd_inp = clone_spec(tspec)
            upd_inp["from_stage_b_ref"] = inplace_ref_vc
            upd_inp["url"] = ""
            upd_inp["object_key"] = None
            upd_inp["last_frame_url"] = ""
            upd_inp["output"].pop("last_frame_url", None)
            plan.nodes[upd_inp["id"]] = upd_inp
            if ref_vc_a:
                plan.aliases.bind_ref(ref_vc_a, str(upd_inp["id"]))
        else:
            seg_primary_refs: list[str | None] = list(refs_vc_a) if refs_vc_a else ([ref_vc_a] if ref_vc_a else [])
            seg0_vspec: dict[str, Any] | None = None
            is_vc_extract_aud = mode == "extract_audio"
            virt_ntype = "audio" if is_vc_extract_aud else "video"
            virt_mime = ("audio/mpeg" if vc_out_fmt == "mp3" else "audio/wav") if is_vc_extract_aud else "video/mp4"
            virt_title = (
                str(raw_op.get("title") or "").strip()[:200] or f"{tspec['title']} · 提取音轨"
                if is_vc_extract_aud
                else tspec["title"]
            )
            for seg_i, r_tok in enumerate(seg_primary_refs):
                if r_tok:
                    v_seg = {
                        "id": f"virt_{idx}_{r_tok}",
                        "ref": r_tok,
                        "from_stage_b_ref": r_tok,
                        "source_op_idx": idx,
                        "source_sub_idx": seg_i,
                        "node_type": virt_ntype,
                        "status": "done",
                        "title": virt_title,
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": virt_mime,
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": ({"params": {"purpose": "voice"}} if is_vc_extract_aud else {}),
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    plan.register(v_seg, ref=r_tok)
                    if seg_i == 0:
                        seg0_vspec = v_seg
            if ref_vc_a and seg0_vspec is not None and ref_vc_a != seg0_vspec.get("ref"):
                plan.aliases.bind_ref(ref_vc_a, str(seg0_vspec["id"]))

    elif op_name == "extract_video_frame":
        tspec = plan.resolve(str(raw_op.get("target") or ""))
        if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
            plan.results[idx] = {"ok": False, "error": "未找到目标视频节点"}
            return
        if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(tspec["output"]):
            plan.results[idx] = {"ok": False, "error": "目标视频节点尚未生成真实视频文件"}
            return
        try:
            which, ts_sec, exact, smart_sharp = frame_position(raw_op)
            scope = current_scope(deps)
            active = effective_version(tspec["output"], getattr(tspec.get("orm_node"), "version", 1))
            if active is None:
                raise ValueError("源视频的版本标记和历史冲突，请先核对。")
            if scope.frame_only:
                if len(scope.focused) == 1 and tspec["id"] not in scope.focused:
                    raise ValueError("取帧对象不是当前指定的视频，请核对来源。")
                match = re.search(
                    r"(?:在|第|于|取|截|抽|^|[，。 ])\s*(\d+(?:\.\d+)?)\s*(?:秒|s\b)(?!钟?的?(?:视频|短片|原片|素材))",
                    scope.text,
                )
                first = bool(re.search(r"首帧|第一帧", scope.text))
                last = bool(re.search(r"尾帧|最后一帧", scope.text))
                if not match and first != last:
                    required = "first" if first else "last"
                    if which != required:
                        raise ValueError("取帧参数与指定的首帧或尾帧不符。")
                if match and (ts_sec is None or abs(ts_sec - float(match[1])) > 0.0005):
                    raise ValueError("指定时间必须用 timestamp_sec 按秒精确取帧，不可退回首尾帧。")
                if match and which == "before" and not re.search(r"前一帧|之前|前取|前的|门前", scope.text):
                    raise ValueError("指定时刻的画面请用 which=timestamp，不能改取前一帧。")
                if "前一帧" in scope.text and which != "before":
                    raise ValueError("事件前一帧请用 which=before 和事件的 timestamp_sec，不要按标称帧率换算。")
                if which == "last" and re.search(r"之前|前一帧|前取|前的|关门前|开门", scope.text):
                    raise ValueError("用户要的是事件前画面，请核对事件时间后按 timestamp_sec 取帧。")
                if which == "timestamp" or ((first or last) and not re.search("附近|清晰", scope.text)):
                    exact, smart_sharp = True, False
                requested_version = re.search(r"(?<![a-z0-9])v(\d+)(?![a-z0-9.])|第\s*(\d+)\s*版", scope.text, re.I)
                if requested_version and int(requested_version[1] or requested_version[2]) != active:
                    raise ValueError("当前生效版本与用户指定版本不同，请先核对，不能自动切换母本。")
        except ValueError as exc:
            plan.results[idx] = {"ok": False, "refused": True, "error": str(exc)}
            return
        auth_err = await plan.authorize(
            tspec,
            check_last_frame=(which == "last" and ts_sec is None and not exact and not smart_sharp),
        )
        if auth_err:
            plan.results[idx] = {"ok": False, "error": auth_err, "refused": True}
            return
        ref = str(raw_op.get("ref") or "").strip() or None
        plan.jobs[idx] = {
            "op": "extract_video_frame",
            "target_spec": clone_spec(tspec),
            "source_identity": None
            if tspec.get("from_stage_b_ref")
            else (
                tspec["id"],
                active,
                tspec["output"].get("active_version_id"),
                tspec["url"],
                tspec["object_key"],
            ),
            "which": which,
            "timestamp_sec": ts_sec,
            "exact": exact,
            "smart_sharp": smart_sharp,
            "ref": ref,
        }
        if ref:
            v_frm = {
                "id": f"virt_{idx}_{ref}",
                "ref": ref,
                "from_stage_b_ref": ref,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": "image",
                "status": "done",
                "title": str(raw_op.get("title") or f"{tspec['title']} · 帧"),
                "is_group": False,
                "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                "position_y": _safe_float(tspec.get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": "image/png",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": {},
                "config": {},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_frm, ref=ref)

    elif op_name == "extend_video":
        ev_mode = str(raw_op.get("mode") or "last_frame").strip().lower()
        if ev_mode not in ("native", "last_frame"):
            plan.results[idx] = {
                "ok": False,
                "error": f"不支持的 extend_video 模式: {ev_mode}（可选 native | last_frame）",
            }
            return
        ev_direction = _normalize_extend_direction(raw_op.get("direction"))

        tspec = plan.resolve(str(raw_op.get("target") or ""))
        if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
            plan.results[idx] = {"ok": False, "error": "未找到目标视频节点"}
            return
        if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(tspec["output"]):
            plan.results[idx] = {
                "ok": False,
                "error": "目标视频节点尚未生成真实视频文件（若仍在生成中请先调用 await_generations()）",
            }
            return
        ev_degraded_from_native = False
        if ev_mode == "native":
            _m_set_eva = getattr(getattr(deps, "models", None), "settings", None)
            _ark_ok_eva = (
                True
                if (deps.allow_sandbox or _m_set_eva is None)
                else bool(getattr(_m_set_eva, "volcengine_ark_api_key", ""))
            )
            _ds_key_ok_eva = (
                True
                if (deps.allow_sandbox or _m_set_eva is None)
                else bool(getattr(_m_set_eva, "dashscope_api_key", ""))
            )
            _raw_ev_ma = raw_op.get("model") or ((tspec.get("config") or {}).get("model"))
            _norm_ev_ma, _ = normalize_node_model_spec("video", _raw_ev_ma)
            _is_wan30_ev = bool(_norm_ev_ma and "wan3.0-video" in _norm_ev_ma.lower())
            if not _ark_ok_eva and not (_ds_key_ok_eva and (_is_wan30_ev or not _raw_ev_ma)):
                ev_mode = "last_frame"
                ev_degraded_from_native = True
        auth_err = await plan.authorize(tspec, check_last_frame=(ev_mode == "last_frame"))
        if auth_err:
            plan.results[idx] = {"ok": False, "error": auth_err, "refused": True}
            return
        ref_ev = str(raw_op.get("ref") or "").strip() or None
        frame_ref_ev = str(raw_op.get("frame_ref") or "").strip() or None
        if ev_mode == "native":
            # Skip Stage B FFmpeg last-frame extraction; Stage C wires `video_ref` directly!
            plan.results[idx] = {
                "ok": True,
                "mode": "native",
                "direction": ev_direction,
            }
            if ref_ev:
                dir_x_delta = -420.0 if ev_direction == "backward" else 420.0
                dir_lbl = "向前延长" if ev_direction == "backward" else "向后延长"
                v_ev_vid = {
                    "id": f"virt_{idx}_{ref_ev}",
                    "ref": ref_ev,
                    "from_stage_b_ref": None,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "video",
                    "status": "idle",
                    "title": str(raw_op.get("title") or f"{tspec['title']} · {dir_lbl}"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + dir_x_delta,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "video/mp4",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": str(raw_op.get("prompt") or ""),
                    "output": {},
                    "config": {
                        "params": {
                            "video_mode": "extend",
                            "omni_reference_task_type": "extend",
                            "output_format": "mp4",
                            "ratio": "adaptive",
                        }
                    },
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                plan.register(v_ev_vid, ref=ref_ev)
            return

        plan.jobs[idx] = {
            "op": "extend_video",
            "mode": "last_frame",
            "degraded_from_native": ev_degraded_from_native,
            "target_spec": clone_spec(tspec),
            "ref": ref_ev,
            "frame_ref": frame_ref_ev,
        }
        if frame_ref_ev:
            v_ev_frm = {
                "id": f"virt_{idx}_{frame_ref_ev}",
                "ref": frame_ref_ev,
                "from_stage_b_ref": frame_ref_ev,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": "image",
                "status": "done",
                "title": str(raw_op.get("frame_title") or f"{tspec['title']} · 尾帧"),
                "is_group": False,
                "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                "position_y": _safe_float(tspec.get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": "image/png",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": {},
                "config": {},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_ev_frm, ref=frame_ref_ev)
        if ref_ev:
            v_ev_vid = {
                "id": f"virt_{idx}_{ref_ev}",
                "ref": ref_ev,
                "from_stage_b_ref": None,
                "source_op_idx": idx,
                "source_sub_idx": 1,
                "node_type": "video",
                "status": "idle",
                "title": str(raw_op.get("title") or f"{tspec['title']} · 续拍"),
                "is_group": False,
                "position_x": _safe_float(tspec.get("position_x"), 180.0) + 420.0,
                "position_y": _safe_float(tspec.get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": "video/mp4",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": str(raw_op.get("prompt") or ""),
                "output": {},
                "config": {"params": {"video_mode": "first_last"}},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_ev_vid, ref=ref_ev)


async def plan_audio(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    from app.services.video_clip import (
        is_svg_video_output,
    )

    deps = plan.deps
    canvas = plan.canvas
    mode = str(raw_op.get("mode") or "process").strip().lower()
    if mode not in ("process", "extend_pause", "extract_subtitles", "concat", "extract_audio"):
        plan.results[idx] = {
            "ok": False,
            "error": (
                f"不支持的 audio_clip 模式: {mode}（可选 "
                "process / extend_pause / concat / extract_audio / extract_subtitles）"
            ),
        }
        return
    ac_common_keys = {
        "op",
        "type",
        "mode",
        "target",
        "ref",
        "title",
        "placement",
        "output_format",
        "save_as_new",
    }
    pause = None
    if mode == "process":
        text = current_scope(deps).text
        from app.agents.audio_guardrails import wants_pause_extension

        editable = re.sub(
            r"(?:不(?:要|用|许)?|别|禁止|勿)(?:再|整体|整段|全局)?(?:变速|放慢|调速|减速|加速|倍速|裁剪)", "", text
        )
        if wants_pause_extension(text) and not re.search("变速|放慢|调速|减速|加速|倍速|裁剪", editable):
            plan.results[idx] = {
                "ok": False,
                "refused": True,
                "error": "仅延长停顿请用 extend_pause，不能整段变速或重录。",
            }
            return
    if mode == "extend_pause":
        from app.services.pause_edit import pause_parameters

        ac_allowed_keys = ac_common_keys | {"at_sec", "delta_sec"}
        try:
            pause = pause_parameters(raw_op)
            text = current_scope(deps).text
            anchor = re.search(
                r"(?:在|把|将|第|从|^|[，, ])\s*(\d+(?:\.\d+)?)\s*(?:秒|s)\s*"
                r"(?:处|位置|附近)?的?(?:停顿|间隙|气口|多停)",
                text,
            )
            if anchor:
                requested_at = float(anchor[1])
                if pause[1] is not None and abs(pause[1] - requested_at) > 0.0005:
                    raise ValueError("请按用户指定的原声位置填写 at_sec，不要移动其他停顿。")
                pause = pause_parameters({**raw_op, "at_sec": requested_at})
            requested = re.search(
                r"(?:多停|延长|增加|加长|多留|多加)(?:顿|留|停顿|间隙)?\s*(半|\d+(?:\.\d+)?)\s*(毫秒|秒|ms|s\b)", text
            )
            if (
                requested
                and abs(
                    pause[0]
                    - (0.5 if requested[1] == "半" else float(requested[1]))
                    / (1000 if requested[2] in ("ms", "毫秒") else 1)
                )
                > 0.0005
            ):
                raise ValueError("请按用户要求的停顿增量填写 delta_sec，不要填停顿总长。")
        except ValueError as exc:
            plan.results[idx] = {"ok": False, "refused": True, "error": str(exc)}
            return
    elif mode == "process":
        ac_allowed_keys = ac_common_keys | {
            "start_sec",
            "end_sec",
            "fade_in_sec",
            "fade_out_sec",
            "volume_gain_db",
            "normalize_loudness",
            "pitch_semitones",
            "pitch",
            "pitch_shift",
            "speed",
            "tempo",
            "speed_ratio",
        }
    elif mode == "concat":
        ac_allowed_keys = ac_common_keys | {
            "targets",
            "gap_sec",
            "volume_gain_db",
            "normalize_loudness",
        }
    elif mode == "extract_audio":
        ac_allowed_keys = ac_common_keys | {
            "start_sec",
            "end_sec",
            "volume_gain_db",
            "normalize_loudness",
        }
    else:
        ac_allowed_keys = ac_common_keys | {"dialogue_hint"}
    ac_unknown_keys = sorted(str(k) for k, v in raw_op.items() if k not in ac_allowed_keys and v is not None)
    if ac_unknown_keys:
        if mode == "extend_pause":
            ac_hint = "delta_sec / at_sec / title / placement / ref"
        elif mode == "process":
            ac_hint = (
                "start_sec / end_sec / pitch_semitones(-12~+12) / speed(0.5~2.0) / "
                "volume_gain_db(-20~+20) / normalize_loudness / fade_in_sec / fade_out_sec / "
                "output_format / save_as_new / title / placement / ref"
            )
        elif mode == "concat":
            ac_hint = (
                "targets / target / gap_sec(0~3) / volume_gain_db(-20~+20) / "
                "normalize_loudness / output_format / title / placement / ref"
            )
        elif mode == "extract_audio":
            ac_hint = (
                "target(视频节点) / start_sec / end_sec / volume_gain_db(-20~+20) / "
                "normalize_loudness / output_format(wav|mp3) / save_as_new / title / placement / ref"
            )
        else:
            ac_hint = "target / dialogue_hint / title / placement / ref"
        plan.results[idx] = {
            "ok": False,
            "error": (
                f"audio_clip(mode='{mode}') 不支持参数: {', '.join(ac_unknown_keys)}。"
                f"当前支持的参数为：{ac_hint}。"
                "如需变调或变速，请使用 pitch_semitones(-12~+12) / speed(0.5~2.0)；"
                "如需大幅改变声线质感或情绪，请在配音节点重新生成。"
            ),
        }
        return
    out_fmt_raw = str(raw_op.get("output_format") or "wav").strip().lower()
    out_fmt: Literal["mp3", "wav"] = "mp3" if out_fmt_raw == "mp3" else "wav"
    ref = str(raw_op.get("ref") or "").strip() or None

    if mode == "extract_audio":
        tspec_ea = plan.resolve(str(raw_op.get("target") or ""))
        if tspec_ea is None or tspec_ea["is_group"] or tspec_ea["node_type"] != "video":
            plan.results[idx] = {
                "ok": False,
                "error": "audio_clip(mode='extract_audio') 需要指定一个视频节点作为 target",
            }
            return
        if (not tspec_ea["url"] and not tspec_ea.get("from_stage_b_ref")) or is_svg_video_output(tspec_ea["output"]):
            plan.results[idx] = {
                "ok": False,
                "error": "目标视频节点尚未生成真实视频文件，无法提取音轨",
            }
            return
        auth_ea_err = await plan.authorize(tspec_ea)
        if auth_ea_err:
            plan.results[idx] = {"ok": False, "error": auth_ea_err, "refused": True}
            return
        ea_start_sec, ea_end_sec, ea_range_err = _parse_extract_audio_time_range(raw_op)
        if ea_range_err:
            plan.results[idx] = {"ok": False, "error": ea_range_err}
            return
        ea_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
        plan.jobs[idx] = {
            "op": "audio_clip",
            "mode": "extract_audio",
            "save_as_new": True,
            "inplace_ref": None,
            "target_spec": clone_spec(tspec_ea),
            "start_sec": ea_start_sec,
            "end_sec": ea_end_sec,
            "volume_gain_db": max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))),
            "normalize_loudness": bool(raw_op.get("normalize_loudness", False)),
            "output_format": out_fmt,
            "ref": ref,
        }
        if ref:
            v_aud_ea = {
                "id": f"virt_{idx}_{ref}",
                "ref": ref,
                "from_stage_b_ref": ref,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": "audio",
                "status": "done",
                "title": str(raw_op.get("title") or "").strip()[:200] or f"{tspec_ea['title']} · 提取音轨",
                "is_group": False,
                "position_x": _safe_float(tspec_ea.get("position_x"), 180.0) + 360.0,
                "position_y": _safe_float(tspec_ea.get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": ea_mime,
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": {},
                "config": {"params": {"purpose": "voice"}},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_aud_ea, ref=ref)
        return

    if mode == "concat":
        raw_concat_toks: list[str] = []
        for raw_t in _as_str_list(raw_op.get("targets")):
            if raw_t:
                raw_concat_toks.append(raw_t)
        single_tgt = str(raw_op.get("target") or "").strip()
        if single_tgt and single_tgt not in raw_concat_toks:
            raw_concat_toks.insert(0, single_tgt)
        if len(raw_concat_toks) < 2:
            plan.results[idx] = {
                "ok": False,
                "error": "audio_clip(mode='concat') 至少需要传入 2 个音频节点（targets:[...]）",
            }
            return
        if len(raw_concat_toks) > 10:
            plan.results[idx] = {
                "ok": False,
                "error": "audio_clip(mode='concat') 单次最多拼接 10 段音频",
            }
            return
        concat_specs: list[dict[str, Any]] = []
        concat_err: str | None = None
        concat_refused = False
        for tok_c in raw_concat_toks:
            cspec = plan.resolve(tok_c)
            if cspec is None or cspec["is_group"] or cspec["node_type"] != "audio":
                concat_err = f"未找到待拼接的音频节点: {tok_c}"
                break
            if not cspec["url"] and not cspec.get("from_stage_b_ref"):
                concat_err = f"待拼接音频节点「{cspec['title']}」尚未生成音频文件"
                break
            auth_c_err = await plan.authorize(cspec)
            if auth_c_err:
                concat_err = auth_c_err
                concat_refused = True
                break
            concat_specs.append(clone_spec(cspec))
        if concat_err:
            plan.results[idx] = {
                "ok": False,
                "error": concat_err,
                **({"refused": True} if concat_refused else {}),
            }
            return
        inherited_cat_purpose = next(
            (p for cs in concat_specs if (p := _extract_audio_purpose_from_spec(cs))),
            "",
        )
        plan.jobs[idx] = {
            "op": "audio_clip",
            "mode": "concat",
            "save_as_new": True,
            "inplace_ref": None,
            "target_spec": concat_specs[0],
            "target_specs": concat_specs,
            "target_tokens": raw_concat_toks,
            "gap_sec": max(0.0, min(3.0, _safe_float(raw_op.get("gap_sec"), 0.3))),
            "volume_gain_db": max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))),
            "normalize_loudness": bool(raw_op.get("normalize_loudness", False)),
            "output_format": out_fmt,
            "inherited_purpose": inherited_cat_purpose,
            "ref": ref,
        }
        if ref:
            v_aud_cat = {
                "id": f"virt_{idx}_{ref}",
                "ref": ref,
                "from_stage_b_ref": ref,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": "audio",
                "status": "done",
                "title": str(raw_op.get("title") or "").strip()[:200]
                or f"{concat_specs[0]['title']} 等{len(concat_specs)}段合并参考音",
                "is_group": False,
                "position_x": max(_safe_float(cs.get("position_x"), 180.0) for cs in concat_specs) + 360.0,
                "position_y": _safe_float(concat_specs[0].get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": f"audio/{out_fmt}",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": ({"purpose": inherited_cat_purpose} if inherited_cat_purpose else {}),
                "config": ({"params": {"purpose": inherited_cat_purpose}} if inherited_cat_purpose else {}),
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_aud_cat, ref=ref)
        return

    tspec = plan.resolve(str(raw_op.get("target") or ""))
    if tspec is None or tspec["is_group"] or tspec["node_type"] != "audio":
        plan.results[idx] = {"ok": False, "error": "未找到目标音频节点"}
        return
    if not tspec["url"] and not tspec.get("from_stage_b_ref"):
        plan.results[idx] = {"ok": False, "error": "目标音频节点尚未生成音频文件"}
        return
    save_as_new = True if mode in ("extend_pause", "extract_subtitles") else bool(raw_op.get("save_as_new", False))
    if pause:
        if tspec.get("orm_node") and effective_version(tspec["output"], tspec["orm_node"].version) is None:
            plan.results[idx] = {"ok": False, "refused": True, "error": "原声版本冲突，请先核对。"}
            return
        focused = current_scope(deps).focused
        if len(focused) == 1 and tspec["id"] not in focused:
            plan.results[idx] = {"ok": False, "refused": True, "error": "请核对要延长停顿的原声节点。"}
            return
    if mode == "process" and not save_as_new and tspec["orm_node"] is not None:
        w_err = await _check_node_writable(tspec["orm_node"], deps)
        if w_err:
            plan.results[idx] = {"ok": False, "error": w_err, "refused": True}
            return
    auth_err = await plan.authorize(tspec)
    if auth_err:
        plan.results[idx] = {"ok": False, "error": auth_err, "refused": True}
        return

    eff_uid_asr = str(deps.requester_user_id or canvas.user_id or "").strip()
    user_models_asr: Any = None
    if mode == "extract_subtitles" and eff_uid_asr:
        user_models_asr = await plan.asr_models(eff_uid_asr)

    ac_start_sec = max(0.0, _safe_float(raw_op.get("start_sec"), 0.0))
    ac_end_sec = _safe_float(raw_op.get("end_sec"), -1.0) if raw_op.get("end_sec") is not None else None
    ac_fade_in = max(0.0, min(15.0, _safe_float(raw_op.get("fade_in_sec"), 0.0)))
    ac_fade_out = max(0.0, min(15.0, _safe_float(raw_op.get("fade_out_sec"), 0.0)))
    ac_vol_gain = max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0)))
    ac_norm_loud = bool(raw_op.get("normalize_loudness", False))
    ac_pitch_semi = 0.0
    ac_speed = 1.0
    ac_applied_ops: list[str] = []

    if mode == "process":
        raw_pitch: Any = None
        for p_key in ("pitch_semitones", "pitch", "pitch_shift"):
            if raw_op.get(p_key) is not None:
                raw_pitch = raw_op.get(p_key)
                break
        if raw_pitch is not None:
            try:
                ac_pitch_semi = float(raw_pitch)
                if not math.isfinite(ac_pitch_semi):
                    raise ValueError("non-finite")
            except (TypeError, ValueError):
                plan.results[idx] = {
                    "ok": False,
                    "error": f"pitch_semitones 必须为有效数字（范围 -12 ~ +12 半音），收到: {raw_pitch!r}",
                }
                return
            if ac_pitch_semi < -12.0 or ac_pitch_semi > 12.0:
                plan.results[idx] = {
                    "ok": False,
                    "error": (
                        f"pitch_semitones={ac_pitch_semi:g} 超出有效范围（-12 ~ +12 半音）；"
                        "超过 ±12 半音会严重失真，请控制在 -12 ~ +12 之间（人声压低推荐 -2 ~ -6 半音）。"
                    ),
                }
                return

        raw_speed: Any = None
        for s_key in ("speed", "tempo", "speed_ratio"):
            if raw_op.get(s_key) is not None:
                raw_speed = raw_op.get(s_key)
                break
        if raw_speed is not None:
            try:
                ac_speed = float(raw_speed)
                if not math.isfinite(ac_speed):
                    raise ValueError("non-finite")
            except (TypeError, ValueError):
                plan.results[idx] = {
                    "ok": False,
                    "error": f"speed 必须为有效数字（范围 0.5 ~ 2.0），收到: {raw_speed!r}",
                }
                return
            if ac_speed < 0.5 or ac_speed > 2.0:
                plan.results[idx] = {
                    "ok": False,
                    "error": f"speed={ac_speed:g} 超出有效范围（0.5 ~ 2.0，1.0 为原速）。",
                }
                return

        if ac_start_sec > 0.0 or (ac_end_sec is not None and ac_end_sec > 0.0):
            if ac_end_sec is not None and ac_end_sec > 0.0:
                ac_applied_ops.append(f"裁剪 {ac_start_sec:g}s~{ac_end_sec:g}s")
            else:
                ac_applied_ops.append(f"从 {ac_start_sec:g}s 起裁剪")
        if abs(ac_pitch_semi) >= 0.05:
            ac_applied_ops.append(
                f"降调 {ac_pitch_semi:+.1f} 半音" if ac_pitch_semi < 0 else f"升调 +{ac_pitch_semi:.1f} 半音"
            )
        if abs(ac_speed - 1.0) >= 0.01:
            ac_applied_ops.append(f"变速 {ac_speed:.2f}x")
        if abs(ac_vol_gain) >= 0.05:
            ac_applied_ops.append(f"音量 {ac_vol_gain:+.1f}dB")
        if ac_norm_loud:
            ac_applied_ops.append("响度均衡")
        if ac_fade_in > 0.02:
            ac_applied_ops.append(f"淡入 {ac_fade_in:g}s")
        if ac_fade_out > 0.02:
            ac_applied_ops.append(f"淡出 {ac_fade_out:g}s")
        if raw_op.get("output_format") is not None and not ac_applied_ops:
            ac_applied_ops.append(f"转码 {out_fmt.upper()}")
        if not ac_applied_ops:
            plan.results[idx] = {
                "ok": False,
                "error": (
                    "audio_clip(mode='process') 未指定任何有效音频处理参数（至少提供一项："
                    "start_sec/end_sec、pitch_semitones(-12~+12)、speed(0.5~2.0)、"
                    "volume_gain_db(-20~+20)、normalize_loudness、fade_in_sec/fade_out_sec 或 output_format）。"
                ),
            }
            return

    inplace_ref_ac = f"__inplace_{idx}" if (mode == "process" and not save_as_new) else None
    job_tspec_ac = clone_spec(tspec)
    plan.jobs[idx] = {
        "op": "audio_clip",
        "mode": mode,
        "save_as_new": save_as_new,
        "inplace_ref": inplace_ref_ac,
        "pause": pause,
        "pause_version": (
            tspec["id"],
            effective_version(tspec["output"], tspec["orm_node"].version),
            tspec["output"].get("active_version_id"),
            tspec["object_key"],
        )
        if pause and tspec.get("orm_node") and not tspec.get("from_stage_b_ref")
        else None,
        "target_spec": job_tspec_ac,
        "start_sec": ac_start_sec,
        "end_sec": ac_end_sec,
        "fade_in_sec": ac_fade_in,
        "fade_out_sec": ac_fade_out,
        "volume_gain_db": ac_vol_gain,
        "normalize_loudness": ac_norm_loud,
        "pitch_semitones": ac_pitch_semi,
        "speed": ac_speed,
        "applied_ops": ac_applied_ops,
        "output_format": out_fmt,
        "dialogue_hint": str(raw_op.get("dialogue_hint") or "").strip(),
        "eff_uid": eff_uid_asr,
        "user_models": user_models_asr,
        "ref": ref,
    }
    if mode == "process" and not save_as_new and inplace_ref_ac:
        upd_ac = clone_spec(tspec)
        upd_ac["from_stage_b_ref"] = inplace_ref_ac
        upd_ac["url"] = ""
        upd_ac["object_key"] = None
        plan.nodes[upd_ac["id"]] = upd_ac
        if ref:
            plan.aliases.bind_ref(ref, str(upd_ac["id"]))
    elif ref:
        inherited_proc_purpose = _extract_audio_purpose_from_spec(tspec) if mode in ("process", "extend_pause") else ""
        v_aud = {
            "id": f"virt_{idx}_{ref}",
            "ref": ref,
            "from_stage_b_ref": ref,
            "source_op_idx": idx,
            "source_sub_idx": 0,
            "node_type": "text" if mode == "extract_subtitles" else "audio",
            "status": "done",
            "title": tspec["title"],
            "is_group": False,
            "position_x": _safe_float(tspec.get("position_x"), 180.0),
            "position_y": _safe_float(tspec.get("position_y"), 180.0) + 64.0,
            "url": "",
            "object_key": None,
            "mime_type": "text/srt" if mode == "extract_subtitles" else f"audio/{out_fmt}",
            "last_frame_url": "",
            "text": "",
            "transcript": "",
            "prompt": "",
            "output": ({"purpose": inherited_proc_purpose} if inherited_proc_purpose else {}),
            "config": ({"params": {"purpose": inherited_proc_purpose}} if inherited_proc_purpose else {}),
            "orm_node": None,
            "auth_orm_node": None,
        }
        plan.register(v_aud, ref=ref)


async def plan_image(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    from app.services.image_studio import (
        parse_grid_spec,
    )

    deps = plan.deps
    tspec = plan.resolve(str(raw_op.get("target") or ""))
    if tspec is None or tspec["is_group"] or tspec["node_type"] != "image":
        plan.results[idx] = {"ok": False, "error": "未找到目标图片节点"}
        return
    mode_raw = str(raw_op.get("mode") or "split_grid").strip().lower()
    if mode_raw not in VALID_IMAGE_PROCESS_MODES:
        plan.results[idx] = {
            "ok": False,
            "error": (
                f"不支持的 image_process 模式: {mode_raw}；"
                "有效模式为: split_grid（宫格切图）、crop（裁剪）、resize（缩放）、"
                "relight（2D/AI重打光）、multi_angle（多角度重拍）、erase（智能擦除）、"
                "cutout（透明抠图）、outpaint（智能扩图）。"
                "如需风格迁移或大幅改图，请使用 create_node + connect(slot='reference') + generate。"
            ),
        }
        return
    is_prompt_studio_mode = mode_raw in ("multi_angle", "erase", "cutout", "outpaint") or (
        mode_raw == "relight" and bool(raw_op.get("ai_relight", not bool(raw_op.get("deterministic", False))))
    )
    if is_prompt_studio_mode:
        _m_set_ip = getattr(getattr(deps, "models", None), "settings", None)
        if (
            mode_raw == "cutout"
            and not deps.allow_sandbox
            and _m_set_ip is not None
            and not bool(getattr(_m_set_ip, "volcengine_ark_api_key", ""))
        ):
            plan.results[idx] = {
                "ok": False,
                "error": (
                    "透明抠图（cutout）依赖火山方舟 Seedream 5.5 专属透明通道能力，"
                    "当前未配置火山方舟 API Key；请提示用户在「个人设置 → 模型服务配置」中补充火山方舟 Key"
                ),
            }
            return
        ref_ps = str(raw_op.get("ref") or "").strip() or None
        plan.results[idx] = {
            "ok": True,
            "mode": mode_raw,
            "is_prompt_studio": True,
            "uploaded_keys": [],
        }
        if ref_ps:
            v_ps = {
                "id": f"virt_{idx}_{ref_ps}",
                "ref": ref_ps,
                "from_stage_b_ref": None,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": "image",
                "status": "idle",
                "title": str(raw_op.get("title") or f"{tspec['title']} · {mode_raw}"),
                "is_group": False,
                "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                "position_y": _safe_float(tspec.get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": "image/png",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": str(raw_op.get("prompt") or ""),
                "output": {},
                "config": {},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_ps, ref=ref_ps)
        return
    if not tspec["url"] and not tspec.get("from_stage_b_ref"):
        plan.results[idx] = {"ok": False, "error": "目标图片节点尚未生成图片文件"}
        return
    save_as_new = True if mode_raw in ("split_grid", "relight") else bool(raw_op.get("save_as_new", False))
    if not save_as_new and tspec["orm_node"] is not None:
        w_err = await _check_node_writable(tspec["orm_node"], deps)
        if w_err:
            plan.results[idx] = {"ok": False, "error": w_err, "refused": True}
            return
    auth_err = await plan.authorize(tspec)
    if auth_err:
        plan.results[idx] = {"ok": False, "error": auth_err, "refused": True}
        return
    grid_str = str(raw_op.get("grid") or "2x2").strip()
    rows_sg, cols_sg = 1, 1
    if mode_raw == "split_grid":
        try:
            rows_sg, cols_sg = parse_grid_spec(grid_str)
        except ValueError as exc:
            plan.results[idx] = {"ok": False, "error": str(exc)}
            return
    ref = str(raw_op.get("ref") or "").strip() or None
    refs = _as_str_list(raw_op.get("refs"))
    group_ref = str(raw_op.get("group_ref") or "").strip() or None
    tile_refs_sg, eff_group_ref_sg = (
        _resolve_split_grid_refs(ref, refs, group_ref) if mode_raw == "split_grid" else ([], None)
    )
    inplace_ref_ip = f"__inplace_{idx}" if not save_as_new else None
    job_tspec_ip = clone_spec(tspec)
    relight_opts_a = (
        {
            "light_x": raw_op.get("light_x", raw_op.get("lightX", 0.3)),
            "light_y": raw_op.get("light_y", raw_op.get("lightY", 0.25)),
            "brightness": raw_op.get("brightness", 1.08),
            "warmth": raw_op.get("warmth", 25.0),
            "rim_light": raw_op.get("rim_light", raw_op.get("rimLight", 35.0)),
        }
        if mode_raw == "relight"
        else None
    )
    plan.jobs[idx] = {
        "op": "image_process",
        "mode": mode_raw,
        "grid": grid_str,
        "crop_pct": dict(raw_op["crop_pct"]) if isinstance(raw_op.get("crop_pct"), dict) else None,
        "target_size": dict(raw_op["target_size"]) if isinstance(raw_op.get("target_size"), dict) else None,
        "relight_opts": relight_opts_a,
        "save_as_new": save_as_new,
        "inplace_ref": inplace_ref_ip,
        "target_spec": job_tspec_ip,
        "ref": ref,
        "refs": refs,
        "group_ref": group_ref,
        "tile_refs": tile_refs_sg,
        "eff_group_ref": eff_group_ref_sg,
    }
    if mode_raw == "split_grid":
        total_sg_tiles = rows_sg * cols_sg
        virt_tile_ids: list[str] = []
        for t_i in range(total_sg_tiles):
            t_ref_tok = tile_refs_sg[t_i] if t_i < len(tile_refs_sg) else None
            stage_b_key = t_ref_tok or f"__sgtile_{idx}_{t_i}"
            v_tid = f"virt_{idx}_tile_{t_i}"
            virt_tile_ids.append(v_tid)
            r_i, c_i = divmod(t_i, cols_sg)
            v_tile = {
                "id": v_tid,
                "ref": t_ref_tok,
                "from_stage_b_ref": stage_b_key,
                "node_type": "image",
                "title": f"{tspec['title']} · 分镜 #{t_i + 1}",
                "is_group": False,
                "position_x": _safe_float(tspec.get("position_x"), 180.0) + 360.0 + c_i * 340.0,
                "position_y": _safe_float(tspec.get("position_y"), 180.0) + r_i * 280.0,
                "url": "",
                "object_key": None,
                "mime_type": "image/png",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": {},
                "config": {},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_tile, ref=t_ref_tok)
        v_sg_grp = {
            "id": f"virt_grp_sg_{idx}",
            "ref": eff_group_ref_sg,
            "from_stage_b_ref": None,
            "node_type": "text",
            "title": str(raw_op.get("group_title") or f"{tspec['title']} · {grid_str} 切分镜组"),
            "is_group": True,
            "position_x": 0.0,
            "position_y": 0.0,
            "url": "",
            "object_key": None,
            "mime_type": "",
            "last_frame_url": "",
            "text": "",
            "transcript": "",
            "prompt": "",
            "output": {},
            "config": {"is_group": True, "member_node_ids": virt_tile_ids},
            "orm_node": None,
            "auth_orm_node": None,
        }
        plan.register(v_sg_grp, ref=eff_group_ref_sg)
    elif not save_as_new and inplace_ref_ip:
        upd_ip = clone_spec(tspec)
        upd_ip["from_stage_b_ref"] = inplace_ref_ip
        upd_ip["url"] = ""
        upd_ip["object_key"] = None
        plan.nodes[upd_ip["id"]] = upd_ip
        eff_ip_ref = ref or (refs[0] if refs else None)
        if eff_ip_ref:
            plan.aliases.bind_ref(eff_ip_ref, str(upd_ip["id"]))
    else:
        eff_ip_ref = ref or (refs[0] if refs else None)
        if eff_ip_ref:
            v_img = {
                "id": f"virt_{idx}_{eff_ip_ref}",
                "ref": eff_ip_ref,
                "from_stage_b_ref": eff_ip_ref,
                "node_type": "image",
                "title": tspec["title"],
                "is_group": False,
                "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                "position_y": _safe_float(tspec.get("position_y"), 180.0),
                "url": "",
                "object_key": None,
                "mime_type": "image/png",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": {},
                "config": {},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_img, ref=eff_ip_ref)


async def plan_breakdown(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    from app.services.video_clip import is_svg_video_output

    tspec = plan.resolve(str(raw_op.get("target") or ""))
    if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
        plan.results[idx] = {"ok": False, "error": "未找到目标视频节点"}
        return
    if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(dict(tspec.get("output") or {})):
        plan.results[idx] = {"ok": False, "error": "目标视频节点尚未生成或上传真实视频文件"}
        return
    auth_err = await plan.authorize(tspec)
    if auth_err:
        plan.results[idx] = {"ok": False, "error": auth_err, "refused": True}
        return
    sens_raw = str(raw_op.get("sensitivity") or "auto").strip().lower()
    sens_val: Literal["auto", "fine", "coarse"] = (
        "fine" if sens_raw == "fine" else ("coarse" if sens_raw == "coarse" else "auto")
    )
    max_shots_vb = max(2, min(16, _safe_int(raw_op.get("max_shots"), 8)))
    ref = str(raw_op.get("ref") or "").strip() or None
    plan.jobs[idx] = {
        "op": "video_breakdown",
        "target_spec": clone_spec(tspec),
        "max_shots": max_shots_vb,
        "sensitivity": sens_val,
        "adaptation_hint": str(raw_op.get("adaptation_hint") or "").strip()[:600] or None,
        "ref": ref,
    }
    if ref:
        v_vb_grp = {
            "id": f"virt_grp_vb_{idx}",
            "ref": ref,
            "from_stage_b_ref": None,
            "from_stage_b_tl_ref": None,
            "node_type": "text",
            "title": str(raw_op.get("group_title") or f"分镜拉片 · {tspec['title']}"),
            "is_group": True,
            "position_x": _safe_float(tspec.get("position_x"), 180.0) + 420.0,
            "position_y": _safe_float(tspec.get("position_y"), 180.0),
            "url": "",
            "object_key": None,
            "mime_type": "",
            "last_frame_url": "",
            "text": "",
            "transcript": "",
            "prompt": "",
            "output": {},
            "config": {"is_group": True, "member_node_ids": []},
            "orm_node": None,
            "auth_orm_node": None,
        }
        plan.register(v_vb_grp, ref=ref)
