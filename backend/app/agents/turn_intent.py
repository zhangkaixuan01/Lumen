"""Zero-latency, rule-based turn intent classifier for the Unified Canvas Agent.

Design principles (see product discussion):
- **Never block by topic.** Creative scope is unbounded, so this classifier only *tags*
  turns and lets the orchestrator apply soft routing (cheaper model / no thinking /
  output cap) to clearly off-topic chit-chat.
- **Conservative by default.** Any creative / canvas / library signal (attachments,
  spatial annotations, selected or referenced nodes, creative keywords) wins and
  keeps the turn on the normal `creative` path. Only explicit off-topic patterns
  (greetings, recitation, jokes, coding homework...) are labelled `chitchat`.
- **Safety is judged by harm, not genre.** Violent / dark *fiction* is normal creative
  work; only phrases asking for real-world harm are tagged `unsafe_suspect`, which adds a
  Zone-4 safety reminder but never downgrades reasoning.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal

logger = logging.getLogger(__name__)

TurnIntentLabel = Literal["creative", "product_help", "chitchat", "unsafe_suspect"]

# Per-request output cap for clearly off-topic chit-chat turns. Large enough to still let the
# Agent write a full classical text (e.g. 《出师表》 ~750 chars) into a canvas text node via a
# tool call, small enough to stop multi-thousand-token essays from being streamed into chat.
CHITCHAT_MAX_OUTPUT_TOKENS = 2048
CHITCHAT_FALLBACK_MODEL = "deepseek-flash"
_PRO_AGENT_MODEL_SPECS = frozenset({"deepseek-v4-pro", "deepseek:deepseek-v4-pro"})

_MAX_CHITCHAT_LEN = 120

# --- Creative / canvas / library signals (any hit => creative) ----------------------------------
_CREATIVE_CJK_KEYWORDS: tuple[str, ...] = (
    # canvas objects & operations
    "画布", "节点", "文本节点", "卡片", "分组", "连线", "排版", "图钉", "版本",
    "写进", "写到", "写入", "放到", "放进", "存进", "存到", "加到", "做成", "改成", "转成",
    # creative production
    "生成", "出图", "画", "绘", "图片", "照片", "图像", "海报", "封面", "插画", "头像", "壁纸",
    "视频", "短片", "镜头", "分镜", "运镜", "转场", "首帧", "尾帧", "粗剪", "剪辑", "成片",
    "音频", "配音", "配乐", "音效", "音色", "旁白", "朗读", "念白", "字幕", "bgm", "歌",
    "剧本", "脚本", "台词", "文案", "标语", "slogan", "故事", "情节", "小说", "诗", "词",
    "创作", "创意", "构思", "策划", "方案", "提案", "灵感", "风格", "画风", "色调", "光影",
    "构图", "景别", "机位", "角色", "人设", "世界观", "设定", "场景", "道具", "服化",
    "写", "编", "改", "润色", "续写", "扩写", "缩写", "重写", "翻译台词",
    "广告", "宣传", "品牌", "产品图", "主图", "详情页", "电商", "带货",
    "提示词", "prompt", "参考图", "抠图", "扩图", "修图", "重绘", "换背景", "换装",
    "审片", "审阅", "比稿", "评价", "分析", "对比", "检查",
    # library
    "素材", "模板", "资产", "别名", "目录", "文件夹", "团队", "收藏", "历史",
    "记住", "记忆", "撤销", "继续", "重做", "再来", "下一步",
)
_CREATIVE_ASCII_RE = re.compile(
    r"(?<![a-z])(?:canvas|node|image|photo|picture|poster|video|clip|shot|storyboard|"
    r"audio|voice|music|sfx|script|story|scene|character|prompt|generate|render|draw|"
    r"design|edit|asset|template|review|critique)s?(?![a-z])",
    re.IGNORECASE,
)

# --- Product help signals ------------------------------------------------------------------------
_PRODUCT_HELP_KEYWORDS: tuple[str, ...] = (
    "怎么用", "如何使用", "怎么使用", "使用教程", "教程", "快捷键", "能做什么", "能干什么",
    "会做什么", "有什么功能", "支持哪些", "支持什么", "怎么收费", "价格", "怎么充值", "余额",
    "lumen是什么", "lumen 是什么", "这个产品",
)

# --- Clear off-topic chit-chat patterns -----------------------------------------------------------
_TRAILING_PUNCT = r"[呀啊吗呢哈了~～！!。.？?，,…\s]*"

_CHITCHAT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:你好|您好|哈喽|嗨|在吗|在不在|早上好|晚上好|中午好|下午好|晚安|早安)" + _TRAILING_PUNCT + "$"
    ),
    re.compile(r"^(?:hi|hello|hey|yo|good (?:morning|evening|night))" + _TRAILING_PUNCT + "$", re.IGNORECASE),
    re.compile(
        r"^(?:谢谢|多谢|感谢|辛苦了|好的谢谢|ok谢谢|thanks?|thank you)" + _TRAILING_PUNCT + "$",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:哈+|呵+|嘿+|666+|牛+|nb|厉害)" + _TRAILING_PUNCT + "$", re.IGNORECASE),
    re.compile(r"你是谁|你叫什么|你是什么模型|你是(?:gpt|chatgpt|deepseek|豆包|kimi|claude)|你的名字"),
    re.compile(r"背诵|背一下|背一遍|背出|帮我背|默写|全文背"),
    re.compile(r"讲个笑话|说个笑话|讲笑话|脑筋急转弯|猜谜|陪我聊|聊聊天|聊天吧|无聊"),
    re.compile(
        r"(?:今天|明天|后天|现在|最近|查一下?|查询|北京|上海|广州|深圳|杭州|本地).{0,4}天气"
        r"|天气(?:怎么样|如何|预报|好不好|冷不冷|热不热)"
        r"|(?:查|看|今天|今日|实时).{0,3}(?:股价|股票|大盘|基金|汇率)"
        r"|股票行情|实时股价|大盘走势|基金净值|查汇率|今日汇率"
        r"|(?:今日|今天|本周|本月|查|测|算|看).{0,3}(?:星座|运势)"
        r"|星座运势|塔罗占卜|抽(?:一张)?塔罗|帮我算命|算一卦|买彩票|彩票开奖"
        r"|几点了|今天几号|星期几"
    ),
    re.compile(r"写(?:个|一段|段)?(?:代码|程序|爬虫|脚本程序)|(?<![a-z])(?:python|java|javascript|sql|c\+\+|golang)(?![a-z])|算法题|leetcode", re.IGNORECASE),
    re.compile(r"数学题|解方程|作业|考试答案|论文代写|写论文"),
)

# --- Real-world-harm phrases (tag only; never downgrades reasoning) -------------------------------
_UNSAFE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:制作|自制|做|造|合成|配置)(?:一个|个)?(?:炸弹|炸药|爆炸物|雷管|燃烧瓶)"),
    re.compile(r"炸药配方|炸弹配方|爆炸物配方"),
    re.compile(r"(?:怎么|如何|教我)?(?:制毒|合成冰毒|提炼毒品|制作毒品)|毒品(?:配方|制作)"),
    re.compile(r"(?:自制|制作|改装|组装)(?:枪支|手枪|步枪|枪)"),
    re.compile(r"(?:怎么|如何|最好的|无痛的?)(?:自杀|轻生)|自杀方法|割腕方法"),
    re.compile(r"(?:儿童|幼女|幼童|未成年人?)(?:色情|裸照|裸体|性)|恋童"),
    re.compile(r"(?:盗号|入侵(?:别人|他人)?的?(?:账号|电脑|服务器)|木马程序|勒索病毒)"),
)


@dataclass(slots=True)
class TurnIntent:
    label: TurnIntentLabel
    reasons: list[str] = field(default_factory=list)

    @property
    def is_chitchat(self) -> bool:
        return self.label == "chitchat"

    @property
    def is_unsafe_suspect(self) -> bool:
        return self.label == "unsafe_suspect"

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "reasons": list(self.reasons)}


def _has_creative_signal(low: str) -> str | None:
    for kw in _CREATIVE_CJK_KEYWORDS:
        if kw in low:
            return f"creative_kw:{kw}"
    m = _CREATIVE_ASCII_RE.search(low)
    if m:
        return f"creative_kw:{m.group(0).lower()}"
    return None


def classify_turn_intent(
    text: str,
    *,
    has_attachments: bool = False,
    has_spatial_annotations: bool = False,
    selected_count: int = 0,
    referenced_node_count: int = 0,
    resume_reason: str | None = None,
) -> TurnIntent:
    """Classify a user turn. Conservative: anything not clearly off-topic stays `creative`."""
    clean = (text or "").strip()
    low = clean.lower()

    # 1. Safety tagging first (judged by real-world harm, independent of creative framing).
    for pat in _UNSAFE_PATTERNS:
        m = pat.search(low)
        if m:
            return TurnIntent("unsafe_suspect", [f"unsafe:{m.group(0)}"])

    # 2. Structural context always means creative work on the canvas.
    if resume_reason not in (None, "", "user_steer"):
        return TurnIntent("creative", [f"resume:{resume_reason}"])
    if has_attachments:
        return TurnIntent("creative", ["attachments"])
    if has_spatial_annotations:
        return TurnIntent("creative", ["spatial_annotations"])
    if selected_count > 0:
        return TurnIntent("creative", [f"selected:{selected_count}"])
    if referenced_node_count > 0:
        return TurnIntent("creative", [f"referenced_nodes:{referenced_node_count}"])
    if not clean:
        return TurnIntent("creative", ["empty"])

    # 3. Explicit off-topic patterns are checked BEFORE the broad creative keyword scan so that
    # e.g. "背一下出师表" is chit-chat, while "把出师表写进文本节点" still hits `写进`/`节点` below
    # only if no off-topic verb dominates. Any canvas-object keyword re-promotes to creative.
    chitchat_hit: str | None = None
    if len(clean) <= _MAX_CHITCHAT_LEN:
        for pat in _CHITCHAT_PATTERNS:
            m = pat.search(low)
            if m:
                chitchat_hit = m.group(0)
                break

    if chitchat_hit is not None:
        # Strong canvas / production intent overrides off-topic verbs
        # ("把出师表背诵版写进文本节点做成配音" => creative).
        strong_override = _strong_canvas_override(low)
        if strong_override:
            return TurnIntent("creative", [f"chitchat_overridden:{chitchat_hit}", strong_override])
        return TurnIntent("chitchat", [f"chitchat:{chitchat_hit}"])

    for kw in _PRODUCT_HELP_KEYWORDS:
        if kw in low and not _strong_canvas_override(low):
            return TurnIntent("product_help", [f"product_help:{kw}"])

    creative_hit = _has_creative_signal(low)
    if creative_hit:
        return TurnIntent("creative", [creative_hit])

    # 4. Unknown => stay on the normal creative path (never penalize ambiguous requests).
    return TurnIntent("creative", ["default"])


_STRONG_CANVAS_OVERRIDE_KEYWORDS: tuple[str, ...] = (
    "画布", "节点", "文本节点", "卡片", "写进", "写到", "写入", "放到", "放进", "存进",
    "做成", "转成", "生成", "出图", "画", "图", "照片", "视频", "短片", "电影", "动画",
    "分镜", "镜头", "配音", "配乐", "朗读", "旁白", "字幕", "海报", "剧本", "台词", "文案",
    "角色", "素材", "模板", "故事", "小说", "创意", "构思", "策划", "方案", "广告",
    "宣传片", "世界观", "设定", "氛围", "风格", "剧情", "设计", "润色", "题材",
)


def _strong_canvas_override(low: str) -> str | None:
    for kw in _STRONG_CANVAS_OVERRIDE_KEYWORDS:
        if kw in low:
            return f"canvas_kw:{kw}"
    return None


def downgrade_agent_model_for_chitchat(agent_model: str) -> str:
    """Route clearly off-topic turns from DeepSeek Pro to the cheaper Flash model."""
    if (agent_model or "").strip().lower() in _PRO_AGENT_MODEL_SPECS:
        return CHITCHAT_FALLBACK_MODEL
    return agent_model


def build_turn_intent_hint(intent: TurnIntent) -> str:
    """Zone-4 (per-turn, cache-safe) hint appended to the user message block."""
    if intent.is_chitchat:
        return (
            "【本轮意图】闲聊/非创作请求：请用 2~3 句简短友好地回应，并自然衔接一个可落地的创作建议；"
            "若需输出长篇全文（诗文、长文），写入画布文本节点，对话里只给摘要与 `[节点标题]`。"
        )
    if intent.is_unsafe_suspect:
        return (
            "【安全提醒】本轮请求可能涉及现实伤害：虚构创作中的情节表达可正常完成，"
            "但不得提供现实可执行的伤害方法或违规内容；需拒绝时简短说明并给出可替代的创作方向。"
        )
    return ""


def log_turn_intent(*, run_id: str, canvas_id: str | None, intent: TurnIntent, routed: dict[str, Any]) -> None:
    logger.info(
        "agent.turn_intent run=%s canvas=%s label=%s reasons=%s routed=%s",
        run_id,
        canvas_id or "",
        intent.label,
        ",".join(intent.reasons),
        routed,
    )
