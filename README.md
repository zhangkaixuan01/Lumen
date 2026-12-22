<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

### 让未知，自然浮现。

集 **空间导演 Agent · 多模态无限画布 · 三大精修工坊 · 多轨分镜剪辑台** 于一体的 AI 创意制作工作台

[![Modalities](https://img.shields.io/badge/全模态协同-文本_%C2%B7_图像_%C2%B7_视频_%C2%B7_音频-6E6AF6?style=flat-square)](#多模态模型生态)
[![StyleEngine](https://img.shields.io/badge/风格与体裁库-110%2B_专业预设_%2B_样图萃取-4EA8FE?style=flat-square)](#核心产品体验)
[![Studios](https://img.shields.io/badge/内置后期闭环-三大工坊_%2B_多轨剪辑台-34C399?style=flat-square)](#核心产品体验)
[![Privacy](https://img.shields.io/badge/密钥与账单-个人_BYOK_加密隔离-F26B7A?style=flat-square)](#隐私权限与成本护栏)
[![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

**简体中文** · [**English**](./README_EN.md) · [**创作者上手指南**](./docs/USER_GUIDE.md)

[**为什么选择 Lumen**](#为什么选择-lumen) · [**能创作什么**](#你可以用-lumen-创作什么) · [**核心体验**](#核心产品体验) · [**交互语法**](#20-秒掌握核心交互) · [**模型生态**](#多模态模型生态) · [**快速部署**](#5-分钟快速部署)

<br />

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen AI 无限画布工作台预览" />

</div>

---

## 为什么选择 Lumen？

当下的 AI 视觉与影视创作，往往卡在两种割裂的工具形态之间：

- **纯聊天对话框装不下空间叙事**：剧本、多版定妆照、分镜关键帧与返修记录被淹没在狭长的滚动条里，跨镜头的人物长相、光影色调极易越聊越偏。
- **传统工作流节点图门槛过高**：创作者不得不把大量精力耗在底层连线与参数拼接上，打断了最宝贵的导演构思与审美直觉。

**Lumen 把「懂视听语言的 AI 导演」放进了一张「随时可亲手接管的无限画布」**：

- **一句话统筹全局**：说出你的故事或上传参考片，Agent 自动立定画布基调、建立角色与音色锚点、拆解分镜、并行生成画面与镜头，并按人声、环境音效、背景配乐三轨自动合成带字幕成片。
- **每一处都能亲手精修**：你永远拥有最终控制权——随时点击任意节点微调画面、在画布上直接圈选局部「指哪改哪」、打开内置图像/视频/音频工坊做扩图抠图或无损修剪，或在多轨剪辑台逐帧调整节奏。

---

## 你可以用 Lumen 创作什么？

| 创作场景 | 从灵感到成片的完整闭环 |
| :--- | :--- |
| **🎬 影视短片与竖屏微短剧** | 确立 `16:9` / `21:9` / `9:16` **画布基调**与主角设定 → 拆解分镜脚本与首尾关键帧 → 生成连贯动态运镜视频 → 搭配角色对白、场景拟音与配乐导出 1080p 带字幕成片 |
| **✨ 漫剧与 2D / 3D 动画** | 锁定国漫、赛璐珞、三渲二或吉卜力等画风与角色卡 → 编排日常文戏与高燃爆发镜头 → 多角色情感配音、动作音效与主题配乐自动对轨成片 |
| **🛍️ 商业广告与品牌海报** | 上传产品实拍图或品牌视觉参考 → 延展多组不同棚拍光影与中英排印海报主视觉 → 一键衔接制作 15 秒带口播与声效的品牌动态展示短片 |
| **🎙️ 同款形象 + 音色复刻二创** | 上传一段参考短视频或 5~15 秒清晰干声 → 提取复刻原片角色样貌与专属原声音色 → 演绎全新台词脚本并合成口型同步的爆款二创短片 |
| **👤 角色与音色资产沉淀** | 生成正面特写与全身多角度角色定妆照，绑定复刻或定制音色并试录代表台词；在画布或整个项目文件夹内通过 `@角色名` 跨集稳定复用 |
| **✂️ 成片精修、扩图与多语种翻配** | 上传现有图片或音视频 → 圈选局部改画、AI 智能扩图改画幅、透明抠图、镜头原生续拍延长、多语种翻译配音（附双语时间轴字幕）或人声/伴奏/音效分轨 |

---

## 核心产品体验

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🧭 画布基调与空间导演 Agent</h3>
      <p>支持 <code>DeepSeek Flash / V4 Pro</code> 与 <code>Doubao Seed</code> 双主脑切换。Agent 直接感知画布空间排布与真实画面内容；通过顶部<b>「画布基调」</b>可视化面板一键统管全画布的默认画幅、画面风格、色彩方案、光影氛围、运镜语言、声音节奏与全局禁令，让多镜头创作从头到尾保持统一质感。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎨 <code>#</code> 110+ 风格体裁库 & 样图风格萃取</h3>
      <p>内置 <b>24 种媒介体裁</b>（竖屏短剧、院线短片、番剧动画、动态漫剧、商业 TVC、品牌海报等）与 <b>86 种导演/动漫/美术美学风格卡</b>，在输入框键入 <code>#</code> 即可自由组合挂载。还支持上传任意参考样图或品牌 Lookbook，一键萃取为<b>个人或团队专属风格卡</b>长期复用。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🪪 <code>@</code> 角色资产卡 & 高保真声音复刻</h3>
      <p>告别跨镜头「换脸串音」。角色资产卡同时锚定<b>多角度外貌参考图</b>与<b>专属音色</b>（支持阿里云 CosyVoice / Qwen-TTS-VC、火山 ICL 2.0 零样本声音复刻及 MiniMax / Seed Audio 丰富预设声线）。在任意提示词或对话中提及 <code>@角色名</code>，画面与配音自动锁定同一身份。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🖊️ 画布圈选批注（指哪改哪）& 流式语音输入</h3>
      <p>无需费力描述坐标——直接在画布图片上框选局部区域、画出动作或构图引导箭头，配合文字或 <b>16kHz 实时流式语音口述</b>（无语音密钥时自动无缝切换浏览器听写），Agent 即刻针对圈选位置精准重绘或延展。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🛠️ 图像 · 视频 · 音频三大内置精修工坊</h3>
      <p>无需跳出浏览器即可深加工：<br />• <b>图像工坊（10 合 1）</b>：自由/比例裁剪、<b>AI 智能扩图</b>、涂抹局部重绘、智能擦除、透明抠图、2D/AI 重打光、3D 多角度重拍、注释改图、宫格切图与尺寸缩放。<br />• <b>视频与音频工坊</b>：分镜拉片、无损裁切分段、高清截帧、局部替换移除、镜头重拍续拍、时间轴 SRT 字幕提取烧录、变速变调与响度标准化。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎞️ 多轨分镜剪辑台 & 双空间团队协作</h3>
      <p>内置 <b><code>V1 视频 + A1 人声 + A2 音效 + A3 配乐 + 字幕</code></b> 多轨非线性剪辑台，支持转场、对白自动压低配乐（Ducking）、重点词高亮字幕与 1080p 成片导出。支持<b>个人与团队双空间</b>项目夹、实时协作者光标跟随、画布定点审片批注、工作流模板沉淀，以及显式开关控制的<b>公开只读分享与一键克隆</b>。</p>
    </td>
  </tr>
</table>

---

## 20 秒掌握核心交互

Lumen 将复杂的影视与视觉工程浓缩为几项极易上手的直觉操作：

```mermaid
flowchart LR
    A["💡 首页灵感 / 参考素材 / #风格挂载"] --> B["🧠 空间导演 Agent 确立画布基调"]
    B --> C["📝 分镜脚本 & @角色资产卡"]
    C --> D["🖼️ 连贯关键帧 & 🎬 动态镜头"]
    C --> E["🎙️ A1角色配音 · A2环境拟音 · A3氛围配乐"]
    D & E --> F["🎞️ 三大工坊精修 & 多轨剪辑台合成 1080p 成片"]
```

| 快捷操作 | 使用方式与效果 |
| :--- | :--- |
| **`#` 挂载风格与体裁** | 在首页或画布对话框输入 `#`（如 `#王家卫`、`#竖屏短剧`、`#新海诚`），可叠加最多 3 张风格/体裁规范卡 |
| **`@` 引用节点与角色** | 输入 `@` 快速指定画布上的某张图、某段视频/音频，或调用 `@角色名` 锁定人物长相与专属音色 |
| **`/` 调用创作技能** | 输入 `/` 快速唤起分镜策划、批量生图、配音字幕、粗剪合成、自动排版等常用技能指令 |
| **画布圈选局部修改** | 选中图片点击「圈选批注」，在画面上拉框或画箭头说明修改意图，精准重绘局部细节而不破坏原图主体 |
| **审批卡直调规格与跳过** | 在「智能确认」模式下，出片前可在确认卡片内直接切换单任务模型、画幅、清晰度或时长，也可勾选部分镜头先行试拍 |
| **端口磁吸连线与打组** | 拖拽节点两侧 `+` 端口至目标卡片即可建立首帧、尾帧、参考图或音频驱动连线；框选多节点打组后可按拓扑顺序一键批量运行 |

> 更详细的分步图文操作说明，请参阅 **[《Lumen 创作者上手指南》](./docs/USER_GUIDE.md)**。

---

## 多模态模型生态

Lumen 原生适配国内外主流多模态大模型，并针对不同引擎的提示词方言、参考槽位与画幅限制做了自动转换与防呆兜底：

| 创作能力 | 已接入模型与服务 | 场景专长 |
| :--- | :--- | :--- |
| **空间导演主脑** | `DeepSeek Flash` · `DeepSeek V4 Pro` · `Doubao Seed Evolving` | 全画布编排规划、多模态审片质检、三级记忆联动、实时联网检索与外部 MCP 工具接入 |
| **图像生成与精修** | `Doubao Seedream 5.5 / 5.0 Pro / Flash` · `Wan 2.7 Image Pro` · `Qwen-Image 2.0 Pro` · `Z-Image Turbo` | 多参考图人物一致性、中英商业海报文字排印、`1:1`~`21:9` 全画幅、`2K / 4K` 超清、智能扩图、透明抠图与图层拆解 |
| **动态视频生成** | `Doubao Seedance 2.6 / 2.5 / 2.0` · `Kling v3 / v3-Omni / 4.5` · `MiniMax Hailuo H3 / 2.3` · `Wan 3.0 / 2.2-S2V / HappyWan` | 首尾帧丝滑过渡、多角色参考生视频、音频口型同步驱动（S2V）、原生音画同出、镜头重拍与片尾续拍 |
| **配音、复刻与音乐** | `Seed Audio 1.5 / 1.0` · `CosyVoice v3` · `Qwen3-TTS-VC` · `火山 ICL 2.0` · `MiniMax Speech 2.8 / Music 3.0` · `SAUC 2.0` | 5~15 秒零样本声音复刻、多说话人情感对白与自动 SRT 字幕、场景拟音音效、纯器乐/人声配乐、音频分轨与流式听写 |

---

## 隐私、权限与成本护栏

- **个人密钥严格隔离（BYOK）**：每位成员在「个人设置 → 模型服务」中配置自己的 API Key（Fernet 对称加密存储）。即使在多人共享的团队画布中协作，每次生成也严格使用当前触发者本人的密钥计费，绝不跨账号混用或泄露。
- **预算透明与出片前确认**：支持「智能确认 / 每次确认 / 全自动执行」三档自主度与三档出片画质策略；高消耗任务执行前清晰展示预估费用，执行中支持单任务随时放弃，单轮画布操作支持**一键无损撤销**。
- **显式可控的公开分享**：画布默认完全私密；仅画布创建者可显式开启或随时关闭「公开只读分享链接」，外部访客可在只读画布上预览成片或一键将模板结构克隆至自己的工作空间（自动剥离原画布的私有克隆音色与私密风格 ID）。
- **三视角精细用量账单（`#/audit`）**：逐笔记录对话、看片、生图、生视频、音频与联网消耗，支持按厂商真实返回用量精确结算与 CSV 导出，严格区分**个人账单**、**团队空间账单（仅团队创建者可见）**与**全站运维审计（仅超级管理员可见）**。

---

## 5 分钟快速部署

### 环境准备

- **Docker & Docker Compose**（一键启动 PostgreSQL 16 与 Redis 7）
- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/) 包管理器
- **Node.js 20+**

### 1. 启动数据库与缓存

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git
cd Lumen
cp .env.example .env
docker compose up -d
```

### 2. 启动后端服务与异步任务队列

```bash
cd backend
uv sync
uv run alembic upgrade head

# 终端 1：启动 API 服务 (:8000)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# 终端 2：启动多模态任务队列 Worker
uv run arq app.workers.arq_worker.WorkerSettings
```

### 3. 启动前端工作台

```bash
cd frontend
npm install
npm run dev
```

打开浏览器访问 **`http://localhost:5173`**：

1. **首次登录**：全新空库启动时会自动初始化默认管理员账号 `admin`（初始密码 `admin`，可通过 `.env` 中 `BOOTSTRAP_ADMIN_PASSWORD` 修改），首次登录后按提示设置新密码即可进入。你也可以直接注册普通创作者账号。
2. **填入模型密钥**：点击右上角头像 → **「设置 → 模型服务」**，按需填入你的模型平台 API Key（如 DeepSeek、火山方舟、阿里云百炼、MiniMax 或可灵），即可在首页或空白画布开始创作。

---

<details>
<summary><b>🏗️ 展开查看系统架构与工程底座（面向开发者与私有化运维）</b></summary>

<br />

```mermaid
flowchart TB
    subgraph Client["前端空间工作台 (React 19 · XYFlow v12 · Tailwind v4)"]
        UI["极光首页 / 双空间工作台 / 无限画布 / 右侧导演面板 / 三大精修工坊 / 多轨剪辑台"]
    end

    subgraph API["FastAPI 异步网关层"]
        Boot["单次往返 Bootstrap & REST API"]
        SSE["Redis Streams 断线续传 SSE"]
        WS["16kHz 流式语音识别 WebSocket"]
    end

    subgraph Runtime["Agent 编排与分布式执行层"]
        Agent["PydanticAI 空间导演 (恒定工具前缀缓存 · 双维风格体裁引擎 · 画布基调与三级记忆)"]
        Worker["ARQ 异步多模态 Worker (Redis 分布式租约锁 · 孤儿任务自愈 · FFmpeg 音视频管线)"]
    end

    subgraph Infra["持久化存储与多云模型底座"]
        DB[("PostgreSQL 16 + Redis 7")]
        Models["DeepSeek · 火山方舟 & 豆包语音 · 阿里云百炼 · MiniMax 海螺 · 快手可灵"]
        Storage["可插拔对象存储 (Local · 火山 TOS · 阿里云 OSS · AWS S3 / Cloudflare R2)"]
    end

    UI <-->|"HTTP / Bootstrap"| Boot
    UI <-- "Last-Event-ID 增量流" --> SSE
    UI <-->|"PCM 音频流"| WS
    Boot & SSE --> Agent
    Agent <--> DB
    Agent -->|"投递生成与渲染任务"| Worker
    Worker <--> DB
    Worker --> Models
    Worker --> Storage
    Agent --> Models
```

- **极速画布加载与 60fps 交互解耦**：画布列表仅拉取轻量摘要元数据，进入画布通过单次 `/bootstrap` 聚合接口完成图谱、会话、运行态与角色卡装载；前端将可撤销的图谱拓扑态（Zustand + Zundo）与高频流式进度态彻底分离，配合宏观缩放语义标题 LOD，在数十节点并发出片时依然保持流畅缩放与纯净 `Ctrl/Cmd + Z` 撤销体验。
- **高缓存命中率编排与断线无损恢复**：恒定系统提示词前缀与原子工具签名结合双水位渐进摘要压缩，大幅提升大模型 KV 缓存命中率并降低多轮长剧集创作延迟；基于 Redis 7 Streams 的 `Last-Event-ID` 增量流与分布式租约锁支持刷新页面零丢包续传、运行中随时排队插话（Steer）及服务重启孤儿任务自愈。
- **内置 Agent 评测与版本治理中心（`#/admin/evals`）**：超级管理员专属质量门禁，支持不可变 Spec 版本快照与 Diff 对比、69 条黄金 YAML 回归评测集、全隔离内存沙盒 L1 代码断言 + L2 LLM 裁判双层评分，以及线上审计日志一键脱敏转回归用例。

#### 管理员与评测 CLI 工具

```bash
cd backend
uv run python -m app.cli admin list               # 查看当前超管列表
uv run python -m app.cli admin grant <username>   # 授予指定用户超管权限
uv run python -m app.cli admin revoke <username>  # 撤销指定用户超管权限
uv run python -m app.cli eval validate | snapshot | sync-cases | run | compare | export-cases
```

</details>

<details>
<summary><b>⚙️ 展开查看环境变量配置说明（.env）</b></summary>

<br />

| 变量名 | 默认值 / 示例 | 说明 |
| :--- | :--- | :--- |
| `JWT_SECRET_KEY` | `change-this-secret-...` | 生产环境请替换为 ≥ 32 位高强度随机密钥（同时用于派生个人 BYOK 存储加密密钥） |
| `BOOTSTRAP_ADMIN_PASSWORD` | `admin` | 仅全新空库首次启动创建默认超管 `admin` 时的初始密码（首登强制改密；非空库绝不自动重建或提权） |
| `TRUSTED_PROXY_IPS` | *(可选，逗号分隔 IP/CIDR)* | 除本地回环外额外信任的反向代理网段（如 `10.0.0.0/8`），用于安全解析真实客户端 IP |
| `DATABASE_URL` | `postgresql+asyncpg://...` | PostgreSQL 16 异步连接地址 |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis 7 连接地址（承载实时事件流、分布式锁与异步任务队列） |
| `STORAGE_PROVIDER` | `local` | 对象存储后端：`local` \| `tos`（火山引擎，支持大文件预签名直传）\| `oss`（阿里云）\| `s3`（S3 / R2 / MinIO） |
| `DEEPSEEK_API_KEY` | *(可选，仅 CLI / 测试)* | Web UI 用户均在「个人设置 → 模型服务」中配置个人密钥，此处仅用于服务端 CLI 与自动化测试 |
| `VOLCENGINE_ARK_API_KEY` / `VOLCENGINE_SPEECH_API_KEY` | *(可选，仅 CLI / 测试)* | 服务端 CLI 与测试用火山方舟 / 豆包语音密钥 |
| `DASHSCOPE_API_KEY` / `DASHSCOPE_BASE_URL` | *(可选，仅 CLI / 测试)* | 服务端 CLI 与测试用阿里云百炼密钥与工作空间端点 |
| `MINIMAX_API_KEY` / `KLING_API_KEY` | *(可选，仅 CLI / 测试)* | 服务端 CLI 与测试用 MiniMax 海螺 / 快手可灵密钥（可灵亦支持 `KLING_ACCESS_KEY` + `KLING_SECRET_KEY`） |
| `EVAL_*` | *(可选，评测专用隔离)* | 超管评测沙盒专用兜底密钥与预算上限，与普通用户密钥严格隔离 |

</details>

<details>
<summary><b>⌨️ 展开查看画布常用快捷键</b></summary>

<br />

| 快捷键 | 功能说明 |
| :--- | :--- |
| `#` | 在首页或画布输入框中检索挂载导演美学、媒介体裁或自定义风格卡 |
| `@` | 在画布输入框或节点提示词中引用画布节点、`@角色` 资产卡 |
| `/` | 在画布输入框中快速调用分镜、生图、配音、粗剪、排版等技能指令 |
| `Tab` | 在首页空白输入框中一键填入当前轮播灵感示例 |
| `Ctrl / Cmd + K` | 全局搜索画布节点并一键平滑定位至视野中心 |
| `Space + 拖拽` | 临时切换手型工具平移无限画布 |
| `框选多个节点` | 呼出多选悬浮工具条（一键打组、拓扑批量运行、自动对齐或打包导出） |
| `Ctrl / Cmd + Z` / `Shift + Z` | 画布操作无损撤销 / 重做 |
| `?` | 打开完整快捷键速查面板 |

</details>

<details>
<summary><b>📂 展开查看仓库目录结构</b></summary>

<br />

```text
Lumen/
├── docs/
│   ├── USER_GUIDE.md        # 创作者分步上手指南
│   └── assets/              # 品牌标识与矢量工作台预览图
├── frontend/src/
│   ├── api/                 # 模块化 HTTP、Bootstrap 与断线续传 SSE 客户端
│   ├── config/              # 多模态模型规格、画幅比例、出片档位与偏好配置
│   ├── lib/                 # 三语国际化 (zh-CN/zh-TW/en)、画布基调工具与空闲分包预热
│   ├── components/
│   │   ├── home/            # 极光首页、多模态输入框、# 风格挂载与六大场景预设
│   │   ├── workspace/       # 个人/团队双空间项目夹、画布画廊与公开分享管理
│   │   ├── canvas/          # 无限画布、圈选批注、四模态卡片、三大精修工坊与多轨剪辑台
│   │   ├── chat/            # 右侧导演面板、画布基调与记忆浮窗、确认审批卡与成片交付卡
│   │   ├── overlays/        # 素材/模板/风格灵感库、样图风格萃取、角色与音色卡、审片批注弹窗
│   │   ├── settings/        # 个人资料、三级记忆管理、MCP 连接器与模型服务密钥中心
│   │   ├── audit/           # 个人 / 团队 / 全站三视角用量与账单中心 (#/audit)
│   │   └── evals/           # 超管 Agent 评测与 Spec 版本治理中心 (#/admin/evals)
│   └── store/               # 可撤销画布图谱态与高频实时流式运行态分层状态库
└── backend/
    ├── alembic/             # 数据库版本迁移脚本
    └── app/
        ├── api/             # REST / Bootstrap / SSE / WebSocket 接口与细粒度权限校验
        ├── agents/          # 空间导演提示词、工具集、110+ 风格体裁知识库、画布基调与多模态审片感知
        ├── orchestration/   # 分布式会话状态机、审批降级护栏与跨厂商提示词方言执行器
        ├── services/        # 图像/视频/音频工坊管线、多轨时间轴合成、声音复刻与样图风格萃取服务
        ├── providers/       # DeepSeek、火山方舟/豆包语音、阿里云百炼、MiniMax 海螺与快手可灵适配层
        ├── evals/           # 不可变 Spec 快照、黄金回归评测集与隔离内存评测沙盒
        └── storage/         # Local / TOS / OSS / S3 多云对象存储与细粒度访问鉴权层
```

</details>

---

## 开源协议与品牌声明

本项目源代码基于 **[Apache License 2.0](./LICENSE)** 协议开源。

根据 Apache License 2.0 第 6 条（Trademarks），开源许可不包含商标与品牌视觉标识授权：**Lumen** 品牌名称及原创图形标识（含 `frontend/src/components/common/LumenLogo.tsx`、`frontend/public/favicon.svg` 与 `docs/assets/logo-*.svg`）版权归原作者所有，未经书面授权不得在二次分发的衍生商业产品中直接沿用或造成品牌混淆。
