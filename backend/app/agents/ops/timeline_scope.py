"""Check the resolved edit, including replacement cue arrays and automatic anchoring."""

from __future__ import annotations

import re

from app.agents.execution_scope import ExecutionScope, number
from app.services.timeline_spec import TimelineSpec

_CUE = re.compile(
    r"第([一二三四五六七八九十\d]+)(?:句|条|行)(?:的)?字幕|字幕(?:的)?第?([一二三四五六七八九十\d]+)(?:句|条|行)?"
)
_SHIFT = re.compile(r"(?:整体)?(提前|提早|前移|推迟|后移|延后)\s*(\d+(?:\.\d+)?)\s*(秒|帧|s\b)")


def _verify_companion_tracks(text: str, before: TimelineSpec, after: TimelineSpec) -> None:
    # Naming a track to preserve it doesn't permit changes to that track or other fields.
    editable = re.sub(
        r"(?:不要改|别动|保留原?)(?:镜头|旁白|音效|配乐|视频轨|画面轨|转场|音量)"
        r"|(?:镜头|旁白|音效|配乐|视频轨|画面轨|转场|音量)(?:不动|别动|不改|不变|保持原样)",
        "",
        text,
    )
    allowed = {"subtitle", "revision", "sfx_clips"}
    for pattern, fields in (
        ("镜头|视频轨|画面轨|转场", {"video_clips"}),
        ("旁白|人声|语速", {"voice_clips"}),
        ("配乐|背景音乐", {"bgm"}),
        ("画幅|比例", {"canvas_ratio"}),
        ("帧率", {"fps"}),
        ("分辨率", {"resolution"}),
    ):
        if re.search(pattern, editable):
            allowed.update(fields)
    if before.model_dump(exclude=allowed) != after.model_dump(exclude=allowed):
        raise ValueError("字幕调整不能改变其他轨道或工程设置。")
    if len(before.sfx_clips) != len(after.sfx_clips):
        raise ValueError("不可新增或移除音效。")
    timing = {"start_sec", "anchor_clip_id", "anchor_offset_sec"}
    for x, y in zip(before.sfx_clips, after.sfx_clips, strict=True):
        if x == y:
            continue
        if (
            not (re.search("音效|脚步|拟音", editable) or (x.title and x.title in editable))
            or ("脚步" in editable and "脚步" not in x.title and len(before.sfx_clips) > 1)
            or x.model_dump(exclude=timing) != y.model_dump(exclude=timing)
        ):
            raise ValueError("仅允许移动用户指明的音效起点。")


