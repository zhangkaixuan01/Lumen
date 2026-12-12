<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

### 让未知，自然浮现。

面向短片分镜、视觉设计与多模态创意生产的 **AI-Native 智能无限画布工作台**

[![Modalities](https://img.shields.io/badge/Modalities-Text_%C2%B7_Image_%C2%B7_Video_%C2%B7_Audio-9496FD?style=flat-square)](#多模态能力矩阵)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_%C2%B7_XYFlow_v12_%C2%B7_Tailwind_v4-6EAFFE?style=flat-square)](#系统架构与工程特性)
[![Backend](https://img.shields.io/badge/Backend-FastAPI_%C2%B7_PydanticAI_%C2%B7_ARQ-42CCA5?style=flat-square)](#系统架构与工程特性)
[![BYOK](https://img.shields.io/badge/Privacy-BYOK_Fernet_Isolation-FF6F78?style=flat-square)](#安全与成本护栏)
[![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

**简体中文** · [**English**](./README_EN.md)

[**为什么选择 Lumen**](#为什么选择-lumen) · [**核心体验**](#核心工作台体验) · [**创作流程**](#多模态空间创作流) · [**系统架构**](#系统架构与工程特性) · [**能力矩阵**](#多模态能力矩阵) · [**快速启动**](#5-分钟快速启动)

<br />

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen Spatial AI Studio Preview" />

</div>

---

## 为什么选择 Lumen？

多模态创作长期受困于两种割裂的交互范式：

- **线性对话流难以承载空间叙事**：分镜脚本、多版参考图与镜头修改记录被埋没在冗长的聊天滚动条里，跨镜头视觉一致性极易失控。
- **传统节点图门槛高、机械繁琐**：创作者被迫把精力消耗在底层参数拼接与手动连线上，打断了最关键的直觉构思。

**Lumen 将「空间导演 Agent」与「可直觉触控的多模态无限画布」深度融合**：

- **全图感知与自动编排**：右侧常驻 Agent 直接理解画布拓扑与节点视觉画面，从剧本拆解、关键帧建卡、上下游引用连线、分组排版到批量并行出片一气呵成。
- **任意粒度随时亲手接管**：既可用自然语言全局调度，也能随时点击任意卡片微调提示词、输入 `@` 锚定画布节点或 `@角色` 资产卡、在画面上直接框选批注，或进入内置图像 / 视频 / 音频工坊与故事板粗剪台逐帧精修。

---

## 核心工作台体验

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🎬 空间导演 Agent 与角色一致性</h3>
      <p>直接操控画布图谱的创意导演。支持五档自适应思考深度、实时联网检索、三级长期记忆、生图后自动多模态审片、运行中随时插话纠偏（Steer）、单轮原子回滚，以及跨镜头 <code>@角色</code> 资产卡身份与画风锚定。</p>
    </td>
    <td width="50%" valign="top">
      <h3>⚡ 四模态原生节点 & DAG 拓扑并行</h3>
      <p>内置<b>文本、图像、视频、音频</b>四类原生卡片与三档出片路由（分层均衡 / 全高清旗舰 / 全极速样片）。支持拖拽或粘贴多模态参考素材并滚轮缩放灯箱审看；连线即注入跨模态上下文，打组后按有向无环图（DAG）<b>同层并行、跨层串行</b>一键执行。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🖊️ 画布框选局部批注（Circle-to-Agent）</h3>
      <p>指哪改哪的空间视觉交互。直接在画布任意画面上框选局部区域、绘制运镜或构图指向箭头并附上文字 / 语音说明，系统自动提取局部裁切图与二值重绘蒙版交由 Agent 精准重绘或延展。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎞️ 内置三大精修工坊 & 故事板粗剪台</h3>
      <p>浏览器内闭环打磨：<b>图像工坊</b>支持智能裁切、蒙版重绘、重新打光、主体抠图、宫格切分与 3D 多机位视角重构；<b>视频与音频工坊</b>支持无损修剪、关键帧提取、字幕烧录、重拍续拍与波形淡入淡出；<b>故事板播放器</b>支持粗剪连播、拼接成片导出与 PDF 分镜单生成。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🎙️ 全场景低延迟流式语音输入</h3>
      <p>右侧 Agent 面板、画布底部常驻指令栏、节点参数框与框选批注工具条全线接入 16kHz WebSocket 流式语音识别（无语音密钥时自动无缝回退浏览器本地听写），口述灵感边说边上屏。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🗂️ 双空间团队协作、审片批注与模板沉淀</h3>
      <p>支持个人与团队双空间项目夹管理、批量多选归整、自定义裁剪头像全站同步、多人在线光标跟随与细粒度编辑授权审批、画布定点审片讨论串、成熟分镜组沉淀为可复用<b>工作流模板</b>，以及公开只读分享与成片一键打包 ZIP。</p>
    </td>
  </tr>
</table>

---

## 多模态空间创作流

```mermaid
flowchart LR
    A["💡 创意输入 / 参考图 / 框选批注"] --> B["🧠 Lumen 空间导演 Agent"]
    B --> C["📝 分镜脚本节点"]
    C --> D1["🖼️ 首帧概念图 (@角色)"]
    C --> D2["🖼️ 尾帧概念图 (@角色)"]
    D1 & D2 --> E["🎬 首尾帧过渡视频"]
    E --> F["🎵 情感配音 + 自动时间轴字幕"]
    F --> G["🎞️ 工坊精修 / 故事板粗剪 / 模板与 ZIP 交付"]
```

1. **构思与参考注入**：在首页或画布指令栏输入想法，支持拖拽 / 粘贴最多 6 份图像与音视频参考素材（支持全屏滚轮无级缩放预览），并按需开启实时联网检索与出片质量档位。
2. **空间拆解与自动排版**：Agent 在画布上构建分镜脚本与镜头节点、自动挂载参考连线并归入场景分组，随时支持一键 `ELK` 有向图自动排版。
3. **跨模态演进与审片**：结合 `@角色` 设定卡与 `@节点标题` 组合多张参考画面，驱动首尾帧平滑运镜视频生成，并为配音节点自动挂载对齐的字幕节点。
4. **工坊精修与成片交付**：进入图 / 视 / 音精修工坊微调细节，在故事板粗剪台连播审片，一键导出合并视频、PDF 分镜表、ZIP 工程资产包或沉淀为团队模板。

---

## 系统架构与工程特性

```mermaid
flowchart TB
    subgraph Client["前端空间工作台 (React 19 · XYFlow v12 · Zustand + Zundo)"]
        UI["着陆页 / 双空间画廊 / 无限画布 / 右侧 Agent 面板 / 三大精修工坊"]
    end

    subgraph API["FastAPI 异步网关层"]
        Boot["单次往返 Bootstrap & REST API"]
        SSE["Redis Streams 断线续传 SSE"]
        WS["16kHz 流式语音识别 WebSocket"]
    end

    subgraph Runtime["Agent 编排与分布式执行层"]
        Agent["PydanticAI 空间导演 (恒定 12 工具 KV-Cache 架构 · 三级记忆)"]
        Worker["ARQ 异步多模态 Worker (Redis 分布式租约锁 · 孤儿任务自愈)"]
    end

    subgraph Infra["状态存储与多云模型底座"]
        DB[("PostgreSQL 16 + Redis 7")]
        Models["DeepSeek (/responses) · 火山方舟 Seedream / Seedance · 豆包语音"]
        Storage["可插拔对象存储 (Local · 火山 TOS · 阿里云 OSS · S3 / R2)"]
    end

    UI <-->|"HTTP / Bootstrap"| Boot
    UI <-- "Last-Event-ID 增量流" --> SSE
    UI <-->|"PCM 音频流"| WS
    Boot & SSE --> Agent
    Agent <--> DB
    Agent -->|"投递生成与工坊任务"| Worker
    Worker <--> DB
    Worker --> Models
    Worker --> Storage
    Agent --> Models
```

- **毫秒级画布首帧响应**：画廊列表采用 `include_graph=false` 轻量元数据查询，进入画布通过单次 `/bootstrap` 聚合接口一次性装载拓扑、历史消息、活跃运行态与角色卡；配合空闲期核心分包预热（Idle Preload）与 13 个重型工坊弹窗按需懒加载，显著压缩首屏可交互耗时。
- **高命中率 KV Prefix Cache 编排**：Agent 保持恒定不变的系统提示词前缀与 12 项原子工具签名，结合 `120K / 160K` 双水位渐进上下文摘要压缩，在长链路多轮创作中最大化复用大模型 KV 缓存、降低推理延迟与 Token 成本。
- **断线无损续传与分布式自愈**：单通道 SSE 基于 Redis 7 Streams 与 `Last-Event-ID` 游标回放，刷新页面或网络抖动零丢包恢复进度；ARQ 任务采用 Redis 分布式租约锁，服务重启后自动识别并自愈孤儿任务。
- **拓扑态与高频流式态解耦**：前端将可撤销的画布图谱拓扑（Zustand + Zundo 时间旅行栈）与高频进度/流式文本运行态彻底分离，保证多节点并发生成时 60fps 丝滑缩放平移与纯净的 `Ctrl/Cmd + Z` 撤销体验。

---

## 多模态能力矩阵

| 创作维度 | 接入引擎 | 核心能力亮点 |
| :--- | :--- | :--- |
| **空间导演 Agent** | `DeepSeek V4 Pro` / `DeepSeek Flash` | 全画布空间规划、三级持久化记忆、多模态看图审片、五档思考深度自适应、实时联网与网页精读 |
| **图像生成与工坊** | `Doubao Seedream` | 文生图、多参考图融合、`1:1` ~ `21:9` 全画幅、`1K / 2K / 4K` 分辨率、局部蒙版重绘、重打光、抠图与多机位重构 |
| **电影级视频生成** | `Doubao Seedance` | 多参考图生视频、图生视频、**首尾帧精准运镜过渡**、尾帧一键续拍、原生音画同出、`480P` 样片与 `1080P` 旗舰成片 |
| **配音、配乐与听写** | `Seed Audio` · `SAUC 2.0` | 多角色情感配音（自动挂载时间轴字幕节点）、背景音乐 / 音效生成、无损波形裁剪淡入淡出、16kHz 流式语音听写 |
| **剧本与分镜文案** | `Doubao Seed 2.1` / `DeepSeek` | 剧本扩写、分镜表结构化拆解、提示词润色、全屏沉浸式 Markdown 编辑与多版本历史对比 |

---

## 安全与成本护栏

- **严格个人密钥隔离（BYOK）**：每位创作者在「设置 → 模型服务」中独立配置个人 DeepSeek、火山引擎与阿里云百炼密钥，服务端经 Fernet 对称加密落盘；无论是个人空间还是团队协作画布，模型调用均严格按触发者身份隔离计费，绝不跨账号混用。
- **全链路用量审计与三视角成本中心（`#/audit`）**：完整记录全站每一笔 LLM 对话、会话压缩、VLM 理解、生图、生视频、音频、ASR 与联网搜索调用；自动按厂商真实返回 `usage` 做**事后精确结算**，保留第三方 `vendor_task_id` / `vendor_request_id` 便于账单对账，并支持 CSV 导出。严格后端三视角隔离：**个人视角**（仅看本人）、**团队视角**（仅团队 Owner 可见团队空间消耗且隐藏成员客户端 IP）、**全站视角**（仅超管可见全站用户与客户端 IP 排查）。
- **默认超管首登强制改密 & 账号安全**：仅在全新空库（`users` 表为空）启动时自动引导默认超级管理员 `admin`（初始密码 `admin`，可通过 `.env` 的 `BOOTSTRAP_ADMIN_PASSWORD` 自定义），**首次登录后后端硬拦截全部业务接口并强制修改为 ≥ 6 位非纯空格新密码**（已有用户的数据库绝不会自动重建或提权 `admin`）；修改密码后旧 JWT 自动失效，所有用户均可在「设置 → 个人资料」自助修改密码。
- **预算透明与高消耗人工确认（HITL）**：实时展示上下文窗口水位、KV 缓存命中率与当轮预估开销；在「智能确认」模式下，批量高消耗生图生视频或删除节点操作会自动挂起并弹出审批卡片，确认后无缝恢复执行。
- **单轮变更原子回滚**：Agent 每一轮对画布的新建、修改、连线与打组均记录完整事务快照（Changeset），支持带手动编辑冲突检测的一键无损回退。
- **Agent 评测与版本治理中心（`#/admin/evals`）**：仅超级管理员可访问。自动对提示词、技能卡、工具目录与模型路由四维 Spec 生成不可变快照，支持手动维护 Changelog 与 Unified Diff 对比；内置 4 套共 60 条黄金 YAML 评测用例，并在完全隔离的内存 SQLite / Redis / Storage / Mock-Media 沙盒中运行 L1 确定性代码断言 + L2 抗注入 LLM 裁判双层评测；支持将线上审计记录一键脱敏转化为回归用例，且评测专用密钥与护栏配置与用户 BYOK 严格隔离。

---

## 5 分钟快速启动

### 环境要求

- **Docker & Docker Compose**（提供 PostgreSQL 16 与 Redis 7）
- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/) 包管理器
- **Node.js 20+**

### 1. 启动基础设施

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git
cd Lumen
cp .env.example .env
docker compose up -d
```

### 2. 启动后端 API 与异步多模态 Worker

```bash
cd backend
uv sync
uv run alembic upgrade head

# 终端 1：启动 FastAPI 服务 (:8000)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# 终端 2：启动 ARQ 多模态任务队列 Worker
uv run arq app.workers.arq_worker.WorkerSettings
```

### 3. 启动前端工作台

```bash
cd frontend
npm install
npm run dev
```

浏览器访问 `http://localhost:5173`，可使用默认超管账号登录或自行注册新账号：

- **默认超级管理员（仅全新空库自动初始化）**：用户名 `admin`，初始密码 `admin`（或 `.env` 中配置的 `BOOTSTRAP_ADMIN_PASSWORD`）。首次登录后会强制弹出修改密码页面，设置新密码（≥ 6 位非纯空格字符）后即可解锁全部功能并访问全站审计中心（右上角头像菜单 → **「用量与审计」**）。
- **管理超管权限与 Agent 评测（CLI）**：
  ```bash
  cd backend
  uv run python -m app.cli admin list               # 查看当前超管列表
  uv run python -m app.cli admin grant <username>   # 授予指定用户超管权限
  uv run python -m app.cli admin revoke <username>  # 撤销指定用户超管权限（撤销最后一位活跃超管需加 --force）
  uv run python -m app.cli eval validate | snapshot | sync-cases | run | compare | export-cases  # 校验/快照/同步/运行/对比/导出 Agent 评测
  ```
- 登录后点击右上角头像菜单进入 **「设置 → 模型服务」** 填入您的 API Key 即可开始创作（支持明暗主题切换、自助修改密码及简 / 繁 / 英三语界面）。

<details>
<summary><b>⚙️ 展开查看核心环境变量说明（.env）</b></summary>

| 变量名 | 默认值 / 示例 | 说明 |
| :--- | :--- | :--- |
| `JWT_SECRET_KEY` | `change-this-secret-...` | 生产环境请替换为至少 32 位高强度随机密钥（同时派生 BYOK 存储加密密钥） |
| `BOOTSTRAP_ADMIN_PASSWORD` | `admin` | 仅全新空库首次启动创建默认超管 `admin` 时使用的初始密码（首登强制改密；非空库绝不自动重建或提权） |
| `TRUSTED_PROXY_IPS` | *(可选，逗号分隔 IP/CIDR)* | 除本地回环（`127.0.0.1,::1`）外额外信任的反向代理 IP/网段（如 `10.0.0.0/8`），用于安全提取客户端真实 IP |
| `DATABASE_URL` | `postgresql+asyncpg://...` | PostgreSQL 16 异步连接串 |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis 7 连接串（承载 Streams 事件总线、租约锁与 ARQ 队列） |
| `STORAGE_PROVIDER` | `local` | 媒体对象存储后端，支持 `local` \| `tos`（火山引擎，支持 >5MB 预签名直传）\| `oss`（阿里云）\| `s3`（AWS / R2 / MinIO） |
| `DEEPSEEK_API_KEY` | *(可选，仅 CLI / 健康检查 / 测试)* | 仅用于服务端 CLI、健康检查与自动化测试；**Web UI 用户的模型调用严格隔离，仅使用用户在「设置 → 模型服务」中配置的个人 BYOK 密钥** |
| `VOLCENGINE_ARK_API_KEY` | *(可选，仅 CLI / 健康检查 / 测试)* | 仅用于服务端 CLI、健康检查与自动化测试；UI 用户需在个人设置配置火山方舟 BYOK 密钥（Seedream / Seedance / Seed Audio 1.5） |
| `VOLCENGINE_SPEECH_API_KEY` | *(可选，仅 CLI / 健康检查 / 测试)* | 仅用于服务端 CLI、健康检查与自动化测试；UI 用户需在个人设置配置豆包语音 BYOK 密钥（Seed Audio 1.0 / SAUC 2.0） |
| `DASHSCOPE_API_KEY` | *(可选，仅 CLI / 健康检查 / 测试)* | 仅用于服务端 CLI、健康检查与自动化测试；UI 用户需在个人设置配置阿里云百炼 BYOK 密钥与专属域名（HappyWan） |
| `EVAL_DEEPSEEK_API_KEY` / `EVAL_VOLCENGINE_ARK_API_KEY` / `EVAL_OPENAI_API_KEY` | *(可选，评测专用兜底)* | Agent 评测专用 LLM API Key（与用户 BYOK 及普通 `.env` 严格隔离；优先读取「管理后台 → 评测配置」加密落盘值） |
| `EVAL_OPENAI_BASE_URL` | *(可选)* | 评测专用 OpenAI 兼容网关地址（保存与连通性探测前均执行 SSRF 校验） |
| `EVAL_DEFAULT_CANDIDATE_MODEL` / `EVAL_DEFAULT_JUDGE_MODEL` | `deepseek:deepseek-flash` / `deepseek:deepseek-v4-pro` | 评测默认候选 Agent 模型与 L2 LLM 裁判模型（`<provider>:<model_id>` 格式，仅支持 `deepseek` / `volcengine` / `openai`） |
| `GIT_COMMIT_SHA` | *(可选)* | 无 `.git/` 目录的容器或打包部署环境下，用于标注不可变 Agent Spec 快照的 Git Commit SHA |

</details>

<details>
<summary><b>⌨️ 展开查看高频画布快捷键</b></summary>

| 快捷键 | 功能说明 |
| :--- | :--- |
| `Ctrl / Cmd + K` | 全局搜索画布节点并快速聚焦定位 |
| `@` / `/` | 在任意指令输入框中引用画布节点、`@角色` 资产卡或调用快捷创作技能 |
| `Space + 拖拽` | 临时切换手型工具平移无限画布 |
| `框选多个节点` | 呼出多选悬浮工具条（一键打组、DAG 批量运行、自动对齐或打包导出） |
| `Ctrl / Cmd + Z` / `Shift + Z` | 画布拓扑无损撤销 / 重做 |
| `?` | 打开完整快捷键参考面板 |

</details>

<details>
<summary><b>📂 展开查看项目目录结构</b></summary>

```text
Lumen/
├── docs/assets/             # README 品牌标识与高精度矢量工作台预览图
├── frontend/src/
│   ├── api/                 # 按领域模块化的 HTTP、Bootstrap 与 SSE 客户端
│   ├── config/              # 多模态模型规格、画幅、出片档位与思考强度配置中心
│   ├── lib/                 # 国际化 (zh-CN/zh-TW/en)、Z-Index 图层梯队与空闲分包预热器
│   ├── components/
│   │   ├── ui/              # 原创统一基础 UI 原语（Button / Dialog / Controls / Tooltip / Toast）
│   │   ├── common/          # 顶部导航、品牌标识与按需加载滚轮缩放灯箱 (MediaLightboxModal)
│   │   ├── home/            # 丝绸极光着陆页与多模态创作入口
│   │   ├── workspace/       # 个人/团队双空间项目夹、批量管理与画布画廊
│   │   ├── audit/           # 三视角用量与审计中心 (#/audit)、趋势图、明细表与详情抽屉
│   │   ├── evals/           # 超管 Agent 评测与版本治理中心 (#/admin/evals)、Spec Diff、双批次对比与审计转用例弹窗
│   │   ├── layout/          # 左工程导航 + 中央画布 + 右侧 Agent 面板弹性三栏壳层
│   │   ├── chat/            # 右侧 Agent 面板、审批卡片、任务进度与流式语音 Hook
│   │   ├── canvas/          # 无限画布、框选批注、四模态节点底座 (nodes/shared) 与精修工坊 (studios)
│   │   ├── overlays/        # 素材库抽屉、角色资产卡、审片批注、搜索、分享与快捷键面板
│   │   └── settings/        # 个人资料、修改密码、头像裁剪、偏好、三级记忆库与 BYOK 密钥中心
│   └── store/               # 画布可撤销拓扑态与高频流式运行态分层 Store
└── backend/
    ├── alembic/             # 数据库版本迁移脚本
    └── app/
        ├── api/             # REST / Bootstrap / SSE / WebSocket 路由与细粒度协作权限依赖
        ├── services/        # 画布运行态快照聚合与孤儿任务自愈服务
        ├── agents/          # 空间导演提示词、恒定 12 工具集、图谱变更事务引擎与多模态感知
        ├── evals/           # 不可变 Spec 快照、60 条黄金 YAML 用例、隔离内存沙盒、L1+L2 评分器与审计脱敏转换器
        ├── orchestration/   # 分布式租约锁、流式节流器、挂起唤醒状态机与直连执行器
        ├── providers/       # DeepSeek (/responses & Search) 与火山引擎 (Ark / Seed Audio) 适配层
        └── storage/         # Local / TOS / OSS / S3 多云对象存储抽象层
```

</details>

---

## 开源协议与品牌声明

本项目源码基于 **[Apache License 2.0](./LICENSE)** 协议开源。

根据 Apache License 2.0 第 6 条（Trademarks），本协议不包含商标与品牌视觉标识授权：**Lumen** 品牌名称及原创图形标识（含 `frontend/src/components/common/LumenLogo.tsx`、`frontend/public/favicon.svg` 与 `docs/assets/logo-*.svg`）版权归原作者所有，未经书面许可不得在二次分发的衍生商业产品中直接沿用混淆。
