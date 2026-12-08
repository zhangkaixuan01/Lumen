"""Progressive on-demand Skill parameter cards (replaces redundant specialist LLMs)."""

from __future__ import annotations

SKILL_INDEX_LINES = (
    "可用按需参数规范卡（仅在涉及以下精细生成/后期工坊/排版任务前调用 "
    "`load_skill(name)` 查阅，日常简单任务无需调用）：\n"
    "- `image_edit`: 图像生成、组图连出(sequential)、网格切图/裁剪/多角度/重打光/智能消除(image_process/multi_angle/relight/erase)规范\n"
    "- `video_motion`: 视频首尾帧/音驱口型/参考槽位互斥铁律、抽帧(extract_video_frame)、续写(extend_video)与剪辑烧录(video_clip)规范\n"
    "- `audio_voice`: 旁白配音、看图配乐(Seed Audio 1.0)、音频裁剪淡入淡出与字幕提取(audio_clip)规范\n"
    "- `storyboard`: 制片圣经(upsert_production_bible)、角色锚点、多轨转场粗剪(export_rough_cut)与存模板规范\n"
    "- `layout`: 多模式专业排版(storyboard/ab_compare/moodboard/scenes)、审片钉色与批注回复规范"
)

SKILL_CARDS: dict[str, str] = {
    "image_edit": (
        "【Skill · image_edit 图像生成、套图连出与工坊精修规范】\n"
        "- 可选图像模型 (`model` 字段，须带 `volcengine:` 前缀；省略时系统按出片档位智能分层)：\n"
        '  - `"volcengine:doubao-seedream-5-5-261028"`'
        "（Seedream 5.5，适合角色三视图设定卡、多图参考一致性、图层拆解与精修，约 ¥0.25）\n"
        '  - `"volcengine:doubao-seedream-5-0-pro"`（Seedream 5.0 Pro，电影质感精修，约 ¥0.25）\n'
        '  - `"volcengine:doubao-seedream-5-0-flash"`'
        "（Seedream 5.0 Flash，**适合批量分镜草稿与多候选抽卡，低成本极速出图**，约 ¥0.16）\n"
        "- `generate` 参数 (`params`) 支持：\n"
        '  - `ratio`: `"1:1" | "16:9" | "9:16" | "4:3" | "3:4" | "3:2" | "2:3" | "4:5" | "21:9"`'
        '（默认 `"16:9"`，底层自动转换为火山 Seedream 精确像素尺寸）\n'
        '  - `size`: `"1K"`（快速草图）| `"2K"`（默认，约 ¥0.25）| `"4K"`（高精度印刷海报，约 ¥0.35）\n'
        "  - `transparent_bg`: `true`（仅抠图/透明底 PNG 元素时开启）\n"
        "  - `layer_decomposition`: `true`（Seedream 5.5 精细图层拆解模式，适合需要分层编辑的海报）\n"
        '  - **Seedream 5.5 组图超能力**：`sequential_image_generation: "auto"`'
        "（在提示词中写清「生成一组 4~8 张连贯的角色三视图/表情包/分镜套图」，"
        "可一次直出画风光影完全锁定的多格或连贯套图！）\n"
        "- `generate` 项级绑定：单个 `items` 元素支持传 `character_ids: [card_id, ...]` 显式锁定本镜出镜角色锚点。\n"
        "- 画布图像工坊 `canvas_ops` (`image_process` 与视觉工坊操作)：\n"
        '  - 宫格切图：`{op:"image_process", target, mode:"split_grid", grid:"2x2"|"3x3"|"4x4", refs?}`'
        "（将九宫格/四宫格设定表或分镜表无损切分为独立子图节点，直接用作各镜头首帧或参考图！）\n"
        '  - 局部裁剪：`{op:"image_process", target, mode:"crop", crop_pct:{x,y,w,h}, save_as_new?, ref?, title?}`\n'
        '  - 尺寸缩放：`{op:"image_process", target, mode:"resize", target_size:{w,h}, save_as_new?, ref?, title?}`\n'
        '  - 多角度/重打光/智能消除/抠图：`{op:"multi_angle", target, angle?|yaw_deg?|pitch_deg?|shot_scale?, prompt?, ref?}`（保持主体换机位视角）、'
        '`{op:"relight", target, lighting?|light_style?|direction?|warmth?, prompt?, ref?}`（保留构图重塑光影色温）、'
        '`{op:"erase", target, mask_url?|mask_bbox_pct?|region_norm?, prompt?, ref?}`（无痕消除画面杂物/水印）、'
        '`{op:"cutout", target, prompt?, ref?}`（透明底主主体抠图）。\n'
        '- 参考图修图/融合：用 `connect` (`{op:"connect", source, target, slot:"reference"}`) '
        "将参考图连到目标图节点，提示词写清「保留原图主体五官与构图结构，仅将背景/光影替换为……」。\n"
        '- 定向审图：用 `inspect(targets=[...], detail="image", version=N, '
        'question="核查手部/文字/@角色一致性")` 复查细节。'
    ),
    "video_motion": (
        "【Skill · video_motion 视频运镜、多模态槽位互斥铁律与剪辑抽帧规范】\n"
        "- 可选视频模型 (`model` 字段，须带 `volcengine:` 前缀；省略时系统按出片档位智能分层)：\n"
        '  - `"volcengine:doubao-seedance-2-5-260628"`'
        "（Seedance 2.5，适合多模态全能参考、音画同步对口型与 1080p 高清终稿）\n"
        '  - `"volcengine:doubao-seedance-2-5-flash"`'
        "（Seedance 2.5 Flash，**适合分镜批量试拍与首轮动态预览，成本约 6 折且速度翻倍**）\n"
        '  - `"volcengine:doubao-seedance-2-0"`（Seedance 2.0，经典稳定首尾帧）\n'
        "- `generate` 参数 (`params`) 支持：\n"
        "  - `duration`: 整数 `4 ~ 12` 秒，推荐 `5`（默认，约 ¥2.5）或 `10`（约 ¥4.8）；"
        "超过 12 秒拆为多个相连镜头节点！\n"
        '  - `ratio`: `"16:9" | "9:16" | "1:1" | "4:3" | "3:4" | "21:9"`\n'
        '  - `resolution`: `"480p" | "720p" | "1080p"`（`is_draft: true` 强制 `480p` 约 ¥1.0，适合低成本试动态）\n'
        '  - `video_mode`: `"reference"`（多图锁脸+音驱融合，默认）| `"first_last"`（精准首尾帧控制）| '
        '`"edit"`（参考上游视频改画面）| `"extend"`（参考上游视频续写镜头）\n'
        "  - `generate_audio`: `true`（默认自动生成同步环境音/音效） | `camera_fixed`: `true`（固定机位）\n"
        "- 显式连线槽位 `connect(..., slot=...)` 与 **Seedance 2.5 隐藏超能力**：\n"
        '  - `{op:"connect", source, target, '
        'slot:"first_frame" | "last_frame" | "reference" | "audio_drive" | "video_ref"}`\n'
        '  - `slot="audio_drive"`：将上游人声配音或卡点 BGM 连入视频节点'
        "（底层注入 `reference_audios` 实现原生口型对口型/节拍卡点驱动！）\n"
        '  - `slot="video_ref"`：配合 `video_mode="edit" | "extend" | "reference"` 注入参考视频运镜或续写动作。\n'
        "- **⚠️ 严格互斥铁律（违反必报错）**：\n"
        '  - `video_mode="first_last"`（含 `first_frame` / `last_frame` 槽位）**严禁**同时混用 '
        '`slot="reference"` 参考图或 `slot="audio_drive"` 音频驱动！\n'
        "  - 在 `first_last` 模式下，`@角色名` 仅自动注入纯文本外貌特征（请先把角色画进首帧/尾帧关键帧图里）；\n"
        '  - 若需「多张角色参考图锁脸 + `audio_drive` 配音对口型」同时生效，必须使用 `video_mode="reference"`！\n'
        "- 视频后期工坊 `canvas_ops`：\n"
        '  - 分镜拉片拆解与复刻骨架：`{op:"video_breakdown", target, max_shots?:8, '
        'sensitivity?:"auto"|"fine"|"coarse", adaptation_hint?, '
        "include_replication_skeleton?:true, connect_original_frame_to_replica?:false, "
        "group_title?, ref?}`"
        "（AI 语义切镜 + FFmpeg 磁吸精准抽首帧 + 拆解每镜景别运镜提示词，并一键铺设待出片复刻骨架！）\n"
        '  - 精准抽帧：`{op:"extract_video_frame", target, which:"last"|"first"|"timestamp", '
        "timestamp_sec?, ref?, title?, placement?}`"
        '（用 `which:"last"` 抽取上一镜真实尾帧作为下一镜 `slot:"first_frame"` 首帧，实现无缝接戏！）\n'
        '  - 视频续写：`{op:"extend_video", target, prompt?, duration?, ratio?, ref?, title?}`'
        "（自动抽尾帧创建图片节点并派生下一段 `video_mode=\"first_last\"` + `slot=\"first_frame\"` 续写视频节点；"
        "切勿再对其叠加 `reference` 或 `audio_drive` 连线！）\n"
        '  - 剪辑与烧录字幕：`{op:"video_clip", target, mode:"trim"|"split"|"burn_subtitles", '
        "start_sec?, end_sec?, split_count?, subtitle_target?, save_as_new?, ref?, title?}`"
        "（`save_as_new:true` 派生新节点保留原片；可切除尾帧崩坏拖尾、分段或烧录 SRT 字幕）\n"
        "- `generate` 项级绑定：可传 `character_ids: [card_id, ...]` 显式指定该镜锁脸角色（`first_last` 下仅注文本特征）。\n"
        '- 视频审片：用 `inspect(targets=[...], detail="keyframes")` 查看 4~6 帧时间戳胶片，'
        '用 `detail="timeline"` 核查真实时长与音轨。'
    ),
    "audio_voice": (
        "【Skill · audio_voice 配音、看图配乐与音频后期规范】\n"
        '- 可选音频模型 (`model`)：`"volcengine:seed-audio-1.0"`（Seed Audio 1.0，默认音乐/配音/音效，约 ¥0.08）\n'
        "- `generate` 参数 (`params`) 支持：\n"
        '  - `purpose`: `"voice"`（旁白/角色台词）| `"music"`（氛围配乐/BGM）| `"sfx"`（环境音效）\n'
        '  - `voice_id`: 可选豆包精品音色 ID（如女声 `"zh_female_cancan_mars_bigtts"` 温柔灿灿、'
        '`"zh_female_shuangkuaisisi_mars_bigtts"` 爽快思思；'
        '男声 `"zh_male_chunhou_mars_bigtts"` 醇厚旁白、'
        '`"zh_male_yangguangqingnian_mars_bigtts"` 阳光青年；'
        "若上游连了参考音频则自动音色克隆，勿同时传 `voice_id`）\n"
        '  - `format`: `"wav"`（默认）或 `"mp3"` | `speed_ratio`: `0.5 ~ 2.0`（默认 `1.0`）| '
        "`volume_ratio`: `0.5 ~ 2.0` | `pitch`: `-12 ~ 12`\n"
        "  - `subtitles`: `true` 时，生成完成后自动提取语音时间轴并派生连线「音频字幕 (SRT)」节点。\n"
        "- **Seed Audio 1.0 看图配乐超能力**：\n"
        '  - 将关键帧/情绪板图像节点 `connect` 到 `purpose="music"` 的音频节点'
        '（`{op:"connect", source:图像别名, target:配乐别名, slot:"reference"}`），'
        "底层自动识别画面光影冷暖、场景张力与情绪氛围生成契合画面的原生配乐！\n"
        "- 音频后期工坊 `canvas_ops` (`audio_clip`)：\n"
        '  - 裁剪与响度均衡：`{op:"audio_clip", target, mode:"process", start_sec?, end_sec?, '
        "fade_in_sec?, fade_out_sec?, volume_gain_db?, normalize_loudness?, save_as_new?, ref?, title?}`\n"
        '  - 补提时间轴字幕：`{op:"audio_clip", target, mode:"extract_subtitles", ref?, title?}`'
        "（为已有配音/上传人声提取 SRT 字幕节点）\n"
        "- 配音提示词直接写干净的口播台词正文，勿混入导演旁注；"
        '合成前可用 `inspect(..., detail="timeline")` 校验音画时长对齐。'
    ),
    "storyboard": (
        "【Skill · storyboard 全片制片圣经、多镜头串联与多轨粗剪规范】\n"
        "- **立项第一步：固化全片制片圣经 (`upsert_production_bible`)**：\n"
        '  - 调用 `canvas_ops([{op:"upsert_production_bible", scope?:"canvas"|"project", '
        'default_ratio:"9:16", visual_style:"...", negative_constraints:"...", audio_pacing:"..."}])`'
        '（跨集/多画布项目传 `scope:"project"` 共享至项目文件夹）；'
        "圣经常驻黑板 Zone 4，确保全片多镜色调、镜头语言与审美禁区前后如一。\n"
        "- **角色/资产锚点固化 (`upsert_character_card`)**：\n"
        '  - 先用 Seedream（可开启 `sequential_image_generation:"auto"` 出三视图设定表）生成核心定妆图，'
        '满意后调用 `canvas_ops([{op:"upsert_character_card", name:"角色名", scope:"project"|"canvas", '
        "source_node_ids:[定妆图别名], description:..., negative_prompt:..., voice_id:...}])`；"
        "后续提示词写 `@角色名` 或在 `generate` 单项传 `character_ids:[...]` 自动注入锁脸参考与绑定音色。\n"
        "- **文本分镜与无缝接戏**：\n"
        '  - 文本分镜节点由 `create_node(..., node_type:"text", text=...)` 写明景别、动作、运镜、台词与时长；\n'
        '  - 连续动作长镜头可用 `extract_video_frame(which="last")` 抽上一镜尾帧连入下一镜 `slot="first_frame"`。\n'
        "- **升级版多轨转场粗剪 (`export_rough_cut`)**：\n"
        '  - `{op:"export_rough_cut", ref?, video_targets:[...], group?, audio_target?, bgm_target?, '
        'bgm_volume_db?:-12.0, clip_audio_mode?:"duck"|"keep"|"mute", subtitle_target?, '
        'ratio?:"auto"|"16:9"|"9:16"|"1:1", transition?:"cut"|"fade", resolution?:"720p"|"1080p", title?}`\n'
        '  - `clip_audio_mode` 控制视频片段原声去留（默认 `"duck"` 遇配音自动避让，有独立配音替声时常用 `"mute"`，保留完整环境声用 `"keep"`）；'
        '支持人声主音轨 (`audio_target`) + 背景配乐轨 (`bgm_target` 自动压限混音) + `ratio:"auto"` 自适应画幅！\n'
        "- **沉淀工作流模板 (`save_template`)**：\n"
        '  - `{op:"save_template", name:"模板名称", description:"...", targets?:[...], group?}` '
        "将成熟管线保存为可复用模板。"
    ),
    "layout": (
        "【Skill · layout 画布空间排版、审片标记与协作批注规范】\n"
        "- 分组规范：同一场次/方案的 2 个及以上节点优先用 `group` 打组并起清晰中文组名"
        "（如「第一场 · 雨夜街头」「方案 A · 胶片暖调」），组色可选 `slate | blue | emerald | amber | violet | rose`；"
        '分组不可嵌套，跨组重组传 `{op:"group", targets:[...], regroup:true}`，'
        '新建或放置独立汇总节点避开包围组时传 `outside_group: true`。\n'
        "- 专业排版模式 `auto_layout`：\n"
        '  - `{op:"auto_layout", mode:"flow" | "grid" | "row" | '
        '"storyboard" | "ab_compare" | "moodboard" | "scenes", targets?:[], group?}`\n'
        '  - `"flow"`：按上下游连线拓扑从左到右分层对齐；\n'
        '  - `"storyboard"`：按分镜序号将「脚本 -> 关键帧 -> 视频 -> 配音/字幕」整齐成行成列排布；\n'
        '  - `"ab_compare"`：多候选方案并排对照矩阵，便于用户比稿选片；\n'
        '  - `"moodboard"`：紧凑美学参考图墙；`"scenes"`：多场次分组宏观间距规整；`"grid" / "row"`：通用网格或横排。\n'
        "- 审片色标与团队批注闭环：\n"
        '  - `pin`: `{op:"pin", targets:[...], pin_colors:[...]}`'
        "（`emerald`=已确认、`amber`=待确认、`blue`=参考、`purple`=精选、`rose`=需修改）；\n"
        '  - `reply_comment`: `{op:"reply_comment", comment_id, text:"已按批注调整光影...", resolve?:true}` '
        '直接回复协作者批注串并可同步标记已解决（或单独调用 `{op:"resolve_comment", comment_id}`）。'
    ),
}


def get_skill_card(name: str) -> str:
    return SKILL_CARDS.get(name, f"未知技能卡 `{name}`。可选：{', '.join(SKILL_CARDS)}。")
