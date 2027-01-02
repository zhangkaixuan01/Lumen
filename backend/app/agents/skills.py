"""Progressive on-demand Skill parameter cards (replaces redundant specialist LLMs)."""

from __future__ import annotations

SKILL_INDEX_LINES = (
    "可用按需参数规范卡（仅在涉及以下精细生成/后期工坊/排版任务前调用 "
    "`load_skill(name)` 查阅，日常简单任务无需调用）：\n"
    "- `image_edit`: 图像生成(Seedream 5.x / 百炼 Qwen-Image 3.0 Pro & Wan 2.7)、交互编辑(<point>/<bbox>)/透明底/拆层、"
    "写实人像分场景锁脸合规、网格切图/裁剪/多角度/重打光/智能消除(image_process/multi_angle/relight/erase)规范\n"
    "- `video_motion`: 四厂视频引擎(Seedance 2.6~2.0 / 百炼 Wan 3.0 & Wan 2.2 S2V & HappyWan / "
    "可灵 Kling 3.0~4.5 / 海螺 MiniMax)能力边界、"
    "提示词方言隔离、槽位闸门/编辑延长、写实人像合规与抽帧剪辑(extract_video_frame/video_clip)规范\n"
    "- `audio_voice`: Seed Audio 1.5/1.0、百炼 CosyVoice/Qwen-VC 声音复刻、"
    "MiniMax Speech 2.8 副语言配音 & Music 3.0 词曲、"
    "画面→声音转写、分轨(separate)/翻配(dubbing)与音频裁剪(audio_clip)规范\n"
    "- `storyboard`: 制片圣经(upsert_production_bible)、"
    "角色卡增改删/跨画布复用(upsert/delete_character_card)、素材库与目录管理、模板改删、"
    "多轨粗剪建工程(export_rough_cut)与成片时间轴增量精剪/音效卡点(edit_timeline)规范\n"
    "- `layout`: 多模式专业排版(storyboard/ab_compare/moodboard/scenes)、审片钉色与批注回复规范"
)

