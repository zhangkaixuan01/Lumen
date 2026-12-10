"""Progressive on-demand Skill parameter cards (replaces redundant specialist LLMs)."""

from __future__ import annotations

SKILL_INDEX_LINES = (
    "可用按需参数规范卡（仅在涉及以下精细生成/后期工坊/排版任务前调用 "
    "`load_skill(name)` 查阅，日常简单任务无需调用）：\n"
    "- `image_edit`: 图像生成、组图连出(sequential)、写实人像纯T2I合规、网格切图/裁剪/多角度/重打光/智能消除(image_process/multi_angle/relight/erase)规范\n"
    "- `video_motion`: Seedance 2.5/2.0/HappyWan 能力边界、导演四段式与避坑、槽位互斥/编辑延长(extend_video)、写实人像合规与抽帧剪辑(extract_video_frame/video_clip)规范\n"
    "- `audio_voice`: Seed Audio 1.5/1.0 三档声音脚本、音色6要素、多模态配音、音频分轨7铁律(separate)、视频翻配(dubbing)与音频裁剪(audio_clip)规范\n"
    "- `storyboard`: 制片圣经(upsert_production_bible)、角色卡增改删/跨画布复用(upsert/delete_character_card)、素材库与目录管理、模板改删与多轨粗剪(export_rough_cut)规范\n"
    "- `layout`: 多模式专业排版(storyboard/ab_compare/moodboard/scenes)、审片钉色与批注回复规范"
)