def verify_timeline_scope(
    scope: ExecutionScope, target: str, before: TimelineSpec, after: TimelineSpec, *, render_only: bool = False
) -> None:
    text = scope.text
    if "选中" in text and len(scope.focused) == 1 and target not in scope.focused:
        raise ValueError("当前操作的时间轴不是用户指定的工程，请核对目标。")
    if re.search("旁白(?:不动|别动|不变)|保留原旁白|不要改旁白", text) and before.voice_clips != after.voice_clips:
        raise ValueError("用户要求保留旁白轨道，请勿移动或改写。")
    cut = re.search(
        r"(?:第\s*([一二三四五六七八九十两\d]+)\s*个?)?(?:剪辑点|切点|切换点|转场点)(?:再|往前|整体|\s|，|,)*"
        r"(提前|提早|前移|推迟|后移|延后)\s*([一二三四五六七八九十两\d]+)\s*帧",
        text,
    )
    if render_only and before == after:
        # A render-only follow-up has no cut or cue edits to validate.
        return
    if re.search(
        r"(?:不(?:要|用)?|禁止|别)(?:再)?(?:动|调(?:整)?|改(?:动)?|移动|提前|提早|推迟).{0,6}切点|切点(?:别动|不动|不变)",
        text,
    ):
        from app.services.timeline_spec import compute_timeline_layout

        if compute_timeline_layout(before).clips != compute_timeline_layout(after).clips:
            raise ValueError("用户要求保留切点，请勿移动镜头边界。")
    editable = re.sub(
        r"(?:不(?:要|用)?|禁止|别|勿)(?:再)?(?:做|进行)?(?:波纹(?:编辑)?|联动|同步(?:调|改|移))", "", text
    )
    if cut and not re.search(r"波纹|联动|同步(?:调|改|移)|并(?:且)?(?:把|将|调|改|移)", editable):
        from app.services.timeline_cuts import verify_cut_shift

        count = number(cut[3])
        if not count:
            raise ValueError("请明确要移动的帧数。")
        verify_cut_shift(
            before, after, -count if cut[2] in ("提前", "提早", "前移") else count, number(cut[1]) if cut[1] else None
        )
    if not re.search(r"只(?:调|改|动|把|将|更新|编辑)|其[他余].{0,5}不变|只留草稿", text):
        return
    cue_hits = list(_CUE.finditer(text))
    if not cue_hits or re.search(r"全部字幕|所有字幕|整体平移所有|第.{1,3}[、和至到].{1,3}句", text):
        return
    if not before.subtitle or not after.subtitle:
        raise ValueError("找不到指定字幕，不能整轨替换。")
    old, new = before.subtitle.cues, after.subtitle.cues
    if len(new) != len(old) or before.subtitle.model_dump(exclude={"cues"}) != after.subtitle.model_dump(
        exclude={"cues"}
    ):
        raise ValueError("本次仅允许修改指定字幕，不得增删字幕或更改整轨设置。")
    selected = {number(m[1] or m[2]) - 1 for m in cue_hits}
    if not selected.issubset(range(len(old))):
        raise ValueError("指定字幕序号不存在。")
    for i, (a, b) in enumerate(zip(old, new, strict=True)):
        if i not in selected and a != b:
            raise ValueError(
                f"第{i + 1}句字幕不在修改范围。请用 shift_subtitle(cue_id,delta_sec) 仅移动指定句，提前用负数。"
            )
        if i in selected and a.id != b.id:
            raise ValueError("请保留原字幕标识。")
        if i in selected and len(cue_hits) == 1:
            tail = text[cue_hits[0].end() :]
            clause = re.split(r"[,，。；\n]", tail, maxsplit=1)[0]
            if continuation := re.match(
                r"[,，]\s*(?:整体)?(?:提前|提早|前移|推迟|后移|延后)[^，,。；\n]*", tail[len(clause) :]
            ):
                clause += continuation[0]
            shift = _SHIFT.search(clause)
            start_only = bool(re.search(r"开始|起点|起始|入点", clause))
            end_only = bool(re.search(r"结束|结尾|终点|出点", clause))
            if re.search(r"文字|文案|正文|内容", clause) and not (shift or start_only or end_only):
                if a.model_dump(exclude={"text"}) != b.model_dump(exclude={"text"}):
                    raise ValueError("只修改字幕文字时请保留原时间和锚点。")
            keep_duration = bool(re.search("时长不变|保持时长", text))
            if keep_duration and abs((b.end_sec - b.start_sec) - (a.end_sec - a.start_sec)) > 0.001:
                raise ValueError("字幕需保持时长，起点与终点应移动相同时间。")
            if start_only and not end_only and (a.text != b.text or (a.end_sec != b.end_sec and not keep_duration)):
                raise ValueError("仅允许调整字幕起点，请保留结束时间和正文。")
            if end_only and not start_only and (a.text != b.text or (a.start_sec != b.start_sec and not keep_duration)):
                raise ValueError("仅允许调整字幕终点，请保留开始时间和正文。")
            if shift and not re.search(r"延长|缩短|持续", clause):
                delta = float(shift[2]) / (before.fps if shift[3] == "帧" else 1)
                if shift[1] in {"提前", "提早", "前移"}:
                    delta = -delta
                if start_only and not end_only:
                    if abs((b.start_sec - a.start_sec) - delta) > 0.001:
                        raise ValueError("字幕起点移动量与指令不符。")
                    continue
                if end_only and not start_only:
                    if abs((b.end_sec - a.end_sec) - delta) > 0.001:
                        raise ValueError("字幕终点移动量与指令不符。")
                    continue
                if (
                    a.text != b.text
                    or abs((b.start_sec - a.start_sec) - delta) > 0.001
                    or abs((b.end_sec - a.end_sec) - delta) > 0.001
                ):
                    raise ValueError(f"第{i + 1}句应整体移动 {delta:.3f} 秒，请保留原始时长、文字和 id。")
    _verify_companion_tracks(text, before, after)
