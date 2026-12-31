"""Conservative per-instruction bounds shared by context, tools and generation.

Only explicit prohibitions and unambiguous limits narrow existing permissions.
This layer never grants access, approves an item or guesses a replacement target.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.agents.model_hints import USER_TURN_DELIMITER, _extract_latest_turn_text

_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|\x60[^\x60]*\x60')
_NEG = r"(?:不要|不用|不再|不许|不能|禁止|别|勿|不)"
_READ_ONLY = re.compile(
    r"只(?:在聊天里|在聊天中|用文字|用文本)?(?:讨论|聊|回答|分析|比较|评估|提建议|给建议|描述|列出|解释|检查|核对|复核)"
    r"|只在聊天(?:里|中)|仅(?:讨论|回答|分析|建议)|" + _NEG + r"(?:再)?(?:修改|改动|更改|动|写入|写)(?:当前|这张)?画布"
    r"|只读(?=[，。；\s]|检查|核对|$)|先在聊天里|不要有任何新动作|不要(?:取帧或|再)?改动(?:或生成|任何东西)?(?=[。，！\s]|$)"
    r"|(?:^|[，。；\s])(?:先)?(?:别改|不要修改|不要改动|不做任何修改)(?:[，。；\s]|$)"
    r"|\b(?:do not|don['’]t)\s+(?:modify|edit|change|write to) (?:the )?canvas\b|\b(?:discussion|advice) only\b",
    re.I,
)
_NO_GENERATION = re.compile(
    r"(?:只|仅)(?:写|留|给|更新|改|调整|设置)(?:入)?(?:画面|提示词和|生成)?参数|费用先别花|先别花钱|参数就停|别重生成|不要重新配音|只写提示词|只改提示词"
    r"|" + _NEG + r"(?:再|重|重新|直接|自动)?(?:执行)?生成(?:任何媒体|新东西|媒体)?(?=[。!！,，、；\s]|$)"
    r"|\b(?:do not|don['’]t) (?:re)?generate\b|\bparameters only\b",
    re.I,
)
_STOP = re.compile(r"^(?:请|先)?(?:停|停止|停下|取消生成|stop|cancel)(?:[。，,！!、\s]|$)", re.I)
_FRAME = re.compile(
    r"(?:提取|截取|截|抽取|取|抽|导出)(?:一张|一|一幅|1|关键|首|尾|第一|最后一|个)?帧|抽帧|(?:取|截|提取|导出)[^，。]{0,12}前一帧"
    r"|(?:截取?|提取|取|抽取?)\s*第?\s*\d+(?:\.\d+)?\s*(?:秒|s)[^，。]{0,10}(?:画面|封面|一帧)"
    r"|(?:把|将)?(?:这条|选中|短版|视频|原片)?的?(?:最后一|第一)帧(?:精确)?(?:取出|提取|截取|抽出)"
    r"|(?:\d\s*秒|门前|门后).{0,5}取一张[^，。]{0,10}封面|extract (?:a )?frame",
    re.I,
)
_PRESERVE = re.compile(
    _NEG + r"(?:再)?(?:改动?|修改|覆盖|替换|动)(?:原始?)?(?:母本|母带|原[图片稿件声]|源(?:文件|卡|素材|视频))"
    r"|保留(?:原[图片稿件声]|母本|母带)"
    r"|原(?:节点|件|图|片)[^，。]{0,10}(?:别动|不要动|不动|不改)|另存.{0,5}原(?:件|图|片)"
)
_COPY_EDIT = re.compile(r"(?:只|仅)(?:改|重写|修改|调整)(?:第([一二三四五六七八九十\d]+)|最后一)(?:句|行)")
_NO_DELETE = re.compile(_NEG + r"(?:再)?(?:删|清理|移除)|\bdo not delete\b", re.I)
_LIMIT = re.compile(
    r"(?:只(?:需要|要)?|仅|准备|生成|做|画|制作|出|要|给我|创建|绘制|提供|产出|和|以及|另加|再加)\s*"
    r"([一两二三四五六七八九十]|[1-9][0-9]?)\s*(张|幅|条|段)\s*"
    r"(?:(?:约|时长)?\s*\d+(?:\.\d+)?\s*(?:秒钟?|s|分钟)(?:的)?\s*)?(?:[^\s，。；、,！\d]{0,7}?)?(图片|插图|场景图|图像|图|封面|照片|海报|视频|短片|影片|旁白|配音|录音|音效|音频|声音|雨声|图稿)"
)
_NUMBERS = {**dict(zip("一二三四五六七八九十", range(1, 11), strict=True)), "两": 2}
_SINGLE = re.compile(r"(?:只|仅)(?:要|做|给|生成|准备|画|出)?\s*(?:一|1)张(?=[，。！\s]|$)")
_EDIT_IMAGE = re.compile(
    r"局部(?:修改|调整|编辑)|只有第.{1,3}张|只(?:把|改|换|调整|动)(?!.{0,5}(?:提示词|文字|文案|参数|字幕|台词|画幅|比例|标题|镜头|方案|模型|草稿|配音|秒|音效))"
    r"|(?:把|将)(?:这张|选中|图里|图中|画面中)[^，。]{1,14}(?:换成|改成|改为|调成|变成)"
    r"|其[他余].{0,6}(?:不变|别动|不要动)|(?:再|继续)(?:调|改|变)?(?:浅|深|暗|亮|淡|暖|冷|饱和)(?:一?点|一些|些)"
)
_LATEST = re.compile(
    r"(?:现在|改为|改成|还是|继续|可以|重新|直接|同意|批准)(?:请|开始|允许)?(?:生成|制作|做|画|执行)|^(?:请)?(?:生成|执行|开始生成)"
)
_TEMPORARY = re.compile(r"(?:仅|只)(?:限|有)?这(?:一)?(?:张|次|版|条)|不改(?:画布|项目)?默认|例外|这次.{0,8}临时")
_WAIT_APPROVAL = re.compile(
    r"(?:先|需|必须)?等我(?:确认|批准|同意|审批)|(?:让我|给我|经我|请我)(?:先)?(?:确认|批准|审批)|先审批"
)
_NO_FRAME = re.compile(_NEG + r"(?:再)?(?:取|截|抽取?|提取|导出)(?:一|1|首|尾)?帧")
_NEG_GEN = re.compile(
    _NEG
    + r"(?:再|重新|直接|自动)?(?:生成|做|画|制作|合成)(?:任何|新的?|其他|这条)?(图像|图|图片|视频|短片|音频|音效|声音)"
)
_KIND = {
    "视频": "video",
    "短片": "video",
    "影片": "video",
    "图": "image",
    "图像": "image",
    "图片": "image",
    "音频": "audio",
    "声音": "audio",
    "音效": "audio",
}


def number(s: str) -> int:
    return int(s) if s.isdecimal() and len(s) <= 4 else _NUMBERS.get(s, 0)


def _limits(text: str) -> dict[str, int]:
    # An amount of source material or a count of seconds is not an output limit.
    counts: Counter[str] = Counter()
    for hit in _LIMIT.finditer(text):
        if hit[0].startswith(("和", "以及", "另加", "再加")) and not counts:
            continue
        if re.search(r"(?:不|别|已有|参考|使用|基于|选择|这|那|上传|用|从|把)$", text[: hit.start()]):
            continue
        n, unit, subject = hit.groups()
        kind = _KIND.get(subject, "image" if unit in "张幅" else "audio")
        if unit in "张幅" and kind != "image":
            continue
        if unit not in "张幅" and subject in ("图", "图像", "图片"):
            continue
        counts[kind] += number(n)
    if _SINGLE.search(text) and not counts["image"]:
        counts["image"] = 1
    return dict(counts)


@dataclass
class ExecutionScope:
    text: str = ""
    read_only: bool = False
    no_generation: bool = False
    frame_only: bool = False
    no_frame: bool = False
    text_references_only: bool = False
    stopped: bool = False
    approval_required: bool = False
    temporary: bool = False
    preserve_source: bool = False
    no_delete: bool = False
    draft_only: bool = False
    limits: dict[str, int] = field(default_factory=dict)
    forbidden: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)
    references: set[str] = field(default_factory=set)
    descriptive: set[str] = field(default_factory=set)
    focused: set[str] = field(default_factory=set)
    clarify: str = ""
    local_edit: bool = False
    edit_base: str | None = None
    restart_base: str | None = None
    versions: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    frames_created: int = 0

    @staticmethod
    def identity(node: Any) -> tuple[Any, ...]:
        from app.core.media_versions import effective_version

        out = getattr(node, "output", None) or {}
        timeline = (getattr(node, "config", None) or {}).get("timeline_spec") or {}
        return (
            effective_version(out, getattr(node, "version", None)),
            out.get("active_version_id"),
            out.get("object_key") or out.get("url"),
            out.get("text"),
            timeline.get("revision") if isinstance(timeline, dict) else None,
        )

    def verify_current(self, node: Any) -> None:
        if node.id not in self.versions:
            return
        before = self.versions[node.id]
        current = self.identity(node)
        if current[0] is None:
            raise ValueError("主版标记与历史版本冲突，请先核实版本。")
        if current != before:
            raise ValueError(f"「{node.title}」内容已变更（v{before[0]} → v{current[0]}），请重新核对版本及工程修订。")

    @property
    def playback_file(self) -> bool:
        return bool(
            not self.draft_only
            and not self.read_only
            and re.search(r"播放文件|可(?:以)?(?:直接)?下载的(?:成片|视频|MP4)|导出(?:一份)?成片", self.text, re.I)
            and not re.search(
                r"预览|代理|暂不|先不|不用|不要(?:再)?(?:导出|渲染|播放文件|成片)|不需要|别导出|只读|怎么|如何",
                self.text,
            )
        )

    def hint(self) -> str:
        rules = []
        if self.clarify:
            rules.append(self.clarify)
        if self.read_only:
            rules.append("只读，回答即可，不要写画布或启动生成。")
        elif self.no_generation:
            rules.append("仅允许已要求的本地操作或参数草稿，不派发新媒体。")
        if self.approval_required:
            rules.append("本轮生成需用户明确批准。")
        if self.forbidden:
            rules.append("禁止生成 " + ", ".join(sorted(self.forbidden)) + "。")
        if self.temporary:
            rules.append("本次例外优先，不得修改默认设置或长期记忆。")
        if self.frame_only:
            rules.append(
                '本地取帧只用 extract_video_frame(target,which="timestamp",timestamp_sec=秒数,exact=true)。'
                '事件前画面用 which="before"、timestamp_sec=事件时刻。首尾帧用 first/last 和 exact=true，不传时间。'
                "时间键仅 timestamp_sec，禁用 time_sec、at_sec、timestamp。不得裁剪、覆盖或换版。"
            )
        if _COPY_EDIT.search(self.text) and "字幕" not in self.text:
            rules.append(
                "只替换指定正文，编号按正文条目计，逐字保留标题、标签、换行和附注（包括旧字数），不要联动修改其他卡。"
            )
        if re.search("字幕", self.text):
            rules.append(
                "移动单句先 inspect(detail=timeline)，用 shift_subtitle(cue_id,delta_sec) 提前为负"
                "，勿重建字幕。移动已有音效用 update_sfx(clip_id,start_sec,anchor=false) 设绝对起点。"
            )
        if re.search("srt|独立字幕|字幕文件", self.text, re.I):
            rules.append(
                "取字幕文件先 inspect(detail=timeline)，仅在有完整 SRT 原文时将其逐字放进 srt 代码块"
                "，用户可点「下载 SRT」。否则指明分镜剪辑台「导出 SRT 字幕」。勿编造时间、建替代卡或重渲染。"
            )
        if re.search(r"对齐|卡点|踩点", self.text):
            rules.append("按可见动作对齐时核实画面切镜、动作峰与对应帧。重音和节拍是声音证据。无视觉依据须声明估计。")
        if self.playback_file:
            rules.append(
                "用户要播放文件。编辑工程请用 edit_timeline(render=true,quality=final)，临时 proxy 预览不能代替交付。"
            )
        if self.preserve_source and re.search("片|视频", self.text):
            rules.append(
                '裁剪用 video_clip(target,mode="trim",start_sec=起点,end_sec=终点,save_as_new=true)'
                "，先看实测时长。直接另存，不预先复制原片。"
            )
        if self.limits:
            rules.append(
                "本次生成数量上限 " + ", ".join(f"{k}={v}" for k, v in self.limits.items()) + "，不要展开额外候选。"
            )
        if self.text_references_only:
            rules.append("只参考文字，保留操作目标，不自动附加音视频或图像。")
        if self.descriptive:
            rules.append("仅借用描述性特征的图片不可连线或传给生成模型，请只提取需要的文字描述。")
        if self.excluded:
            rules.append("已从本轮上下文排除用户指定的对象，不要重新找回。")
        if self.references:
            rules.append("用户限定的参考只读，不要把它当作修改目标。若只提取配色，写清是色彩描述还是实际连接了参考图。")
        if self.draft_only:
            rules.append("只保存工程草稿，不渲染或导出。")
        if self.local_edit:
            rules.append(
                "锁定用户要改的那一版作为编辑底图，参考图编辑只能近似保留。说明可见的变化和未能核实之处，勿保证其他像素、文字或细节完全不变。"
            )
        return " ".join(rules)

    def mutation_error(self, ops: Sequence[dict[str, Any]]) -> str | None:
        if self.read_only:
            return "用户限定只读，本轮不能修改画布。"
        if self.clarify:
            return self.clarify
        if self.frame_only and self.limits.get("frame") == 1 and self.frames_created + len(ops) > 1:
            return "用户只需要一张封面，请先确认正确时间，只提取一次。"
        for op in ops:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or op.get("type") or "").strip().lower()
            if self.frame_only and name != "extract_video_frame":
                return "本次只允许 extract_video_frame 取帧，不能裁剪、删除、覆盖或切换源版本。"
            if self.frame_only and name == "extract_video_frame":
                edge = re.search(r"(?:提取|取|抽取|截取|导出|截)(首|尾)帧", self.text)
                if edge and not re.search(r"首尾帧|首帧.{0,5}尾帧|尾帧.{0,5}首帧", self.text):
                    expected = "first" if edge[1] == "首" else "last"
                    if str(op.get("which") or "last").strip().lower() != expected:
                        return f"取帧位置与用户指定的{edge[1]}帧不一致，请使用 which={expected}。"
            if name == "extract_video_frame" and self.no_frame:
                return "用户要求不要取帧。"
            if self.no_delete and (name.startswith("delete_") or name == "disconnect"):
                return "用户要求保留现有内容，不能执行删除。"
            if self.draft_only and name == "edit_timeline":
                from app.agents.ops.batch_rules import _coerce_timeline_bool

                if _coerce_timeline_bool(op.get("render")):
                    return "用户只要可编辑草稿，请勿提前渲染。"
            if name == "upsert_production_bible" and self.temporary:
                return "本次例外不能写回项目默认值。"
        return None


def instruction_scope(raw: str) -> ExecutionScope:
    """An interruption replaces the current action. Preserve earlier explicit limits on additive edits."""
    text = _QUOTED.sub("□", _extract_latest_turn_text(raw)).strip()
    # “不要只讨论” explicitly rejects discussion-only mode.
    bounds = re.sub(r"(?:不要|别|不用|勿)(?:只|仅)(?=讨论|聊|回答|写参数|改参数|写提示词)", "", text)
    no_frame = bool(_NO_FRAME.search(text))
    frame = bool(_FRAME.search(text)) and not no_frame
    mixed = bool(
        re.search(r"并(?:且)?(?:剪|裁|缩|改)|再(?:裁|剪|做|生成)|然后(?:剪|裁|做|生成)|(?:剪|裁).{0,10}再取", text)
    )
    scope = ExecutionScope(
        text=text,
        read_only=bool(_READ_ONLY.search(bounds) or _STOP.search(text)),
        no_generation=bool(_NO_GENERATION.search(bounds) or _STOP.search(text)),
        frame_only=frame and not mixed,
        no_frame=no_frame,
        text_references_only=bool(
            re.search(
                r"(?:只|仅)(?:参考|依据|使用)(?:刚写的|选中的|这段|刚才的)?(?:文字|文案|文本)(?!(?:和|与|、))", text
            )
        ),
        stopped=bool(_STOP.search(text)),
        approval_required=bool(_WAIT_APPROVAL.search(text)),
        temporary=bool(_TEMPORARY.search(text)),
        preserve_source=bool(_PRESERVE.search(text)),
        no_delete=bool(_NO_DELETE.search(text)),
        draft_only=bool(
            re.search(r"(?:先|只|仅)(?:要|留|给|保存|做)[^。！,，]{0,16}草稿|别导出|不要渲染|先不导出", text)
        ),
        limits=_limits(text),
        forbidden={_KIND[m[1]] for m in _NEG_GEN.finditer(text)},
        local_edit=bool(_EDIT_IMAGE.search(text)),
    )
    if re.search(
        r"等我(?:选好|选完|选定|确认)(?:后|了)?再[^，。]{0,13}(?:视频|短片)|选好后再.{0,8}(?:视频|短片)", text
    ):
        scope.forbidden.add("video")
    if re.search(r"(?:只|仅)(?:做|生成|要)(?:声音|音频|音效)(?=[。！,，\s]|$)", text):
        scope.forbidden.update(("image", "video"))
    if re.search(r"(?:只|仅)准备(?:生成)?第[一二三四五六七八九\d]镜", text):
        scope.limits["total"] = 1
    if re.search(r"(?:只|仅)(?:准备)?(?:生成|做)?(?:一|1)条[^。，]{0,36}(?:视频|短片)", text):
        scope.limits["video"] = 1
    if re.search(r"(?:只|仅)做封面和一句", text):
        scope.limits.update(image=1, audio=1)
    if single := re.search(r"(?:画|生成|只要|只做)([一两二三四五六七八九十1-9])张(?=[，。！\s]|$)", text):
        scope.limits.setdefault("image", number(single[1]))
    if scope.frame_only and re.search(r"只要一张|只取一帧", text):
        scope.limits["frame"] = 1
    if USER_TURN_DELIMITER in raw:
        # A new action can release a "not yet" gate. It doesn't release source,
        # count or approval limits. Accumulate each turn only once.
        authorizes = bool(_LATEST.search(text)) and not scope.no_generation
        explicit_write = bool(re.search(r"放到|放上|写到|写入|添加到|加到|创建|新建|更新|修改|改成|开始做", text))
        overrides_input = bool(
            re.search(
                r"(?:重新|恢复|改为|改成|允许|可以)(?:使用|参考|用)(?:选中的|这张)?(?:图|视频|音频|照片|素材)", text
            )
        )
        replace_frame = (
            frame or no_frame or mixed or authorizes or bool(re.search(r"改为(?:剪辑|裁剪|导出)|不再取帧", text))
        )
        for part in reversed(raw.split(USER_TURN_DELIMITER)[:-1]):
            previous = instruction_scope(part)
            for kind, limit in previous.limits.items():
                scope.limits.setdefault(kind, limit)
            scope.no_delete |= previous.no_delete
            scope.preserve_source |= previous.preserve_source
            scope.approval_required |= previous.approval_required
            scope.temporary |= previous.temporary
            if not overrides_input and not explicit_write:
                scope.local_edit |= previous.local_edit
            if not overrides_input:
                scope.text_references_only |= previous.text_references_only
                overrides_input = bool(
                    re.search(r"(?:恢复|改为|允许)(?:使用|参考|用)(?:选中的)?(?:图|视频|音频|素材)", previous.text)
                )
            if not authorizes:
                scope.no_generation |= previous.no_generation
                scope.forbidden |= previous.forbidden
                if not explicit_write:
                    scope.read_only |= previous.read_only
                if not replace_frame:
                    scope.no_frame |= previous.no_frame
                    scope.frame_only |= previous.frame_only
                    replace_frame = scope.frame_only or scope.no_frame
            if _LATEST.search(previous.text) and not previous.no_generation:
                authorizes = True
    return scope


def _bind_titles(scope: ExecutionScope, titles: Mapping[str, str], direct: set[str], raw: str) -> None:
    if not raw:
        return
    mentions: dict[str, list[str]] = {}
    low = raw.lower()
    for nid, name in titles.items():
        name = (name or "").strip().lower()
        if name and name in low:
            mentions.setdefault(name, []).append(nid)
    # Reserve the longest name so excluding "海报草稿" doesn't exclude "海报".
    for name in sorted(mentions, key=len, reverse=True):
        ids = mentions[name]
        hits = list(re.finditer(re.escape(name), low))
        for match in hits:
            left = low[: match.start()].rstrip('@[「“『"《 ')
            right = low[match.end() :].lstrip(']」”』"》 ')
            if re.search(
                r"(?:不要|别|不用|勿|禁止|不再)(?:再)?(?:看|读|用|使用|选用|参考|带入|分析|检查)\s*$"
                r"|(?:忽略|排除掉?|不使用|do not use|ignore)\s*$",
                left,
            ) or re.match(
                r"(?:这[张个条])?(?:不(?:要|用|再)|别|勿)(?:再)?(?:用|看|读|使用|选用|参考|带入|分析|检查)", right
            ):
                scope.excluded.update(ids)
            # Title matching runs on the original text, before quoted names are removed from action parsing.
            if (
                re.search(r"(?:从|回到|基于|用)$", left)
                and not re.search(_NEG + r"(?:再)?(?:从|回到|基于|用)$", left)
                and re.match(r"(?:重新来|重来|重新改|重新开始|重新做|再改)", right)
            ):
                if len(ids) != 1 or scope.restart_base not in (None, ids[0]):
                    scope.clarify = "指定的重做底图不唯一，请先确认具体版本。"
                else:
                    scope.restart_base = ids[0]
            if re.match(r"(?:只|仅)(?:作|做|用作|用于)?参考", right):
                if len(ids) == 1:
                    scope.references.update(ids)
        if (
            hits
            and len(ids) > 1
            and len(direct.intersection(ids)) != 1
            and re.search(r"(?:那|这)(?:一)?(?:套|张|个|版|组)|上(?:次|一版)|昨天", low)
            and not re.search(r"左边|右边|左图|右图|上图|下图|横屏|竖屏|两套|全部版本|两张都|所有同名", low)
        ):
            scope.clarify = f"有 {len(ids)} 个同名候选。请列出各自规格和内容，询问要用哪一个，确认前不要写入或生成。"
        low = low.replace(name, "□" * len(name))


def _bind_turns(scope: ExecutionScope, titles: Mapping[str, str], selected: set[str], raw: str) -> None:
    # Replay in order. A restored reference must stay available on the next steer.
    turns = [part for part in raw.split(USER_TURN_DELIMITER) if part.strip()]
    for idx, part in enumerate(turns):
        for nid in list(scope.excluded):
            if titles.get(nid) and re.search(
                r"(?:重新|恢复|允许|改为)(?:使用|参考|用|加入)\s*[@「\[]?" + re.escape(titles[nid]), part
            ):
                scope.excluded.remove(nid)
        binding = scope if idx == len(turns) - 1 else ExecutionScope()
        _bind_titles(binding, titles, selected, part)
        _unresolved_exclusions(binding, titles, part)
        scope.excluded.update(binding.excluded)
        scope.references.update(binding.references)


def _bind_numbered_series(scope: ExecutionScope, nodes: Sequence[Any]) -> None:
    """Match a unique numbered series. Creation time and canvas order are not ordinal evidence."""
    ordinal = re.search(r"(?:只(?:有|改|动|把)|仅)?第([一二三四五六七八九十\d]+)张(?:例外|把|改|调|换)", scope.text)
    if not ordinal or not re.search("例外|其他仍旧|只(?:有|改|动|把)第|其余不变", scope.text):
        return
    series: dict[str, dict[int, list[Any]]] = {}
    for node in nodes:
        if node.id in scope.excluded:
            continue
        title = re.match(
            r"^(.*(?:方案|场景图|分镜|插图))\s*第?([一二三四五六七八九十\d]+)张?(?:[\s·：:—-]|$)", node.title or ""
        )
        if title:
            series.setdefault(title[1], {}).setdefault(number(title[2]), []).append(node)
    index = number(ordinal[1])
    candidates = [group for group in series.values() if len(group) > 1 and index in group]
    if len(candidates) != 1 or len(candidates[0][index]) != 1:
        if not scope.focused and (candidates or sum(n.node_type == "image" for n in nodes) > 1):
            scope.clarify = "无法唯一定位指定序号的图片，请先确认具体方案，不要按画布位置或创建时间代选。"
        return
    group = candidates[0]
    chosen = group[index][0]
    peers = {n.id for key, bucket in group.items() if key != index for n in bucket}
    if scope.focused and chosen.id not in scope.focused:
        if scope.focused.intersection(peers):
            scope.clarify = "选区与指定的方案序号不一致，请先核对要修改的对象。"
        return
    scope.references.update(peers)
    scope.versions[chosen.id] = scope.identity(chosen)
    if chosen.node_type == "image":
        scope.edit_base = chosen.id


def filter_turn_cards(deps: Any, cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from app.agents.character_cards import exclude_literal_characters

    return exclude_literal_characters(cards, (getattr(deps, "turn_binding", None) or {}).get("literal_character_ids"))


_HORIZONTAL = r"(?:边|图|侧)"
_VERTICAL = r"(?:图(?!片)|(?:方|边|侧)的?[那这]?张?图)"
# Skip standalone quoted copy, but retain a quoted name immediately after a
# prohibition. Keep these forms in sync with the composer in turnBinding.ts.
_EXCLUSION = re.compile(
    _QUOTED.pattern + r'|(?:不要使用|不要参考|不使用|排除掉?|忽略)\s*[@「“『"《\[]?\s*'
    r'([^，,。；;、！!?？\n「“『"《\[」”』》\]]{1,48})[」”』"》\]]?\s*(?=$|[，,。；;、！!?？\n])'
)


def _unresolved_exclusions(scope: ExecutionScope, titles: Mapping[str, str], raw: str) -> None:
    for match in _EXCLUSION.finditer(raw):
        name = (match[1] or "").strip().casefold()
        if (
            not name
            # An embedded verb can be part of a positive title like 参考[排除样本].
            or re.search(r"(?:参考|使用|加入|恢复|用|@|不要|别|不)\s*\[?\s*$", raw[: match.start()])
            or re.fullmatch(r"[左右上下](?:(?:边|方|侧)的?[那这]?张?)?图", name)
            or any(titles.get(i) and titles[i].strip().casefold() == name for i in scope.excluded)
        ):
            continue
        stem = re.sub(r"(?:图片|图|素材|照片|卡片)$", "", name).strip()
        possible = {i for i, title in titles.items() if title and stem and stem in title.casefold()}
        if stem == name and (len(stem) < 2 or not possible):
            continue
        scope.excluded.update(possible or titles)
        scope.clarify = "排除对象未能唯一对应画布卡片，请先确认名称或明确指定可用对象。"


def bind_scope(
    raw: str,
    nodes: Sequence[Any],
    direct: Iterable[str] = (),
    annotations: Sequence[dict[str, Any]] = (),
    binding: dict[str, Any] | None = None,
) -> ExecutionScope:
    scope = instruction_scope(raw)
    selected = set(direct)
    binding = binding or {}
    order = binding.get("image_order") or []
    selected.update(order)
    scope.focused = selected
    titles = {n.id: n.title for n in nodes}
    _bind_turns(scope, titles, selected, raw)
    scope.versions = {
        n.id: scope.identity(n)
        for n in nodes
        if (n.id in selected or n.id == scope.restart_base) and n.id not in scope.excluded
    }
    if choice := binding.get("candidate"):
        from app.core.media_receipt import candidate_matches

        nid = choice.get("node_id")
        chosen = next((n for n in nodes if n.id == nid), None)
        if selected != {nid} or not candidate_matches(chosen, choice):
            scope.clarify = "选定方案的内容、版本或工程修订已变化，请重新选稿。"
            scope.read_only = True
            scope.excluded.update(selected)
            return scope
        scope.read_only |= bool(choice.get("confirm_only"))
    if scope.restart_base:
        if any(n.id == scope.restart_base and n.node_type == "image" for n in nodes):
            scope.local_edit = True
        else:
            scope.restart_base = None
    _bind_numbered_series(scope, nodes)
    pair = [n for n in nodes if n.id in selected and n.node_type == "image"]
    horizontal = re.search(r"[左右]" + _HORIZONTAL, scope.text)
    vertical = re.search(r"(?<![加贴配带附填补传接拿标画写记])[上下]" + _VERTICAL, scope.text)
    if binding.get("ambiguous_pair") or (len(pair) == 2 and horizontal and vertical):
        scope.clarify = "发送时两张图片的位置重合或方向不明确，请重新指定。"
        scope.excluded.update(n.id for n in pair)
        return scope
    if order:
        known = {n.id: n for n in pair}
        if len(set(order)) != 2 or not set(order).issubset(known):
            scope.clarify = "发送时指定的图片已不可用，请重新指定。"
            scope.excluded.update(order)
            return scope
        pair = [known[i] for i in order]
        for i, expected in (binding.get("image_versions") or {}).items():
            if i in scope.versions:
                version, version_id = scope.versions[i][:2]
                if version is None or str(version_id or version) != expected:
                    scope.excluded.add(i)
                    scope.clarify = "本轮指定的图片版本已变化，请重新核对。"
        if scope.excluded.intersection(order) and scope.clarify:
            return scope
    if len(pair) == 1 and pair[0].id not in scope.references | scope.excluded:
        scope.edit_base = pair[0].id
    if len(pair) == 2 and (horizontal or vertical):
        coord, sides, suffix = ("position_y", "上下", _VERTICAL) if vertical else ("position_x", "左右", _HORIZONTAL)
        ids = {n.id for n in pair}
        if not order:
            pair.sort(key=lambda n: getattr(n, coord, None) or 0)
            if (getattr(pair[0], coord, None) or 0) == (getattr(pair[1], coord, None) or 0):
                scope.clarify = f"两张图片的{sides}位置重合，请先明确要改的图片。"
                scope.excluded.update(ids)
                return scope
        for side, nd in zip(sides, pair, strict=True):
            image = side + suffix
            if re.search(image + r"[^。；，,]{0,8}(?:只|仅)借(?:用)?(?:色温|色调|配色|光线|构图|氛围)", scope.text):
                scope.descriptive.add(nd.id)
                scope.references.add(nd.id)
            if re.search(image + r"[^。；，,]{0,15}(?:只|仅)(?:供|作|做|用于)?参考", scope.text):
                scope.references.add(nd.id)
            if re.search(r"(?:去掉|忽略|不要使用|不要参考|不使用|排除掉?)\s*" + image, scope.text):
                scope.excluded.add(nd.id)
            edit_side = r"(?<![不别要修])(?:改|修改|只改|只调整|只动|只把|把)" + image
            if re.search(edit_side, scope.text):
                scope.edit_base = nd.id
                if re.search(r"只(?:改|调整|动|把)" + image, scope.text):
                    scope.references.update(ids - {nd.id})
                if nd.id in scope.excluded | scope.references:
                    scope.clarify = "修改目标与只读参考或排除项冲突，请先确认具体对象。"
                points = {
                    a.get("source_node_id") or a.get("node_id") or a.get("target_node_id")
                    for a in annotations
                    if isinstance(a, dict)
                }
                if points.intersection(ids - {nd.id}):
                    scope.clarify = f"文字指定的{sides}图与标记位置不同，请先确认要改哪一张。"
    # A full title may already have narrowed the pair, even without a direction.
    if len(pair) == 2:
        remaining = {n.id for n in pair} - scope.references - scope.excluded
        if len(remaining) == 1:
            scope.edit_base = next(iter(remaining))
    return scope


def current_scope(deps: Any) -> ExecutionScope:
    raw = getattr(deps, "latest_user_text", "") or getattr(deps, "goal", "") or ""
    saved = getattr(deps, "execution_scope", None)
    if saved and saved[0] == raw:
        return saved[1]
    scope = instruction_scope(raw)
    if ((getattr(deps, "turn_binding", None) or {}).get("candidate") or {}).get("confirm_only"):
        scope.read_only = True
    scope.focused = set(getattr(deps, "selected_node_ids", ()) or getattr(deps, "focused_node_ids", ()) or ())
    titles = getattr(getattr(deps, "aliases", None), "id_to_title", {})
    _bind_turns(scope, titles, scope.focused, raw)
    if hasattr(deps, "execution_scope"):
        deps.execution_scope = (raw, scope)
    return scope


def verify_text_edit(scope: ExecutionScope, node: Any, operation: dict[str, Any]) -> None:
    """Protect unrequested lines in a multiline copy edit, including whole-body replacements."""
    if node.node_type != "text":
        return
    match = _COPY_EDIT.search(scope.text)
    if not match:
        return
    data = operation.get("text")
    if data is None:
        data = operation.get("content")

    if data is not None:
        from app.agents.copy_scope import verify_body_change

        verify_body_change(
            str((node.output or {}).get("text") or ""),
            str(data),
            number(match[1]) - 1 if match[1] else None,
            by_line=match[0].endswith("行"),
        )
