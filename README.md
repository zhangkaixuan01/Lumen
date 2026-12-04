<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

**Describe a vision. Watch it unfold on an infinite canvas.**  
面向故事短片、视觉设计与多模态创意生产的 **AI-Native 智能无限画布工作台**

[![Modalities](https://img.shields.io/badge/Modalities-Text_%C2%B7_Image_%C2%B7_Video_%C2%B7_Audio-EE8A45?style=flat-square)](#多模态创作矩阵)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_%C2%B7_XYFlow_%C2%B7_Tailwind_v4-38bdf8?style=flat-square)](#技术底座)
[![Backend](https://img.shields.io/badge/Backend-FastAPI_%C2%B7_PydanticAI_%C2%B7_ARQ-818cf8?style=flat-square)](#技术底座)
[![BYOK](https://img.shields.io/badge/Privacy-BYOK_Encrypted_Isolation-f59e0b?style=flat-square)](#安全与成本护栏)
[![License](https://img.shields.io/badge/License-Apache_2.0-64748b?style=flat-square)](./LICENSE)

**简体中文** · [**English**](./README_EN.md)

[**核心亮点**](#为什么选择-lumen) · [**创作工作流**](#从一句话到成片的创作流) · [**多模态矩阵**](#多模态创作矩阵) · [**快速部署**](#5-分钟快速启动)

<br />

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen Spatial AI Studio Preview" />

</div>

---

## 为什么选择 Lumen？

传统的线性聊天框把分镜、参考图、修改记录埋进冗长的滚动记录里；而传统节点式工作流又迫使创作者手动拼接繁琐的参数连线。

**Lumen 将「空间 AI 导演 Agent」与「可触控多模态无限画布」合二为一**：

- **说一句创意，整套分镜自动落位**：右侧 Agent 面板直接拥有整张画布的空间视野与多模态看图能力，可一次性完成剧本拆解、关键帧建卡、上下游连线、分组排版与并行出片。
- **随时亲手接管每一处细节**：双击任意卡片微调提示词、输入 `@` 引用画布节点或角色资产卡（`@角色`）、在画面上直接框选局部批注，或进入内置图像 / 视频 / 音频精修工坊与故事板粗剪台逐帧打磨。

---

## 核心产品体验

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🎬 空间导演 Agent 与角色一致性</h3>
      <p>不只是对话，而是直接操控画布的创意总监。支持五档自适应思考深度、实时联网检索、生图后自动看图审片、运行中随时插话纠偏（Steer）、单轮变更原子回滚，以及跨镜头 <code>@角色</code> 资产一致性锚定。</p>
    </td>
    <td width="50%" valign="top">
      <h3>⚡ 四模态原生节点 & 成组拓扑并行</h3>
      <p>内置<b>文本、图像、视频、音频</b>四类原生创作卡片。连线即建立跨模态上下文引用；将多张卡片打组后，可按有向无环图（DAG）<b>同层并行、跨层串行</b>一键跑通整套分镜流水线。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🖊️ 画布框选局部批注</h3>
      <p>指哪改哪的直觉空间交互。直接在画布任意区域框选画面局部、绘制运镜或构图指向箭头并附上文字 / 语音说明，局部裁切图与二值重绘蒙版将自动同步给 Agent 精准执行。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎞️ 内置三大精修工坊 & 故事板粗剪台</h3>
      <p>无需切出浏览器：<b>图像工坊</b>支持裁切、局部重绘、打光、抠图、宫格切分与多机位视角重构；<b>视频与音频工坊</b>支持无损修剪、抽帧、字幕烧录、重拍延长与波形淡入淡出；支持一键连播<b>故事板粗剪</b>并导出成片或 PDF 分镜单。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🎙️ 全场景实时流式语音输入</h3>
      <p>右侧 Agent 面板、底部指令栏、节点参数框与画布批注工具条全线接入 16kHz 低延迟流式语音识别（支持自动回退浏览器本地听写），口述灵感即可边说边上屏。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🗂️ 团队协作、审片批注与模板沉淀</h3>
      <p>支持个人与团队双空间项目夹管理、多人在线光标跟随与细粒度编辑授权审批、画布定点审片批注讨论、成熟分镜组沉淀为可复用<b>工作流模板</b>，以及公开只读分享与成片一键打包 ZIP。</p>
    </td>
  </tr>
</table>

---

## 从一句话到成片的创作流

```mermaid
flowchart LR
    A["💡 一句话创意 / 框选批注"] --> B["🧠 Lumen 空间导演 Agent"]
    B --> C["📝 分镜脚本节点"]
    C --> D1["🖼️ 首帧概念图 (@角色)"]
    C --> D2["🖼️ 尾帧概念图 (@角色)"]
    D1 & D2 --> E["🎬 首尾帧运镜视频"]
    E --> F["🎵 电影感配音 + 自动字幕"]
    F --> G["🎞️ 工坊精修 / 故事板粗剪 / ZIP 导出"]
```

1. **发散构思**：在首页或画布指令栏输入创意意图（开启联网可自动检索视觉风格与资料参考）。
2. **空间排布**：Agent 在画布上自动创建脚本与分镜节点、连好参考线并归入清晰分组，支持一键 `ELK` 自动整理排版。
3. **审片演进**：首批关键帧出图后，可通过 `@角色` 与 `@节点标题` 组合多张参考图，驱动首尾帧视频生成与配音自动挂字幕。
4. **精修成片**：进入内置图/视/音工坊微调细节，打开故事板粗剪播放器连播审片并导出拼接视频、分镜单或工作流模板。

---

## 多模态创作矩阵

| 创作维度 | 接入引擎 | 核心创作能力 |
| :--- | :--- | :--- |
| **空间导演 Agent** | `DeepSeek V4 Pro` / `DeepSeek Flash` | 空间图谱规划、三级长期记忆、多模态审片、五档思考强度自适应、实时网页检索 |
| **图像生成与精修** | `Doubao Seedream` | 文生图、多参考图融合、`1:1` ~ `21:9` 全画幅、`1K/2K/4K` 分辨率、局部重绘、打光与多角度重构 |
| **电影级视频生成** | `Doubao Seedance` | 多参考图生视频、首帧生视频、**首尾帧精准过渡**、尾帧一键续拍、原生音画同出、`480P` 样片与 `1080P` 成片 |
| **配音、音乐与听写** | `Seed Audio` · `SAUC 2.0` | 角色情感配音（自动挂载时间轴字幕节点）、背景音乐 / 音效生成、无损波形裁剪、16kHz 实时语音听写 |
| **剧本与分镜文案** | `Doubao Seed 2.1` / `DeepSeek` | 剧本扩写、拆解分镜流、提示词润色、全屏沉浸式 Markdown 排版编辑与多版本历史对比 |

---

## 安全与成本护栏

- **严格个人密钥隔离（BYOK）**：每位创作者在「设置 → 模型服务密钥」中独立配置自己的 DeepSeek 与火山引擎密钥，服务端采用 Fernet 对称加密落盘，任务执行与团队协作严格按发起人隔离，绝不跨账号混用。
- **预算感知与高消耗确认**：实时展示上下文窗口占用、KV 缓存命中率与多模态生成预估费用；在「智能确认」模式下，批量高消耗生成或删除操作自动触发确认卡片，授权后再执行。
- **单轮原子回滚**：每一次 Agent 对画布的新建、修改、连线与打组均记录完整事务快照（Changeset），支持一键无损回退。

---

## 5 分钟快速启动

### 环境准备
- **Docker & Docker Compose**（提供 PostgreSQL 16 与 Redis 7）
- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)
- **Node.js 20+**

### 1. 启动基础服务
```bash
git clone https://github.com/zhangkaixuan01/Lumen.git
cd Lumen
cp .env.example .env
docker compose up -d
```

### 2. 启动后端 API 与异步任务队列
```bash
cd backend
uv sync
uv run alembic upgrade head

# 启动 FastAPI 服务 (:8000)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# 另开终端启动 ARQ 多模态任务 Worker
uv run arq app.workers.arq_worker.WorkerSettings
```

### 3. 启动前端画布工作台
```bash
cd frontend
npm install
npm run dev
```

打开浏览器访问 `http://localhost:5173`，注册账号后点击右上角头像菜单中的 **「设置 → 模型服务密钥」** 填入您的 API Key 即可开始创作。

---

## 技术底座

- **前端工作台**：React 19 · TypeScript · Vite 6 · `@xyflow/react` v12 · Zustand 5 + Zundo（无损撤销栈）· Tailwind CSS v4 · 按需动态加载 `elkjs` 自动排版
- **后端编排层**：Python 3.12 · FastAPI · PydanticAI 2.x（KV Prefix Cache 恒定 12 工具编排）· SQLAlchemy 2.0 Async · Alembic · PostgreSQL 16 · Redis 7 Streams（`Last-Event-ID` 单通道断线续传）· ARQ 分布式租约队列
- **可插拔存储层**：内置本地存储（`local`）及火山引擎 `TOS`、阿里云 `OSS`、通用 `S3 / Cloudflare R2` 适配器

<details>
<summary><b>📂 展开查看项目目录结构</b></summary>

```text
Lumen/
├── frontend/src/
│   ├── api/                 # 按领域模块化的 HTTP 与 SSE 客户端
│   ├── config/              # 多模态模型规格、画幅与思考强度配置中心
│   ├── components/
│   │   ├── ui/              # 原创统一基础 UI 原语（Button / Dialog / Controls / Tooltip / Toast）
│   │   ├── home/            # 产品着陆页与多模态创作入口
│   │   ├── workspace/       # 个人/团队项目夹与画布画廊管理台
│   │   ├── layout/          # 左工程导航 + 中央画布 + 右侧 Agent 面板弹性三栏壳层
│   │   ├── chat/            # 右侧 Agent 面板、审批卡片、任务进度与流式语音 Hook
│   │   ├── canvas/          # 无限画布、框选批注、四模态节点底座 (nodes/shared) 与精修工坊 (studios)
│   │   ├── overlays/        # 素材库抽屉、角色资产卡、审片批注、搜索、分享与快捷键面板
│   │   └── settings/        # 个人偏好、三级记忆库、预算护栏与 BYOK 密钥管理中心
│   └── store/               # 画布可撤销拓扑态与高频流式运行态分层 Store
└── backend/
    ├── alembic/             # 数据库版本迁移脚本
    └── app/
        ├── api/             # REST / SSE / WebSocket 路由与细粒度协作权限依赖
        ├── services/        # 画布运行态快照聚合与孤儿任务自愈服务
        ├── agents/          # 空间导演提示词、12 项工具集、空间排版事务引擎与多模态感知
        ├── orchestration/   # 分布式租约锁、流式节流器、挂起唤醒状态机与直连执行器
        ├── providers/       # DeepSeek (/responses & Search) 与火山引擎 (Ark / Seed Audio) 适配层
        └── storage/         # Local / TOS / OSS / S3 多云对象存储抽象层
```

</details>

---

## 开源协议与品牌声明

本项目源码基于 **[Apache License 2.0](./LICENSE)** 协议开源。

根据 Apache License 2.0 第 6 条（Trademarks），本协议不包含商标与品牌视觉标识授权：**Lumen** 品牌名称及原创图形标识（含 `frontend/src/components/common/LumenLogo.tsx`、`frontend/public/favicon.svg` 与 `docs/assets/logo-*.svg`）版权归原作者所有，未经书面许可不得在二次分发的衍生商业产品中直接沿用混淆。
