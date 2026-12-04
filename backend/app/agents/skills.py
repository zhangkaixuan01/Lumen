"""Progressive on-demand Skill parameter cards (replaces redundant specialist LLMs)."""

from __future__ import annotations

SKILL_INDEX_LINES = (
    "可用按需参数规范卡（仅在涉及以下精细生成/排版任务前调用 `load_skill(name)` 查阅，日常简单任务无需调用）：\n"
    "- `image_edit`: 图像生成、参考图融合、局部修图/抠图/扩图/换光影参数规范\n"
    "- `video_motion`: 视频文生/图生/首尾帧/运镜/时长/草稿模式参数规范\n"
    "- `audio_voice`: 旁白配音、音色、语速音量音调、自动字幕与配乐参数规范\n"
    "- `storyboard`: 多镜头分镜脚本、角色一致性与镜头拆分规范\n"
    "- `layout`: 复杂画布分区、打组命名、分层流程排版与审美对齐规范"
)

SKILL_CARDS: dict[str, str] = {
    "image_edit": (
        "【Skill · image_edit 图像生成与精修规范】\n"
        "- `generate` 参数支持：\n"
        '  - `ratio`: `"1:1" | "16:9" | "9:16" | "4:3" | "3:4" | "3:2" | "2:3" | "4:5" | "21:9"`'
        "（默认 `\"16:9\"`，底层自动转换为火山 Seedream 精确像素尺寸）\n"
        '  - `size`: `"1K"`（快速草图）| `"2K"`（默认，约 ¥0.25）| `"4K"`（高精度印刷海报，约 ¥0.35）\n'
        "  - `transparent_bg`: `true`（仅抠图/透明底 PNG 元素时开启）\n"
        "  - `layer_decomposition`: `true`（Seedream 5.5 精细图层拆解模式，适合需要分层编辑的海报）\n"
        "- 提示词写法：主体姿态 + 构图景别 + 光影色温 + 材质细节 + 画风镜头；避免堆砌空洞词（「高清、杰作」）。\n"
        "- 参考图修图/融合：用 `connect` 将参考图节点连到目标图节点（或在 `generate` 设 `depends_on`），"
        "系统自动保序注入上游参考图并将本地图片安全编码传输；"
        "提示词写清「保留原图主体与结构，仅将背景/光影替换为……」。"
    ),
    "video_motion": (
        "【Skill · video_motion 视频与运镜规范】\n"
        "- `generate` 参数支持：\n"
        "  - `duration`: 整数 `4 ~ 12` 秒，推荐 `5`（默认，约 ¥2.5）或 `10`（约 ¥4.8）；"
        "超过 12 秒请拆为多个相连镜头节点！\n"
        '  - `ratio`: `"16:9" | "9:16" | "1:1" | "4:3" | "3:4" | "21:9"`\n'
        '  - `resolution`: `"480p" | "720p" | "1080p"`'
        "（`is_draft: true` 时强制 `480p` 约 ¥1.0，适合先低成本看动态效果）\n"
        '  - `video_mode`: `"reference"`（参考图/多模态融合，默认）| '
        '`"first_last"`（上游连入 1~2 张图片时，按连线顺序第 1 张作首帧、第 2 张作尾帧）| '
        '`"edit"`（参考上游视频改画面）| `"extend"`（参考上游视频续写镜头）\n'
        "  - `generate_audio`: `true`（默认自动生成同步环境音/音效）\n"
        "  - `camera_fixed`: `true`（固定机位不运镜时开启，默认 `false`）\n"
        "- 提示词写法：聚焦「主体动作变化 + 运镜方式（推进/环绕/摇镜/跟拍）+ 光影节奏」，避免冗长静态描写。"
    ),
    "audio_voice": (
        "【Skill · audio_voice 配音、字幕与配乐规范】\n"
        "- `generate` 参数支持：\n"
        '  - `purpose`: `"voice"`（旁白/角色配音）| `"music"`（氛围配乐/BGM）| `"sfx"`（环境音效）\n'
        "  - `voice_id`: 可选豆包精品音色 ID（如女声 `\"zh_female_cancan_mars_bigtts\"` 温柔灿灿、"
        '`"zh_female_shuangkuaisisi_mars_bigtts"` 爽快思思；'
        '男声 `"zh_male_chunhou_mars_bigtts"` 醇厚旁白、'
        '`"zh_male_yangguangqingnian_mars_bigtts"` 阳光青年；'
        "若上游连了参考音频则自动音色克隆，勿同时传 `voice_id`）\n"
        '  - `format`: `"wav"`（默认）或 `"mp3"`\n'
        "  - `speed_ratio`: `0.5 ~ 2.0`（默认 `1.0`，舒缓旁白用 `0.9`，快节奏广告用 `1.1`）\n"
        "  - `volume_ratio`: `0.5 ~ 2.0`（默认 `1.0`）\n"
        "  - `pitch`: `-12 ~ 12`（默认 `0`）\n"
        "  - `subtitles`: `true` 时，生成完成后自动提取真实语音时间轴，"
        "在右侧避让空位派生并连线一个「音频字幕 (SRT)」节点。\n"
        "- 配音提示词直接写干净的口播台词正文，不要混入导演旁注"
        "（若未配置豆包语音 Key，系统将自动回退使用 DeepSeek TTS `stella` 女声 / `tide` 男声合成 WAV）。"
    ),
    "storyboard": (
        "【Skill · storyboard 多镜头分镜规范】\n"
        "- 文本分镜节点直接由你在 `canvas_ops.create_node(..., text=...)` 写好正文（无需再调文本生成模型），"
        "结构包含：镜头编号、景别、主体与动作、光影色调、旁白台词与时长。\n"
        "- 为保持角色/视觉一致性：先建 1 个「核心视觉设定/首帧」图像节点，出图后可调用 "
        '`canvas_ops([{op:"upsert_character_card", name:"角色名", scope:"project"|"canvas", '
        "source_nodes:[定妆图别名], description:..., voice_id:...}])` 固化角色资产卡"
        "（后续提示词写 `@角色名` 自动注入锁脸参考图与绑定音色），"
        "或将分镜节点 `connect` 到上游参考图并用 `depends_on` 串联。\n"
        "- 多镜视频生成完毕后，可调用 "
        '`canvas_ops([{op:"export_rough_cut", video_targets:[...], audio_target?, subtitle_target?, title?}])` '
        "一键拼接合成带配音与字幕的粗剪成片 MP4 节点。"
    ),
    "layout": (
        "【Skill · layout 画布空间组织与排版规范】\n"
        "- 同一主题/方案的 2 个及以上节点，优先用 `group` 打组并起简洁中文组名"
        "（如「方案 A · 胶片暖调」「第一幕分镜」），组色可选 `slate | blue | emerald | amber | violet | rose`。\n"
        "- 分组不可嵌套，已在组内的节点不可直接编入新组（黑板 L1 已标注每个节点的 `[组:...]` 归属）。\n"
        '- 有清晰上下游连线的流程用 `auto_layout(mode="flow")`；'
        '多方案对比图集用 `auto_layout(mode="grid")`；线性横排用 `auto_layout(mode="row")`。'
    ),
}


def get_skill_card(name: str) -> str:
    clean = (name or "").strip().lower()
    if clean in SKILL_CARDS:
        return SKILL_CARDS[clean]
    return f"未找到技能卡「{name}」。可用技能卡：{', '.join(SKILL_CARDS.keys())}。"