SKILL_CARDS: dict[str, str] = {
    "image_edit": (
        "【Skill · image_edit 图像生成、交互编辑、透明底/拆层与工坊精修规范】\n"
        "- 换场景可用角色参考，局部改色用选中的实际版本作底图。‘再浅点’承接当前稿，明确重来才换原稿。"
        "仅点标或参考图只能近似保留，先说明并确认。审片先核对目标，再比主体、机位、文字和背景。"
        "像素变化可能来自未对齐或光照，不能据此断言只改了某物。底图和标题分卡时可在全屏审片试排，未合成。\n"
        "- 图片价格按本次模型、尺寸和张数读取审批预估，完成后按用量记录核对。不要承诺固定单价。\n"
        "- 模型 (`model`，须带 `<provider>:` 前缀；省略时按已配置密钥与档位智能分层)：\n"
        '  - `"volcengine:doubao-seedream-5-5-261028"`（5.5：4K/透明底/99层拆解/角色卡与最多14图一致性）\n'
        '  - `"volcengine:doubao-seedream-5-0-pro"`'
        '（5.0 Pro：上限 2K、独占 `optimize_prompt_options:{mode:"fast"}`）\n'
        '  - `"volcengine:doubao-seedream-5-0-flash"`（5.0 Flash：上限 2K、批量草稿极速低成本）\n'
        '  - `"dashscope:qwen-image-3.0-pro"`（百炼 Qwen-Image 3.0 Pro：中英长字排版/电商海报字体首选，'
        "上限 `2K`、最多 **3 张**参考图，仅需 `dashscope_api_key`，不支持透明底/拆层）\n"
        '  - `"dashscope:wan2.7-image-pro"`（百炼万相 Wan 2.7 Image Pro：`4K` 写实摄影质感与多主体一致性，'
        "最多 **4 张**参考图，仅需 `dashscope_api_key`，不支持透明底/拆层）\n"
        "- `params` 核心参数：\n"
        '  - `ratio`: `"1:1"|"16:9"|"9:16"|"4:3"|"3:4"|"3:2"|"2:3"|"4:5"|"21:9"`'
        '（默认 `"16:9"`）；原生支持 14 语种文字渲染（复杂中文海报优先 `qwen-image-3.0-pro` 或 `5.5`）。\n'
        '  - `size`: `"1K" | "1.5K" | "2K"(默认) | '
        '"4K"(仅 Seedream 5.5 与 Wan 2.7 Image Pro 支持，16:9 最高 3840×2160；5.0 Pro/Flash 与 Qwen-Image 上限 2K)`。\n'
        '  - `background`: `"opaque"`（多轮 RGB 编辑推荐，保一致性）| `"transparent"`'
        "（文生 RGBA 与普通 RGB 抠图**仅 5.5 支持**，5.0 仅限单张已带透明通道 PNG）。\n"
        "  - `layer_decomposition: true`：仅单张 `png/jpeg`、**禁传 `background`**、"
        "`size` 仅 `1K/1.5K/2K/auto`；5.5 最多 99 层且支持 "
        "`layer_decomposition_options:{max_images, text_recognition}`，5.0 最多 16 层且无 options。\n"
        "  - **多图/套图规范**：Seedream 5.x 单次生成 1 张（不支持 `sequential_image_generation`）；"
        "需画风一致的多镜/套图用 **5.5 多格宫格 + `split_grid`** 或 **并发多节点 + 角色卡**。\n"
        "- **交互编辑协议（5.0/5.5 通用）**：\n"
        "  - 严格按 Zone-4 `输入映射` 的 `图1/图2` 确定性编号指代参考图；\n"
        "  - `[0, 999]` 精准定位：点选 `<point>x y</point>`、框选 `<bbox>x1 y1 x2 y2</bbox>`；\n"
        "  - 跨图迁移：`将图1 <bbox>...</bbox> 的主体放到图2 <bbox>...</bbox>`；"
        "多主体编辑用双框选显式写「仅改框1，保持框2主体不变」；涂鸦标注图编修加「移除所有标注/涂鸦线条」。\n"
        "- **⚠️ 写实人像分场景铁律（严禁丢参考图盲抽假人）**：\n"
        "  - **场景 A · 从零原创虚拟角色拟入 Seedance**：须用**纯零图 Seedream T2I** 直出定妆原图"
        "（保 30 天同方舟账号白名单受信），勿对拟入 Seedance 的原创人脸做 "
        "I2I/局部重绘/`multi_angle`/`relight`/`split_grid`。\n"
        "  - **场景 B · 用户已上传/选中外部人物或萌娃图要求保样貌**：Seedream 生图正常支持外部人像 "
        '`connect(slot:"reference")` I2I 锁脸出新动作关键帧'
        "（**严禁偷偷丢掉用户参考图去盲抽陌生人 T2I**！用角色卡时画布仍须保持可见 `reference` 连线；"
        '原图为中远景时先 `image_process(mode:"crop")` 裁紧脸部特写做 `图1`，'
        "并显式锁死穿戴状态如 `连帽垂在脑后不戴帽`）；"
        "但外部人像及其 I2I 派生写实图入 Seedance 均会触发 `PrivacyInformation`（见 `video_motion` ④ 分流）。\n"
        '- `generate` 单项支持 `character_ids:[card_id,...]` 显式锁角；修图用 `connect(slot:"reference")`。\n'
        "- 图像工坊 `canvas_ops`：\n"
        '  - `{op:"image_process", target, mode:"split_grid"|"crop"|"resize", '
        'grid?:"2x2"|"3x3"|"4x4", crop_pct?, target_size?, save_as_new?, ref?, refs?, title?}`；\n'
        '  - `{op:"multi_angle"|"relight"|"erase"|"cutout", target, '
        "angle?|lighting?|mask_url?|mask_bbox_pct?|region_norm?, prompt?, ref?}`"
        "（`cutout` 自动走 5.5 透明抠图）；\n"
        '  - 定向审图：`inspect(targets=[...], detail="image", version=N, '
        'question="核查手部/文字/@角色一致性")`।'
    ),
    "video_motion": (
        "【Skill · video_motion 四厂视频模型边界、方言隔离、槽位闸门、2.6/2.5/2.0 铁律与人像合规】\n"
        "\n"
        "- 固定机位先列首末位置、保持项、运动风险和替代办法。审片问 keyframes 运动或匀速，"
        "区分主体、窗外、桌面和中段速度。端点及变化重心不能证明匀速，有遮挡或反光须说清不确定性。"
        "只要建议时每次提一个可检验变量，不重抽。\n"
        "### ① 模型与参数边界（务必认准黑板已配置引擎，严禁建无 Key 厂商节点）\n"
        '- `"volcengine:doubao-seedance-2-6-261215"`（2.6 影视旗舰，`quality` 档默认）：`duration` `4~30`s/`-1`，'
        "上限 **30图/10视/10音(总≤50)**，**`720p(默认)|1080p|4k(并发仅1)`（不支持 `480p` 与 `is_draft`）**。\n"
        '- `"volcengine:doubao-seedance-2-5-260628"`（2.5 旗舰）：`duration` `4~30`s/`-1`，'
        "上限 **30图/10视/10音(总≤50)**，`480p|720p(默认)|1080p|4k(并发仅1)`；"
        "支持 `is_draft:true` 480p 样片 → `draft_task_id` 升清 `1080p/4k`（升清禁带他参）；"
        '`output_format:"mp4"`(默认) / `"mov"`(浏览器不可播)。\n'
        '- `"volcengine:doubao-seedance-2-5-flash"`（2.5 Flash）：`4~30`s/`-1`，'
        "**10图/5视/5音(总≤20)**，**仅 `480p/720p`，无 `1080p/4k/is_draft`**。\n"
        '- `"volcengine:doubao-seedance-2-0"`（2.0 全模态）：`4~15`s/`-1`，'
        "**9图/3视/3音(总≤15)**，无 `mov/is_draft`，**禁纯音频或「文+音」**（须含≥1图或视频）。\n"
        "- **阿里云百炼万相**：\n"
        '  - `"dashscope:wan2.2-s2v"`（**数字人说话/唱歌口型直驱**，仅需 `dashscope_api_key`）：'
        "**严格 1 张人像 (`first_frame`/`reference`) + 1 段干声 (`audio_drive` ≤20s)**，`480p/720p`（无 `1080p`），"
        "**`prompt` 可留空**（音画直驱，禁连 `last_frame`/`video_ref`）；\n"
        '  - `"dashscope:wan3.0-video"` / `"dashscope:wan3.0-video-prime"`：'
        "`2~30`s/`-1`，**10图/5视/5音**（仅需百炼 Key）；\n"
        '  - `"dashscope:happywan"` / `"dashscope:happywan-prime"`：'
        "`2~45`s/`-1`（长片 31~45s 首选），50图/10视/10音（需百炼 Key+专属空间域名）。\n"
        '- **可灵 Kling（大动态动作爆发/武打追逐，画幅仅 `16:9|9:16|1:1`，`kling_mode:"std"|"pro"`）**：\n'
        '  - `"kling:kling-v3"`（`3~15`s，首尾帧 ≤2 图，0视/0音）& '
        '`"kling:kling-4.5-preview"`（`3~45`s 长镜大动态，首尾帧 ≤2 图）；\n'
        '  - `"kling:kling-v3-omni"`（`3~15`s，**≤7 图 + ≤1 `video_ref`**，0音；'
        "提示词**必须用 `<<<image_1>>>`/`<<<video_1>>>` 尖括号指代**）。\n"
        "- **海螺 MiniMax（细腻微表情演技特写）**：\n"
        '  - `"minimax:MiniMax-Hailuo-2.3"` / `"minimax:MiniMax-Hailuo-2.3-Fast"`：'
        "时长**仅 `6`s 或 `10`s**，`768p/1080p`"
        "（**`1080p` 强制锁 `6`s**），0视/0音；"
        "`Hailuo-2.3` 文生视频/单首帧 I2V ≤1 图，"
        "`Hailuo-2.3-Fast` **仅单首帧 I2V 1 图**（首尾帧/多参用 `MiniMax-H3`）；\n"
        '  - `"minimax:MiniMax-H3"`：`4~15`s，最高 `2k`，**4图/1视/1音**。\n'
        "- **共性**：**Seedance 全系 4 模型纯 T2V 均支持 `web_search: true`**；"
        "首尾帧建议同画幅防拉伸；`ratio` 含 `adaptive`（可灵仅三标准比例）、"
        "声音仅用 `generate_audio` 布尔值，明确无声时设 `false`（默认 `true`），不保证移除音轨；"
        '**禁用废弃参数 `camera_fixed`/`seed`/`frames`/`prompt_extend`/`service_tier="flex"`**'
        "（定机位写「固定机位」）。\n"
        "\n"
        "### ② 槽位、兼容性闸门、编辑五段与延长拓扑\n"
        '- 连线 `slot:"first_frame"|"last_frame"|"reference"|"audio_drive"|"video_ref"`；单项支持 `character_ids`。\n'
        '- **严格锁首尾帧 (`first_last`)**：2.5 锁 `ratio="adaptive"`，与全模态槽互斥。\n'
        "- **软首尾帧 (`reference`)**：分独立句写 `@图片1作为首帧。` / `@图片2作为尾帧。` + "
        "`其余参考图不改变首尾帧构图`（可叠角色图/音驱；注意 API `reference_image` 不强锁比例，"
        "`ratio` 须对齐首帧或 `adaptive`，严格锁比例仍用 `first_last`）；"
        "**⚠️ Seedance 2.5 Flash `TaskTypeMismatch` 防雷**：`reference` 模式叠 `audio_drive` 时，"
        "提示词**严禁写「@图片1作为首帧」**（会触发方舟任务类型分类器误判为 `first-frame-to-video` 报错），"
        "应改写为「保持 `@图片1` 中的人物与场景，随 `@音频1` 口型自然说话…」；"
        "多关键帧写「以图片1至图片N顺序作为关键帧」。\n"
        "- **画幅/时长兼容性闸门**：改画幅或时长差 `>0.3s`（非延长）"
        '**必须走 `video_mode="reference"`、禁写编辑动词**，并在目标句后紧跟 `请注意这不是视频编辑。`'
        "（真实 edit/extend 或无冲突严禁加此句！）。\n"
        "- **素材正反职责 & 未采用素材**：每个启用素材写清「用什么+不用什么」；"
        "已连入但不用的编号显式写入 `【未采用素材】@图片X未参与本任务…` 防串戏。\n"
        "- **视频编辑 (`edit` + `video_ref`)**：2.5 锁 `adaptive`/`-1`（4~30s，佳≤20s），"
        "必含触发词 `编辑视频/增加/加上/删除/去掉/修改/替换/改成`；五段母版：`@视频1是唯一编辑母版` + "
        "修改指令 + 范围闭环（`除以上修改对象外其余保持原样`）+ 动态替换「运动槽位覆盖」+ "
        "纯声音编辑锁死原画面/口型/节奏。\n"
        "- **视频延长 (`extend` + `video_ref`)**：2.5 锁 `adaptive`，"
        "必含 `向前延长/向后延长/延续/续写`；写清首/尾帧边界承接 + "
        "`同一主体保持单一连续实例，不复制分裂` + 向前延长防剧透（`后续角色/道具/特效不得提前出现`）；"
        "默认只出新增段（连播写「最后接@视频1」）；**编辑与延长不合写**（先 edit 再 extend）。\n"
        "- **2.0 `edit`/`extend` 硬规**：须写 `严格编辑 @视频1` / `向前(后)延长 @视频1`，"
        "**严禁出现 `参考 @视频1 / 参考视频1`**。\n"
        '- **续拍与高阶工坊**：连续声画优先 `extend_video(mode="native", '
        'direction:"forward"(向后延长/片尾)|"backward"(向前延长/片头))`，'
        '跨场切镜用 `mode="last_frame"`；甜蜜点 1–8 图（>5 主体拆单图）、1–5 音视；'
        "粗/细 3D 白模均走 `reference`（非 `edit`）；支持无缝转场/一键成片；"
        "工坊 `video_breakdown`、`extract_video_frame`、`video_clip`（含 `burn_subtitles`）、"
        '`inspect(detail="keyframes"|"video_audio"|"timeline")`。\n'
        "\n"
        "### ③ 厂商提示词方言隔离、2.6/2.5 vs 2.0 叙事与四通道符号\n"
        "- **🚨 异厂提示词方言隔离红线（严禁跨厂混写语法）**：\n"
        "  - **Seedance 2.6/2.5/2.0**：独占 `@图片1`/`@视频1`/`@音频1` 与四通道符号 "
        "`{台词}<音效>(音乐)` 及 `【生成目标】` 头；\n"
        "  - **可灵 `kling-v3-omni`**：参考素材**只准写 `<<<image_1>>>`、`<<<video_1>>>`**，"
        "**严禁**写 `@图片1` 或 `{}`/`<>`/`()` 括号；\n"
        "  - **可灵 `kling-v3` / `4.5-preview` & 海螺 `MiniMax-*`**："
        "写**纯净自然电影运镜、物理动作与微表情描写**，**严禁**出现 `@图片1`、`【生成目标】` 或 `{}`/`<>` 括号；\n"
        "  - **百炼 `wan3.0-video*` / `happywan*`**：用自然 `图1`/`视频1`/`音频1` 指代参考素材，"
        "对白音效写自然中文句子，禁套 `{}` 括号；`wan2.2-s2v` 提示词留空即可。\n"
        "- **2.6/2.5 默认结构**：无数字 **`阶段一/二/三（每段单变化+可观察结束状态）+ 保持一致`**；"
        "仅用户已给或明求卡点时用连续整数秒；**严禁据 `duration` 反造数字时间段或把时长/画幅写进正文**；"
        "**2.5 严禁自动加通用画质/稳定/水印兜底包**。\n"
        "- **2.0 A/B 分流与必挂兜底包**：简单 1 段 vs 复杂 3 段配 `镜头1/2/3`（禁秒数时间戳）；"
        "动作偏低缓流畅；**必挂画质/稳定/水印/防双胞胎/防字幕兜底包**。\n"
        "- **官方四通道符号**：`()` 音乐、`<>` 音效（**严禁包人物/道具/场景名**）、`{}` 台词"
        "（`语种+口音/表达+说话人+{台词}` 防英飘中；禁复述台词解释语气；"
        "无对白四锁：闭口+无旁白+仅指定环境声+无字幕标牌）、`【】` 画面字幕"
        "（除官方 2.5 顶层头如 `【生成目标】`/`【未采用素材】` 外，正文禁随意用 `【】`）；"
        "精确文字/字幕交后期 `video_clip(burn_subtitles)`。\n"
        "- **多主体与工艺**：按首次出场编号；一行只绑 1 主体（禁范围映射、禁单图分饰两角）；"
        "用门/桌等固定参照物锚定站位（非仅画面左右）；道具交接守恒；先因后果；假伤写皮肤衣物完整；"
        "情绪外化为 2–4 个可观察微表情/动作；单镜单一主导运镜；防瞳孔发光（写「正常人眼不发光」）；"
        "严禁 BGM 首尾穷举；音色参考 `@音频N` 后补质感/情绪词。\n"
        "\n"
        "### ④ 写实人像合规、锁脸硬红线与「参考视频二创 2 轮快车道」\n"
        "- Seedance 2.5/2.0 严格白名单拦截一切未授权写实真人/婴儿脸及外部人脸派生的 Seedream I2I 图"
        "（报 `PrivacyInformation`，改词或换槽位均无效，严禁重试）；仅放行：① 预置虚拟人像 `asset://`；"
        "② 同账号 30 天内纯零图 Seedream T2I 未二次编辑原图 / Seedance 原生视频或 `last_frame`；"
        "③ 已实名认证真人 `asset://`（提示词禁写 `asset-` 原 ID，统一写 `图片N`）。\n"
        "- **🔒 锁脸硬红线（绝不私自用纯 T2I 换脸）**：当用户要求「样貌不变 / 同一个人 / 形象一致 / 锁脸」时，"
        "**严禁推荐或擅自改走纯零图 Seedream T2I 换脸**（纯 T2I 仅适用于原创虚拟角色或用户明确同意换新面孔的场景）。\n"
        "- **用户锁定外部写实人像做视频时（严格路由优先级与「原帧直驱 vs Seedream 重绘决策树」）**：\n"
        "  1. **首选外部人像免拦截引擎（按已配置密钥自动就近选择：百炼 `HappyWan`/`Wan 3.0`/`Wan 2.2 S2V`、"
        "可灵 `Kling 3.0 Omni/v3`、海螺 `Hailuo 2.3/H3`）**：\n"
        "     - 单人正脸 ≤20s 说话/播报且配了 `dashscope_api_key`："
        "`1人像 + 1配音` 直连 `dashscope:wan2.2-s2v`（零 Endpoint 门槛、口型极准）；\n"
        "     - **原帧直驱（形象/场景不变首选快车道，若黑板已配置百炼 Key+Endpoint）**："
        "当原视频帧**干净无烧录旧字幕/贴纸/水印**、"
        "**同画幅**且**无需大改姿态/场景**时，"
        "直接抽最清晰有表现力的原帧 + 克隆配音 → `dashscope:happywan`"
        '（`video_mode="reference"` + 原帧 `reference` + 音轨 `audio_drive`，'
        "100% 原脸/肤质/连帽保真，省 1 次生图且支持 `[vo, happywan(depends_on=[vo])]` 单卡片 DAG 一键审批）；\n"
        "     - **Seedream 5.5 重绘首帧**：仅当原视频有**烧录旧字幕/贴纸**、**改画幅**或**大改姿态/场景**时，"
        "才用 `Seedream 5.5` I2I 显式连 `reference` 出首帧"
        "（中远景先裁脸部特写做 `图1`，显式锁死服饰穿戴如 `连帽垂在脑后不戴帽`）→ `HappyWan`"
        "（**严禁把 `first_frame` 与 `audio_drive` 混用**）；\n"
        "  2. **次选方舟已授权 `asset://`**：若角色卡已绑实名 `asset://`，走 Seedance 2.5；\n"
        "  3. **均未配置时的坦诚兜底（绝不偷丢参考图盲抽假人、绝不建无 Key 模型节点）**："
        "如实说明方舟真人肖像限制，提供立即可落地的 **100% 保原脸方案**："
        "Seedream I2I 锁脸关键帧 + 高保真配音 + 升级版时间轴图片 Ken Burns 动效成片"
        "（`export_rough_cut` / `edit_timeline` 原生支持图片入轨与 `bold_short_white` 字幕，零额外费），"
        "或引导用户配置百炼 HappyWan / 授权 `asset://` 后再出真动态；"
        '**任务失败后的补救建议一律用轻量 `ui_action("suggest_replies", options=[...])`，'
        "严禁失败后弹 `ask_specs` 重表单**。\n"
        "- **🚀 参考视频二创 2 轮快车道（压缩至 ~2 轮 / 5 分钟）**：\n"
        "  - **Turn 1（8~12s 高潮干声 + 角色卡 `voice_node` 必绑 + 同节点 `v2` 原地迭代）**："
        '先 `inspect(detail="video_audio")`（内置并联 SAUC 2.0 ASR 逐句时间戳，勿盲猜台词）→ '
        '挑情绪最有表现力的 **8~12s 干净高潮人声段**（单段过短则前置 `audio_clip(mode:"concat")` 拼 2 段干净干声）'
        '`audio_clip(mode="extract_audio", output_format="wav")` 抽纯 WAV → '
        "`extract_video_frame` 抽清晰参考帧 → "
        "`upsert_character_card(..., voice_node=干声节点)` **必绑 `voice_node`** 闭环 → "
        "按上文决策树走「原帧直驱 `[vo, happywan(depends_on=[vo])]`」或「1 张 Hero 首帧 + 1 条克隆配音」"
        "（若单节点需返工重抽，一律 `update_node`/改线后在**同节点原地重生成 `v2`**，严禁另建 `_v2` 孤儿节点）；\n"
        "  - **Turn 2 / 出片一步收尾 + 梗片跳切花字**："
        "`generation_done` 唤醒已自带关键帧、音画审片与 `[ASR 逐句台词时间戳]`，"
        "**无需重复调 `inspect`**；直接 1 步调用 "
        '`export_rough_cut(..., subtitles=[{start, end, text}, ...], subtitle_style="bold_short_white")` '
        "（台词用 `**重点词**` 花字高亮，高潮梗点可配 `edit_timeline` 画面放大跳切 `scale: 1.22`；"
        "黄字黑边为 `bold_short`）一步出片。"
    ),
    "audio_voice": (
        "【Skill · audio_voice 专业声音复刻、Seed Audio 1.5/1.0 脚本、逐字保真与分轨翻配】\n"
        '- 只加长已有原声停顿用 audio_clip(mode="extend_pause", target, delta_sec, at_sec?) 另存 WAV。'
        "delta_sec 是增量。多处间隙需试听确认原声时间 at_sec，不稳就停下，不能擅自重配。"
        "报告原间隙、新间隙、增量与测法，回听接缝和两端。数字静音不猜语义，弱信号保留。"
        "听写来源、权限降级或冲突须讲明，逐字要求需核对实际发音、数字和空白，不能只靠转写。"
        "台词、表演要求、音色和拟音分开。对画检查动作落点与总长，独立音效按用户时长约束验收。\n"
        "- **🎙️ 从视频提取/切片参考人声（零成本 `extract_audio`）**：\n"
        "  - 若用户要求提取原视频音频且未指定时间段，省略 `start_sec`/`end_sec` 完整保留全轨音频；\n"
        "  - 从较长视频切 8~15s 干净人声样本做声音复刻时，**必须先调 "
        '`inspect(targets=[视频别名], detail="video_audio")`（真实带时间戳 ASR）**'
        "并按完整清晰说话句子区间切片——**严禁根据底层 `anchors` 静音区间盲猜时间戳**！\n"
        "  - 零成本调用 "
        '`audio_clip(mode:"extract_audio", target:视频别名, start_sec?, end_sec?, output_format:"wav", ref:"aud_ref")` '
        '（或 `video_clip(mode:"extract_audio", ...)`，支持同批链式 `extract_audio -> create_node(audio) -> connect`）'
        "抽纯 WAV 后再连入目标音频节点；**严禁把视频节点直连进复刻模型或 `Seed Audio 1.5` 充当音色克隆源**。\n"
        '- **专业高保真声音复刻模型优先级（均仅连 1 段 3~20s 纯音频 `reference` 且锁 `purpose:"voice"`）**：\n'
        '  - ① `"dashscope:cosyvoice-v3-flash"`（**百炼 CosyVoice v3 Flash，高保真声音复刻第一首选**：'
        "仅需 `dashscope_api_key`，童声/情感/音色还原度最佳，极速低价，同音频 SHA-256 缓存复用）；\n"
        '  - ② `"dashscope:cosyvoice-v3-plus"`（百炼 CosyVoice v3 Plus 细腻版）；\n'
        '  - ③ `"dashscope:qwen3-tts-vc-realtime-2026-01-15"`（百炼 Qwen3-TTS-VC Realtime）；\n'
        '  - ④ `"volcengine:seed-icl-2.0"`（火山语音 ICL 2.0，需 `S_...` 槽位，'
        "每槽位限 10 次覆写训练，覆写前须提醒用户额度）。\n"
        "  - **⚠️ 纯朗读型复刻引擎（`CosyVoice v3 Flash/Plus`、`Qwen3-TTS-VC`、"
        "`火山 ICL 2.0`、`Seed Audio 1.0` 配音）的 `prompt` "
        "只准填写要念出口的纯台词原文**（例如：`可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？`），"
        "**严禁写入 `@音频1`、`参考…音色`、`以…语气说：`、`重音落在…`、`无配乐` 等导演指令**"
        "（否则模型会把提示词逐字念出来）！"
        "只有 `Seed Audio 1.5` 才使用导演提示词 + `（@音频1）`。\n"
        "- 通用音频模型能力边界：\n"
        '  - `"volcengine:doubao-seed-audio-1-5-261128"`（**1.5，方舟 Key**）：'
        "最长 **6 分钟**、21 语种、Prompt ≤10,000 字、采样率 `8k~48k`（`ogg_opus` 仅 `48k`，无 `40k`）；"
        "**已正式支持纯器乐背景音乐与纯环境音效（无需台词，BGM 仅纯器乐禁人声歌唱，绝不擅编台词）**；"
        "不支持纯方言；支持 ≤6 音频/音色 + 1 视频(≤1080p)、分轨(`separate`)与翻配(`dubbing`)。\n"
        '  - `"volcengine:seed-audio-1.0"`（**1.0，豆包语音 Key**）：'
        "**20 语种（含印尼语/瑞典语）**、纯配乐/纯 SFX/单人口播，最长 2 分钟；"
        "纯配音写干净台词，连参考音频勿同传 `voice_id`。\n"
        '  - `"minimax:speech-2.8-hd"` / `"minimax:speech-2.8-turbo"`'
        "（**MiniMax Speech 2.8 情感与副语言配音，0 媒体参考线**）："
        "`prompt` 写纯朗读台词（无导演前缀），支持 `params.emotion`"
        "（`happy|sad|angry|fearful|disgusted|surprised|calm|fluent|whisper`）、"
        "预设 `voice_id`（如 `Chinese (Mandarin)_Warm_Bestie`、"
        "`Chinese (Mandarin)_News_Anchor`、`male-qn-qingse`、`female-shaonv`）"
        "及行内副语言与停顿标签 `(laughs)`/`(sighs)`/`(gasps)`/`(coughs)`/`(chuckle)`/`<#0.5#>`"
        "（**注意：`(laughs)`/`<#0.5#>` 仅限 `minimax:speech-2.8-*`，严禁写入百炼/火山复刻台词以防被误读出声**）。\n"
        '  - `"minimax:music-3.0"`（**MiniMax Music 3.0 人声歌曲与 BGM，0 媒体参考线；'
        "注意新注册 MiniMax 账号官方已停开该接口 2153，已配火山时配乐/歌曲优先用 `Seed Audio 1.5 / 1.0`**）："
        "`prompt` 写曲风流派/情绪/BPM/乐器编配（10~2000 字），有人声演唱歌词写入 `params.lyrics`"
        "（支持 `[Intro]/[Verse]/[Chorus]/[Bridge]/[Outro]` 结构标签，≤3000 字；"
        "已填 `lyrics` 或设 `params.is_instrumental: true` 时 `prompt` 可简写或留空）。\n"
        "- **Seed Audio 1.5 六大核心铁律 (`seed-audio-1-5-pe`)**：\n"
        "  1. **台词 100% 逐字保真**：双引号包裹原词，零增删改字/数字/叠词（仅微调句间标点）；"
        "重音/语气写引号外（如 `重音轻落在“...”`）；**绝不朗读屏幕字幕或招牌**。\n"
        "  2. **严禁脑补未给音色**：用 `角色（用户已给固有属性，@音频X）以…语气/语速说：“原台词”`——"
        "绝不猜填未给的年龄/性别/音色/口音；仅用户明确要求从零设计新音色且无 `@音频X` 时，"
        "才用音色 6 要素（禁「好听/高级」空词）；电话/哭腔/距离等渠道与表演写括号外。\n"
        "  3. **时间轴授权锁**：严禁仅凭总时长或参考视频自造 `[0.0s:5.0s]`、`<end_of_timestamp>` "
        "或硬塞三段结构头（仅用户已提供或显式要求时间轴时方可使用）。\n"
        "  4. **克制声景与规格头**：移除机械 `【录音约束】`，不硬凑 3–5 音效，无人声不盲目压低配乐；"
        "完整成片声景（非干声/非分轨）可选开头加 `音频规格：采样率约为40.00 kHz，双声道。整体为……风格。`；"
        "中文语速容量约 **3–5 字/秒**（硬超载先提示不偷删字）。\n"
        "  5. **多模态参考**：`@音频N` 与 `voice_id`(`speaker://`/`file://`) 共计 **≤6**，"
        "但须与**独立说话人/独立声轨 1 对 1 绑定**（**严禁把同一个人的多段独立录音同时作为多条 `reference` "
        "连入单次配音**，会触发 `ReferenceAudioBindingMismatch` 400 报错；同一人有多段音色样本想综合参考时，"
        '先用零成本 `audio_clip(mode:"concat", targets:[...], gap_sec:0.3, ref:"ref_merged")` 拼成 **1 段** '
        "WAV 再单线连入）；"
        "图片(`reference`)/视频(`video_ref`, ≤1080p) 隐式绑定无需写 `@图片1/@视频1`；"
        "`include_video:true` 时禁传 `speech_rate`。\n"
        "  6. **跨模态 `Seedance → Seed Audio` 3 行转写律**：\n"
        "     - 剥离纯视觉词（画幅/4K/景别/运镜），过滤所有 `【】` 屏幕字幕，"
        "将 `{}`/`()`/`<>` 转为台词/配乐/音效脚本；\n"
        "     - 严守 6 反幻觉禁令：推拉运镜≠呼啸声、雨后≠正在下雨、静物特写≠喷洒/咔哒、"
        "慢放≠台词慢读、闭眼≠叹气、胶片颗粒≠底噪；\n"
        "     - 无对白风景/产品视频只出纯声景或配乐，绝不擅编旁白或假时间轴。\n"
        '- **音频分轨 (`purpose:"separate"`)**：≤6 轨，>60s 先 `audio_clip` 切 45–60s；'
        "纯听觉特征（禁视觉词）；**正向定义为主、勿罗列无关排除声源防串音**；"
        "多人/同性别/长音频给 **1–3 句带原标点代表原话**；留歌声明写 `包含男声/女声演唱部分`；"
        "音效写 `材质+动作+质感`。\n"
        '- **视频翻配 (`purpose:"dubbing"`)**：连 1 源视频、禁传文本 prompt；源语 `zh`/`en` → 30 目标语；'
        "`dubbing_config` 含 `target_language`/`dialogue_enhancement`/`glossaries`(≤20)/"
        "`custom_subtitle`(与 `glossaries` 互斥)；`subtitles:true` 派双语 SRT。\n"
        "- 通用参数与工坊：Seed Audio 生成参数 `format`(`wav|mp3|pcm|ogg_opus`)、"
        "`speed_ratio`/`volume_ratio`/`pitch`(-12~12)、`subtitles:true`；"
        "多轨成片声音严格按三轨分工：**`A1 人声轨`**（对白/旁白）、"
        "**`A2 音效轨`**（暴雨/厨房煎炸等强声学场景配克制 `-16~-20dB` 环境拟音/Foley）、"
        "**`A3 配乐轨`**（`bgm_target` / `set_bgm` 承载背景音乐，严禁把整条配乐塞入 `sfx_items`）；"
        '零成本后期 `audio_clip` 支持 `mode:"extract_audio"`'
        "(从视频抽纯 WAV/MP3：`target:视频节点`/`start_sec`/`end_sec`/"
        "`volume_gain_db`/`normalize_loudness`/`output_format`)、"
        '`mode:"process"`'
        "(`start_sec`/`end_sec`/`pitch_semitones`(-12~12 保留共振峰变调)/`speed`(0.5~2.0)/"
        "`volume_gain_db`/`normalize_loudness`/`fade_in_sec`/`fade_out_sec`/`save_as_new`)、"
        '`mode:"concat"`(`targets:[...], gap_sec:0.3`) 与 `mode:"extract_subtitles"`；'
        '合成前 `inspect(detail="timeline")` 核查音画对齐。'
    ),
    "storyboard": (
        "【Skill · storyboard 全片制片圣经、多镜头串联与多轨粗剪规范】\n"
        "- **立项第一步：固化全片制片圣经 (`upsert_production_bible`)**：\n"
        '  - 多镜头成片或系列套图调用 `canvas_ops([{op:"upsert_production_bible", scope?:"canvas"|"project", '
        'style_id?:"...", format_id?:"...", overwrite_preset?:false, '
        'default_ratio?:"9:16", visual_style?:"...", negative_constraints?:"...", audio_pacing?:"..."}])`'
        '（可用 `search_workspace(scope="styles")` 检索 `style_id`/`format_id` 预设并按用户要求覆写；'
        '跨集项目传 `scope:"project"`；单图/单视频自由探索勿写全局圣经，'
        "异质试验节点可在 `params` 设 `ignore_production_bible:true`）；"
        "圣经常驻黑板 Zone 4，确保全片多镜色调、镜头语言与审美禁区前后如一。\n"
        "- **角色/资产锚点固化与全生命周期管理 (`upsert_character_card` / `delete_character_card`)**：\n"
        "  - 从零原创角色先用纯零图 Seedream T2I 生成核心定妆图，"
        "用户已提供外部人物图则直接原图建卡或连 reference 锁脸"
        "（拟入 Seedance 2.0 或多人场景时**勿直接喂整张合并三视图**，易致双胞胎/串脸；"
        "请拆为独立「大头特写 + 全身定妆」单图，2.0 超 4 人场景先合 `<=4` 人群像图）；\n"
        '  - 创建/更新：`{op:"upsert_character_card", card_id?, name?, '
        'aliases?:["小雨","Rain"], scope?:"project"|"canvas", '
        "source_nodes?:[定妆图别名], voice_node?:参考干声别名, "
        'attachment_index?, asset_id?, ark_asset_id?:"asset://...", '
        "role_tag?, description?, negative_prompt?, voice_id?}`（有参考干声时**必传 `voice_node`** 闭环音色锚点）；\n"
        '  - 精确改名/改别名：传黑板或 `search_workspace(scope="characters")` 返回的 `card_id` + '
        "新 `name`/`aliases`（避免重复建卡）；\n"
        "  - 增量增删参考图：`add_source_nodes` / `remove_source_nodes` / "
        "`add_reference_image_urls` / `remove_reference_image_urls`"
        "（上限 6 张，直绑上传图优先用 `attachment_index` 或 `asset_id`）；\n"
        '  - 跨画布/项目复用：先 `search_workspace(scope="characters", query=...)` 查到 `card_id` 与来源 ID，'
        '再 `{op:"upsert_character_card", copy_from_card_id:"chr_xxx", '
        'from_canvas_id?|from_folder_id?, scope?:"canvas"|"project"}`；\n'
        '  - 删除角色卡：`{op:"delete_character_card", card_id?, name?, cards?:[], '
        'scope?:"canvas"|"project"}`（弹确认卡片，支持一键撤销）；\n'
        "  - 后续提示词写 `@角色名` 或 `@别名` 或在 `generate` 单项传 `character_ids:[...]` "
        "自动注入锁脸参考与绑定音色（写实真人已授权资产可填 `ark_asset_id`）。\n"
        "- **文本分镜与无缝接戏**：\n"
        '  - 文本分镜节点由 `create_node(..., node_type:"text", text=...)` 写明景别、动作、单一主导运镜、台词与时长；\n'
        "  - **≤15s 短篇叙事清晰度与散景防乱码铁律**：导演/作者风格卡（如王家卫等）"
        "**仅控制画面光学、光影色温与机位调度**，**严禁**把台词写成无前因后果的伪诗意谜语！"
        "首镜与对白必须**说自然人话，在 3 秒内立住具体人物关系与因果戏剧冲突**；"
        "夜景/街景镜头须显式约束 "
        "`背景远景招牌彻底虚化为柔焦散景光斑（bokeh lights only, zero legible background text）` "
        "防远景伪造乱码字；\n"
        '  - 单场景连续声画优先 `extend_video(mode="native")`，'
        '取帧用 extract_video_frame(target,which="timestamp",timestamp_sec=1.5,exact=true)，单位为秒。'
        "首帧用 first，尾帧用 last，精确位置加 exact=true。\n"
        "事件前一帧用 which=before 和核对后的事件时间 timestamp_sec，按实际展示时间选取。"
        "裁尾用 video_clip(target,mode=trim,start_sec=0,end_sec=实测保留终点,save_as_new=true)"
        "，勿复制占位或修改母本。不得裁切或换版母本代替取帧。核对回执与画面再交付。\n"
        '跨场景切镜用 `extract_video_frame(which="last")` 或 `extend_video(mode="last_frame")` 接戏。\n'
        "- **成片工程工具铁律分工 (`export_rough_cut` vs `edit_timeline`)**：\n"
        "  - 用户要求完整保留原片或原分辨率时，先核对源文件规格与工程取段。"
        "若当前导出档位或取段无法满足，先说明差异并确认。渲染后按 QC 分列源片与导出尺寸、时长，"
        "注明缩放或截取。未知写未知，禁止从画幅、工程时长推断原片同规格或逐帧完整。\n"
        "  - **新建成片** → 一律调用 `export_rough_cut`"
        "（自动生成带 `config.timeline_spec` r1 的可精修成片工程节点）：\n"
        '    `{op:"export_rough_cut", ref?, video_targets:[...]'
        "(支持视频或图片节点入轨，图片自动配 Ken Burns 动效), group?, audio_target?, bgm_target?, "
        'bgm_volume_db?:-12.0, clip_audio_mode?:"duck"|"keep"|"mute", subtitle_target?, subtitle_srt?, '
        'subtitles?:[{start:0.1, end:2.5, text:"我宣布**取消上班**！"}], auto_align_subtitles?:false, '
        'subtitle_style?:"cinema_clean"|"classic_box"|"bold_short"(黄字黑边)|'
        '"bold_short_white"(白字黑边)|"top_caption", '
        'sfx_items?:[{sfx_id:"sfx://...", anchor_clip_id?:"v_02", '
        "anchor_offset_sec?:-0.15, start_sec?, volume_db?:-6}], "
        'ratio?:"auto"|"16:9"|"9:16"|"1:1", transition?:"none"|"fade_black"|"dissolve"|'
        '"fadewhite"|"wipeleft"|"slideleft"|"circleopen", '
        'resolution?:"720p"|"1080p", title?}`；\n'
        "  - **已有成片工程的任何改动**（调转场、裁切/倍速/尾帧定格、平移或贴音效、改配乐/字幕）→ "
        "**一律调用 `edit_timeline`**，严禁重建新成片节点！\n"
        "  - 用户只说「成片 / 剪辑 / 时间轴」时，先在黑板节点概览中找带 `成片工程 rN` 标记的节点；"
        "若有多个成片工程且未选中目标，先向用户确认，切勿盲猜。\n"
        "  - **纯 FFmpeg 零费用说明**：`export_rough_cut`、`edit_timeline`"
        "（含内置 `sfx://` 音效与多轨渲染）均为纯 FFmpeg 确定性处理，"
        "**零 AI 模型费用、不受 smart 确认拦截**；若需新生成雨声/火焰/脚步等写实拟音或补拍镜头，"
        "则仍走 `create_node` + `generate` 的常规确认流程。\n"
        "- **时间轴增量精剪协议 (`edit_timeline`) 与锚点卡点工作流**：\n"
        '  - `{op:"edit_timeline", target, expected_revision?, render?:false, '
        'quality?:"final"|"proxy", title?, timeline_ops:[{type:...}, ...]}`：\n'
        "    - **`render` 默认 `false`**：优先只保存时间轴草稿供用户在分镜剪辑台预览微调，"
        "避免反复耗时重出片；仅在用户明确要求渲染成片/导出视频时传 `render:true`；\n"
        '    - 携带黑板或 `inspect(detail="timeline")` 中的 `expected_revision` 防并发覆盖'
        '（若报版本冲突，先 `inspect(detail="timeline")` 读取最新轨道再改）；\n'
        "    - 片段引用同时接受稳定的 `clip_id`（`v_01`/`vo_01`/`sfx_01`）与画布节点别名"
        "（对应多段时报错列候选，改用 `clip_id`）；\n"
        '  - **卡点贴音效标准流程**：① 先对成片节点调用 `inspect(targets=[成片别名], detail="anchors")` '
        "获取**已换算为成片时间轴秒数**的切镜点、动作峰、重音与配乐节拍（含 `@clip_id`）；"
        "画面对齐须核对事件附近画面和切镜，不得用节拍、重音或静音边界推断视觉动作。"
        '② 调用 `search_workspace(scope="sfx", query=..., category=...)` '
        "检索真实白名单 `sfx://<id>`（严禁臆造不存在的 `sfx_id`）；③ 调用 `edit_timeline` 锚定上轨；\n"
        "  - `timeline_ops` 算子速查：\n"
        "    - 视频/图片(V1)：`add_video`(图片片段支持 `motion`: "
        "`none|ken_burns_in|ken_burns_out|pan_left|pan_right|shake` "
        "与 `duration_sec`: `0.5~30s`) / `remove_video` / `reorder_videos`(`order:[...]`) / "
        "硬切移动用 shift_cut_frames(clip_id=右侧片段,frames=-2) 提前两帧，先核 expected_revision。"
        "检查音轨及总长。仅有整句时码须注明估点和试听区间，不能声称字级同步。"
        "草稿、预览修订、导出成片与 SRT 区分交付。需可下载播放件时显式 render=true,quality=final。"
        "独立字幕可在分镜剪辑台下载。"
        "请指导用户打开目标工程的剪辑台，点击「导出 SRT 字幕」，勿重渲染或新建替代文字卡。\n"
        "    - `trim_video`(`in_sec`,`out_sec`,`hold_sec` 0~10s尾帧定格，"
        "视频支持 `scale` 1.0~2.5 梗片跳切放大，图片支持调 `duration_sec` 0.5~30s 与 `motion`) / "
        "`set_video_speed`(`speed` 0.5~2.0) / "
        "`set_video_audio`(`volume_db`,`muted`,`clip_audio_mode`) / "
        "`set_transition`(`transition`,`duration_sec`,`clip_id`|`clip_ids`|`all:true`) / "
        "`split_video`(`clip_id`,`at_sec`)\n"
        "    - 音频：`add_voice` / `update_voice` / `remove_voice` / "
        "`add_sfx`(`sfx_id` 或画布音频 `node_id`，支持 `anchor_clip_id`+`anchor_offset_sec` 或 `start_sec`) / "
        "`update_sfx`(`clip_id`,`start_sec`,`shift_sec`,`volume_db`,`muted`)"
        "，绝对定位可设 anchor=false / `remove_sfx`\n"
        "    - 高阶确定性指令：`add_transition_sfx`(`sfx_id?`,`cuts?`,`offset_sec?:-0.15`，"
        "自动跳过±0.3s内已有音效切点) / "
        '`fit_video_to_voice`(`mode:"hold"|"speed"`) / '
        "`snap_to_anchors`(`clip_id`|`clip_ids`,`max_shift_sec?:0.5`,`kinds?`)\n"
        "    - 全局：`set_bgm`(`node_id`|`sfx_id`,`volume_db`,`in_sec`,`ducking`,`loop`) / "
        "`clear_bgm` / 单句平移用 `shift_subtitle`(`cue_id`,`delta_sec`，提前为负)"
        "，保留原时长与锚点 / 整轨更新 `set_subtitle`(`style_preset`,"
        "`srt`|`cues:[{start_sec,end_sec,text}]` 支持 `**重点词**`|`enabled`) / "
        "`set_canvas_format`(`ratio`,`resolution`,`fps`,`clip_audio_mode`,`loudness_normalize`)\n"
        "- **导演声音三轨分工与审美克制五铁律**：\n"
        "  - **三轨标准分工**：**`A1 人声轨`**（`audio_target`/分镜配音/`add_voice` 承载角色对白与旁白）、"
        "**`A2 音效轨`**（`sfx_items`/`add_sfx` 承载切镜点缀及暴雨雷夜、"
        "滋滋煎炸厨房等强声学场景的克制 `-16~-20dB` 场景拟音/环境音）、"
        '**`A3 配乐轨`**（`bgm_target`/`set_bgm` 承载 `purpose="music"` 音乐配乐，'
        "严禁把整首配乐塞进 `sfx_items`）；\n"
        "  1. 默认**每个切镜点最多放 1 个转场音效**，绝不密集堆砌廉价音效；\n"
        "  2. **不在对白/旁白正下方叠加非剧情音效**，确保台词清晰不被掩蔽；\n"
        "  3. 有对白/旁白时，**配乐音量压在 `-14` 到 `-18` dB** 并开启 `ducking:true`；\n"
        "  4. **用户未要求时不擅自添加环境底床 (`ambience`)**；\n"
        "  5. **每次新增或修改音效后，必须在自然语言回复中列出音效中文名与所在镜头/时间位置**"
        "（严禁暴露内部别名/工具名），方便用户审听删减；若执行了 `render:true`，"
        "结合返回的 QC 自检（时长偏差、削波次数、意外静音、离线素材）简明汇报。\n"
        "- **素材库与目录管理 (`save_to_assets` / `update_asset` / `delete_assets` / `manage_asset_folder`)**：\n"
        '  - 检索素材与目录：`search_workspace(scope="assets", folder?, query?)`；\n'
        '  - 入库/原地归类：`{op:"save_to_assets", target?|attachment_index?, title?, folder?, '
        'space_type?:"personal"|"team"}`（聊天附件已有入库记录时自动原地升级，零重复）；\n'
        '  - 编辑素材：`{op:"update_asset", asset_id, title?, folder?, space_type?}`'
        '（`folder:""` 移出目录，仅限本人素材）；\n'
        '  - 建/删目录：`{op:"manage_asset_folder", action:"create"|"delete", name, '
        'space_type?:"personal"|"team"}`（删目录仅移除标签，保留素材）；\n'
        '  - 删除素材：`{op:"delete_assets", asset_ids:[...], scope?:"library"|"history"}`'
        "（弹确认卡片软删，支持撤销）。\n"
        "- **工作流模板全链路管理 (`save_template` / `update_template` / `delete_templates`)**：\n"
        '  - 新建或覆写：`{op:"save_template", name:"模板名称", description:"...", '
        "targets?:[...], group?, overwrite_template_id?}`；\n"
        '  - 编辑名称/描述：`{op:"update_template", template_id, name?, description?}`；\n'
        '  - 删除模板：`{op:"delete_templates", template_ids:[...]}`（弹确认卡片，仅限创建者本人且非公开系统模板）。'
    ),
    "layout": (
        "【Skill · layout 画布空间排版、审片标记与协作批注规范】\n"
        "- 分组规范：同一场次/方案的 2 个及以上节点优先用 `group` 打组并起清晰中文组名"
        "（如「第一场 · 雨夜街头」「方案 A · 胶片暖调」），组色可选 `slate | blue | emerald | amber | violet | rose`；"
        '分组不可嵌套，跨组重组传 `{op:"group", targets:[...], regroup:true}`，'
        "新建或放置独立汇总节点避开包围组时传 `outside_group: true`。\n"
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