SKILL_CARDS: dict[str, str] = {
    "image_edit": (
        "【Skill · image_edit 图像生成、套图连出与工坊精修规范】\n"
        "- 可选图像模型 (`model` 字段，须带 `volcengine:` 前缀；省略时系统按出片档位智能分层)：\n"
        '  - `"volcengine:doubao-seedream-5-5-261028"`'
        "（Seedream 5.5，适合角色设定卡、多图参考一致性、图层拆解与精修，约 ¥0.25）\n"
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
        "（在提示词中写清「生成一组 4~8 张连贯的角色表情/道具/分镜套图」，"
        "可一次直出画风光影完全锁定的多格或连贯套图！）\n"
        "- **⚠️ 写实人像入 Seedance 合规铁律**：\n"
        "  - 拟送入 Seedance 2.5/2.0 的写实真人风格角色定妆图，**必须用纯零图 Seedream 文生图 (T2I)** 直出原图以保留 30 天同账号受信；\n"
        "  - **严禁**对拟入视频的写实人脸执行图生图 I2I、局部重绘、`multi_angle`、`relight` 或 `split_grid` 切图（任何二次编辑/裁剪/压缩都会破坏方舟受信导致视频拒审）；\n"
        "  - **非人脸素材（风景/商品/静物/道具/场景）无受信限制**，可自由使用 `split_grid` 等全部工坊工具。\n"
        "- `generate` 项级绑定：单个 `items` 元素支持传 `character_ids: [card_id, ...]` 显式锁定本镜出镜角色锚点。\n"
        "- 画布图像工坊 `canvas_ops` (`image_process` 与视觉工坊操作)：\n"
        '  - 宫格切图：`{op:"image_process", target, mode:"split_grid", grid:"2x2"|"3x3"|"4x4", refs?}`'
        "（将非人脸九宫格/四宫格分镜表或商品图无损切分为独立子图节点，直接用作各镜头首帧或参考图）\n"
        '  - 局部裁剪：`{op:"image_process", target, mode:"crop", crop_pct:{x,y,w,h}, save_as_new?, ref?, title?}`\n'
        '  - 尺寸缩放：`{op:"image_process", target, mode:"resize", target_size:{w,h}, save_as_new?, ref?, title?}`\n'
        '  - 多角度/重打光/智能消除/抠图：`{op:"multi_angle", target, angle?|yaw_deg?|pitch_deg?|shot_scale?, prompt?, ref?}`（保持主体换机位视角）、'
        '`{op:"relight", target, lighting?|light_style?|direction?|warmth?, prompt?, ref?}`（保留构图重塑光影色温）、'
        '`{op:"erase", target, mask_url?|mask_bbox_pct?|region_norm?, prompt?, ref?}`（无痕消除画面杂物/水印）、'
        '`{op:"cutout", target, prompt?, ref?}`（透明底主体抠图）。\n'
        '- 参考图修图/融合：用 `connect` (`{op:"connect", source, target, slot:"reference"}`) '
        "将参考图连到目标图节点，提示词写清「保留原图主体五官与构图结构，仅将背景/光影替换为……」。\n"
        '- 定向审图：用 `inspect(targets=[...], detail="image", version=N, '
        'question="核查手部/文字/@角色一致性")` 复查细节。'
    ),
    "video_motion": (
        "【Skill · video_motion 视频模型边界、槽位铁律、导演四段式与写实人像合规】\n"
        "\n"
        "### ① 模型与参数边界\n"
        '- `"volcengine:doubao-seedance-2-5-260628"`（旗舰全能）：\n'
        "  - 时长 `duration`: 整数 `4~30` 秒或 `-1`（自动）；全模态上限 **30 图 / 10 视 / 10 音（总≤50）**；\n"
        '  - 分辨率 `resolution`: `"480p" | "720p"(默认) | "1080p" | "4k"`（注意 **4K 并发仅 1**，切勿高频并发）；\n'
        "  - 11 语种原生口型；纯文生视频 (T2V) 可开 `web_search: true`；\n"
        '  - 支持两步法：`is_draft: true` 先出 480p 低成本样片 → 传 `draft_task_id` 升清 `1080p/4k`（升清步禁带其他生成参数）；\n'
        '  - 封装 `output_format`: 默认 `"mp4"`（浏览器通用）；`"mov"` 为 H.264 `yuv444p`+PCM，**浏览器不可播**，仅专业剪辑导出 opt-in。\n'
        '- `"volcengine:doubao-seedance-2-5-flash"` / `"volcengine:doubao-seedance-2-5-flash-261115"`（极速试拍）：\n'
        "  - 时长 `4~30` 秒或 `-1`；上限 **10 图 / 5 视 / 5 音（总≤20）**；\n"
        "  - **仅支持 `480p / 720p`，不支持 `1080p / 4k` 与 `is_draft` 样片两步法！**\n"
        '- `"volcengine:doubao-seedance-2-0"` / `"volcengine:doubao-seedance-2-0-260128"`（**支持全模态参考**，非仅首尾帧！）：\n'
        "  - 时长 **`4~15` 秒或 `-1`**；上限 **9 图 / 3 视 / 3 音（总≤15）**；6 语种；\n"
        "  - 无 `omni_reference_task_type` / `mov` / `is_draft`；\n"
        "  - **严禁纯音频或「文+音」输入**（必须至少含 1 张图片或 1 段视频）；\n"
        "  - 多镜头仅稳定响应 **`镜头1 / 镜头2`** 结构（勿用整数秒时间戳）。\n"
        '- `"dashscope:happywan"` / `"dashscope:happywan-prime"`（阿里云百炼）：\n'
        "  - 超长 **`31~45` 秒**（总范围 `2~45`s 或 `-1`）、原生口型对白、单镜首尾帧与多模态（50 图/10 视/10 音，需配置百炼 Key 与业务空间）。\n"
        '- `ratio`: `"16:9" | "9:16" | "1:1" | "4:3" | "3:4" | "21:9" | "adaptive"`；`generate_audio`: `true`(默认) | `false`(完全静音)。\n'
        "- **⛔ 废弃参数禁令**：Seedance 全系**禁用 `camera_fixed`、`seed`、`frames`、`prompt_extend`、`service_tier=\"flex\"`**；\n"
        "  需要定机位直接在提示词写「固定机位」。\n"
        "\n"
        "### ② 槽位互斥与锁定/无锁定模式铁律\n"
        '- 显式连线 `{op:"connect", source, target, slot:"first_frame"|"last_frame"|"reference"|"audio_drive"|"video_ref"}`；'
        "`generate` 单项支持 `character_ids:[card_id,...]`。\n"
        "- **锁定首尾帧 (`video_mode=\"first_last\"`)**：\n"
        "  - 2.5 锁定 `ratio=\"adaptive\"` 支持任意 `[0.4, 2.5]` 画幅；\n"
        "  - **与全模态槽 (`reference` / `audio_drive` / `video_ref`) 严格互斥**；`@角色名` 在此模式仅注入纯文本外貌。\n"
        "- **无锁定全模态 (`video_mode=\"reference\"`) 高阶变体**：\n"
        "  - **软首尾帧**：全用 `slot=\"reference\"`，提示词写「图片1为首帧，图片N为尾帧」，可同时叠加角色锁脸图与 `audio_drive` 音频驱动！\n"
        "  - **严格多关键帧**：首句写「以图片1至图片N的顺序作为关键帧」。\n"
        "  - **改画幅**：调整原视频比例必须用 `video_mode=\"reference\"`，**严禁用 `edit` 改画幅**。\n"
        "- **视频编辑 (`video_mode=\"edit\"` + `slot=\"video_ref\"`)**：\n"
        "  - 2.5 锁定 `ratio=\"adaptive\"` 且 `duration=-1`，输入视频须 **`4~30`s**（最佳 **≤20s**；外部视频防缩短 ~0.3s 可调 `8n+1` 帧）；\n"
        "  - 提示词**必含触发词**：`编辑视频 / 增加 / 加上 / 删除 / 去掉 / 修改 / 替换 / 改成`；\n"
        "  - **2.0 编辑/延长严禁写「参考视频N」**（直接陈述修改或延续动作）；\n"
        "  - 复杂运镜/轨迹编辑采用两步法：**先用 `reference` 出目标轨迹动画 → 再用 `edit` 输入原视频+轨迹动画双视频精准合成**。\n"
        "- **视频延长 (`video_mode=\"extend\"` + `slot=\"video_ref\"`)**：\n"
        "  - 2.5 锁定 `ratio=\"adaptive\"`、时长由 `duration` 自控，提示词**必含**：`向前延长 / 向后延长 / 延续 / 续写`；\n"
        "  - 单段延长默认**只输出新增片段**（需连带原片一起输出时写「最后接视频1」）；\n"
        '  - **续拍分流**：单场景连续声画优先 `{op:"extend_video", target, mode:"native", direction:"forward"|"backward", prompt?, duration?, ref?, title?}`'
        "（直连 `video_ref` 无中间图）；跨场景切镜/剧烈打斗用 `extend_video(mode=\"last_frame\")`（抽尾帧走 `first_last`）；\n"
        "  - 2.0 衔接若跳变，用 `video_clip` 裁尾 6 帧+首 1 帧，或先转 3D 白模再续写。\n"
        "- **高阶玩法与最佳甜蜜点**：\n"
        "  - 甜蜜点：**1–8 张参考图**最稳（**`>5` 个主体须拆成单主体单视角图**），**1–5 段音视频（每段 5–10s）**；\n"
        "  - 实用技法：双视频无缝转场；线稿多宫格 **`<15` 格**直出成片；\n"
        "  - 3D 白模驱动（粗模仅保留躯干动作，精模务必去除轨迹线/坐标轴/相机 cone）；\n"
        "  - 10+ 语种口型翻译（枚举全部说话人**含背景人声**，并明令禁止源语残留）。\n"
        "- 后期工坊 `canvas_ops`：\n"
        '  - 拉片复刻 `{op:"video_breakdown", target, max_shots?, sensitivity?, adaptation_hint?, include_replication_skeleton?, ref?}`；\n'
        '  - 抽帧 `{op:"extract_video_frame", target, which:"last"|"first"|"timestamp", timestamp_sec?, ref?}`；\n'
        '  - 剪辑烧录 `{op:"video_clip", target, mode:"trim"|"split"|"burn_subtitles", start_sec?, end_sec?, split_count?, subtitle_target?, save_as_new?, ref?}`；\n'
        '  - 审片用 `inspect(targets=[...], detail="keyframes"|"timeline")`。\n'
        "\n"
        "### ③ 导演四段式 Prompt 公式与高频避坑\n"
        "- **导演四段式**：`① 素材指代绑定` → `② 一句话总览` → `③ 连续整数秒时间戳(2.5，严禁断点) / 镜头N(2.0)` → `④ 环境光影/运镜/声效/禁令约束`。\n"
        "- **防串脸**：按角色**首次出场顺序**上传连线并编号（严格对照黑板 `输入映射` 的 `@图片N / @视频N / @音频N`）。\n"
        "- **防字幕泄露**：\n"
        '  - 对白统一写 `角色台词（情绪）：“内容”`，旁白写 `角色（V.O.）说：“...”` 并加 `嘴唇闭合`，切勿复述台词去解释语气；\n'
        "  - **`【】` 专用于画面可见字幕**，非屏幕字幕**严禁使用 `【】`**；横屏 (16:9) 字幕泄露风险更低。\n"
        "- **防瞳孔发光**：降级「目光灼热/怒火中烧/眼中放光」等极端词，高优声明 `人物为正常人眼、不发光`。\n"
        "- **严格禁 BGM**：首尾双写穷举（`无音乐、无BGM、无配乐、无器乐、无旋律、无合成器、无氛围铺底音`）；完全静音设 `generate_audio: false`。\n"
        "- **高频避坑**：\n"
        "  - 单镜仅用**单一主导运镜**；小众摄影技法用 `[专业术语 + 通俗物理描述]`；\n"
        "  - 情绪外化为微表情与动作，少用抽象成语；\n"
        "  - 画面中文字优先用参考图，英文较长时逐字母拆分；中文生僻字改用常见同音字防错读；避免中英混杂；\n"
        "  - 音色参考在 `@音频N` 后仍须补写质感/情绪形容词；出现水泡/哨声异响时去掉 `水 / 波浪 / 回音`；尾段声明音量自然淡出；\n"
        "  - 2.0 场景 **`>4` 人**先合成为 `<=4` 人的群像参考图；高分辨率参考图须匹配高清输出分辨率，防止指纹状高频纹理。\n"
        "\n"
        "### ④ 写实人像合规红线\n"
        "- Seedance 2.5 / 2.0 **严禁直接上传未经授权的真人人脸**（触发 `PrivacyInformation` 拒审，改提示词无效）！\n"
        "- **3 条官方合规路径**：\n"
        "  1. 火山方舟预置免费虚拟人像库 `asset://...`；\n"
        "  2. 同账号 30 天内、**未经任何二次裁剪/压缩/重绘**的**纯零图 Seedream 文生图 (T2I) 原图**、Seedance 原生视频或原生 `last_frame`\n"
        "     （⚠️ **Seedream 图生图 I2I / 局部重绘 / `multi_angle` / `relight` / `split_grid` 均不受信！**）；\n"
        "  3. 已实名授权入库的真人 `asset://...`（可存入角色卡 `ark_asset_id` 复用）。\n"
        "- **非人脸素材（风景/商品/静物）无受信限制**，可自由使用 `split_grid` / `video_clip`。\n"
        "- 提示词中**严禁写 `asset-2026...`**，统一写 `图片N`；\n"
        "- 官方人像稳脸约束：`人物居中，完整展示整个头部和上半身，始终对焦人脸，人脸始终清晰，纯净无任何字幕`。"
    ),
    "audio_voice": (
        "【Skill · audio_voice Seed Audio 1.5/1.0 脚本编排、音色6要素、分轨7铁律与翻配规范】\n"
        "- 可选音频模型 (`model`) 与能力边界：\n"
        '  - `"volcengine:doubao-seed-audio-1-5-261128"`（**Seed Audio 1.5**，走方舟 Key）：\n'
        "    最长 6 分钟、21 语种、Prompt ≤10,000 字、采样率 `8k/16k/24k/32k/44.1k(默认)/48k`（`ogg_opus` 仅 `48k`，无 `40k`）；\n"
        "    **不支持纯音乐/纯音效**（必须包含具体台词，纯音乐/纯 SFX 请用 1.0）、**不支持纯方言**、BGM 不支持人声歌唱；\n"
        "    支持最多 6 段参考音频/音色 + 1 段参考视频、音频分轨 (`purpose:\"separate\"`) 与视频翻配 (`purpose:\"dubbing\"`)。\n"
        '  - `"volcengine:seed-audio-1.0"`（豆包语音 Key）：纯配乐/纯环境音效/经典单人口播，最长 2 分钟，约 ¥0.08；'
        "纯配音直接写干净台词正文，连参考音频时勿同传 `voice_id`。\n"
        "- **Seed Audio 1.5 三档声音提示词粒度**：\n"
        "  1. **简单描述**：`主体 + 听感特征 + 限制条件`，纯干声配音附 `【录音约束】` 干声块（近讲干声、无混响、无BGM、无底噪）。\n"
        "  2. **声音脚本**：按听觉叙事顺序编排：`开场环境 → 顺序人声/动作拟音/音乐进场 → 声音衔接 → 收尾淡出`。\n"
        "  3. **时间轴脚本**：用 `[0.0s:5.0s]` 或 `[0.000s:7.000s]...<end_of_timestamp>`，或 `[整体要求] / [Speakers] / [Timeline]` 分区；\n"
        "     **必写防误读声明**：`只朗读引号内台词，不朗读角色名、时间码和说明文字`。\n"
        "- **音色 6 要素**：`年龄性别 + 音域 + 质感 + 辨识特点 + 情绪 + 语速`（**禁用** `好听 / 高级` 等空洞词；剧情台词**必带情绪标签**）。\n"
        "- **台词与副语言**：引号包裹台词；支持 `<soft breath>` / `〈轻轻吸气〉`、喘息/闷哼/轻笑时机、重音与拖长、标点控节奏，及对讲机/电话/广播等渠道特效。\n"
        "- **环境音、音效与 BGM**：\n"
        "  - 单场景配置 **3–5 条音效（1 条持续底噪 + 2 条以上动作拟音）**；\n"
        "  - 有声剧/口播广告必写 `人声优先、音乐垫底 (low volume under voice)`；纯旁白避重鼓点；15s 短广告用单一乐器。\n"
        "- **多模态参考（TA2A / TAV2A / TI2A）**：\n"
        "  - 多角色头部显式绑定：`角色A使用 @音频1 的音色，角色B使用 @音频2 的音色`（`@音频N` 后仍保留质感/情绪/节奏描述）；\n"
        '  - `voice_id` 支持精品音色（自动转 `speaker://...`）与 **`file://<FILE_ID>`**，**二者均计入 6 条参考音频上限**；\n'
        "  - 参考视频上限 **1080p（不支持 4K！）**；有 `video_url` 输出（如配音视频 `include_video: true`）时**禁传 `speech_rate`**；\n"
        "  - 图片（`slot:\"reference\"`，与音/视频互斥）或视频（`slot:\"video_ref\"`）通过底层 `role` 隐式绑定，**无需写 `@图片1` / `@视频1`**。\n"
        "- **音频分轨 (`purpose:\"separate\"` / `separate_audio`) 7 铁律**：\n"
        "  1. **≤6 轨**；源音频 **`>60s`** 时，先用 `audio_clip` 切为 **45–60s** 片段再分轨；\n"
        "  2. **只写听觉特征**（禁写衣服颜色/站位等任何视觉词）；\n"
        "  3. 明确导出轨数与编号（**1 目标 = 1 轨**）；\n"
        "  4. **先正向定义保留内容，再写排除项**（严禁仅写「去掉某声音」）；\n"
        "  5. **≥3 人 / 同性别 / 变声 / 长音频**须**引用原话台词**（长音频提特定人声须提供该角色**全部台词**）；\n"
        "  6. 音乐轨默认纯伴奏，需留歌声须明写 `包含男声/女声演唱部分`；\n"
        "  7. 音效按 `声源材质 + 动作 + 听感质感` 描述。\n"
        "- **视频翻配 (`purpose:\"dubbing\"` / `dubbing_video`) 规范**：\n"
        "  - 连入 1 段源视频、**严禁传文本 prompt**；源语种**仅 `zh` / `en`** → 30 目标语种；\n"
        '  - `dubbing_config` 支持 `target_language`、`dialogue_enhancement`（`"off"|"low"|"medium"|"high"`）、'
        "`glossaries`（≤20 条，热词省略 `target`）与 `custom_subtitle`（UTF-8 SRT 公网/TOS URL，**与 `glossaries` 互斥**）；"
        "开 `subtitles: true` 同步导出双语 SRT 字幕节点。\n"
        "- 通用参数：`format` (`wav`|`mp3`|`pcm`|`ogg_opus`)、`speed_ratio` (`0.5~2.0`)、`volume_ratio` (`0.5~2.0`)、`pitch` (`-12~12`)、`subtitles: true`（自动派连 SRT 字幕节点）。\n"
        "- 音频后期工坊 `canvas_ops` (`audio_clip`)：\n"
        '  - 裁剪/切片/响度：`{op:"audio_clip", target, mode:"process", start_sec?, end_sec?, fade_in_sec?, fade_out_sec?, volume_gain_db?, normalize_loudness?, save_as_new?, ref?, title?}`；\n'
        '  - 补提字幕：`{op:"audio_clip", target, mode:"extract_subtitles", ref?, title?}`；合成前用 `inspect(..., detail="timeline")` 核查音画对齐。'
    ),
    "storyboard": (
        "【Skill · storyboard 全片制片圣经、多镜头串联与多轨粗剪规范】\n"
        "- **立项第一步：固化全片制片圣经 (`upsert_production_bible`)**：\n"
        '  - 调用 `canvas_ops([{op:"upsert_production_bible", scope?:"canvas"|"project", '
        'default_ratio:"9:16", visual_style:"...", negative_constraints:"...", audio_pacing:"..."}])`'
        '（跨集/多画布项目传 `scope:"project"` 共享至项目文件夹）；'
        "圣经常驻黑板 Zone 4，确保全片多镜色调、镜头语言与审美禁区前后如一。\n"
        "- **角色/资产锚点固化与全生命周期管理 (`upsert_character_card` / `delete_character_card`)**：\n"
        "  - 先用纯零图 Seedream T2I 生成核心定妆图（拟入 Seedance 2.0 或多人场景时**勿直接喂整张合并三视图**，易致双胞胎/串脸；请拆为独立「大头特写 + 全身定妆」单图，2.0 超 4 人场景先合 `<=4` 人群像图）；\n"
        '  - 创建/更新：`{op:"upsert_character_card", card_id?, name?, aliases?:["小雨","Rain"], scope?:"project"|"canvas", '
        'source_nodes?:[定妆图别名], attachment_index?, asset_id?, ark_asset_id?:"asset://...", '
        "role_tag?, description?, negative_prompt?, voice_id?}`；\n"
        "  - 精确改名/改别名：传黑板或 `search_workspace(scope=\"characters\")` 返回的 `card_id` + 新 `name`/`aliases`（避免重复建卡）；\n"
        "  - 增量增删参考图：`add_source_nodes` / `remove_source_nodes` / `add_reference_image_urls` / `remove_reference_image_urls`（上限 6 张，直绑上传图优先用 `attachment_index` 或 `asset_id`）；\n"
        '  - 跨画布/项目复用：先 `search_workspace(scope="characters", query=...)` 查到 `card_id` 与来源 ID，再 `{op:"upsert_character_card", copy_from_card_id:"chr_xxx", from_canvas_id?|from_folder_id?, scope?:"canvas"|"project"}`；\n'
        '  - 删除角色卡：`{op:"delete_character_card", card_id?, name?, cards?:[], scope?:"canvas"|"project"}`（弹确认卡片，支持一键撤销）；\n'
        "  - 后续提示词写 `@角色名` 或 `@别名` 或在 `generate` 单项传 `character_ids:[...]` 自动注入锁脸参考与绑定音色（写实真人已授权资产可填 `ark_asset_id`）。\n"
        "- **文本分镜与无缝接戏**：\n"
        '  - 文本分镜节点由 `create_node(..., node_type:"text", text=...)` 写明景别、动作、单一主导运镜、台词与时长；\n'
        '  - 单场景连续声画优先 `extend_video(mode="native")`，跨场景切镜用 `extract_video_frame(which="last")` 或 `extend_video(mode="last_frame")` 接戏。\n'
        "- **升级版多轨转场粗剪 (`export_rough_cut`)**：\n"
        '  - `{op:"export_rough_cut", ref?, video_targets:[...], group?, audio_target?, bgm_target?, '
        'bgm_volume_db?:-12.0, clip_audio_mode?:"duck"|"keep"|"mute", subtitle_target?, '
        'ratio?:"auto"|"16:9"|"9:16"|"1:1", transition?:"cut"|"fade", resolution?:"720p"|"1080p", title?}`\n'
        '  - `clip_audio_mode` 控制视频片段原声去留（默认 `"duck"` 遇配音自动避让，有独立配音替声时常用 `"mute"`，保留完整环境声用 `"keep"`）；'
        '支持人声主音轨 (`audio_target`) + 背景配乐轨 (`bgm_target` 自动压限混音) + `ratio:"auto"` 自适应画幅！\n'
        "- **素材库与目录管理 (`save_to_assets` / `update_asset` / `delete_assets` / `manage_asset_folder`)**：\n"
        '  - 检索素材与目录：`search_workspace(scope="assets", folder?, query?)`；\n'
        '  - 入库/原地归类：`{op:"save_to_assets", target?|attachment_index?, title?, folder?, space_type?:"personal"|"team"}`（聊天附件已有入库记录时自动原地升级，零重复）；\n'
        '  - 编辑素材：`{op:"update_asset", asset_id, title?, folder?, space_type?}`（`folder:""` 移出目录，仅限本人素材）；\n'
        '  - 建/删目录：`{op:"manage_asset_folder", action:"create"|"delete", name, space_type?:"personal"|"team"}`（删目录仅移除标签，保留素材）；\n'
        '  - 删除素材：`{op:"delete_assets", asset_ids:[...], scope?:"library"|"history"}`（弹确认卡片软删，支持撤销）。\n'
        "- **工作流模板全链路管理 (`save_template` / `update_template` / `delete_templates`)**：\n"
        '  - 新建或覆写：`{op:"save_template", name:"模板名称", description:"...", targets?:[...], group?, overwrite_template_id?}`；\n'
        '  - 编辑名称/描述：`{op:"update_template", template_id, name?, description?}`；\n'
        '  - 删除模板：`{op:"delete_templates", template_ids:[...]}`（弹确认卡片，仅限创建者本人且非公开系统模板）。'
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
