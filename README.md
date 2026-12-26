<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

### 让未知，自然浮现。

**在一张画布上写分镜、生成素材、剪出成片。**

[![Stability](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml/badge.svg)](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

**简体中文** · [English](./README_EN.md) · [创作者指南](./docs/USER_GUIDE.md) · [更新日志](./docs/CHANGELOG.md) · [本地启动](#本地启动)

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen 工作台，画布中的分镜、图像和视频节点与右侧的导演对话面板" />

</div>

Lumen 是可自行部署的多模态创作工作台。你可以让导演 Agent 把想法拆成镜头，也可以从一张图或一段录音开始，手动连接节点。脚本、参考素材、生成版本和剪辑工程都保留在画布上，便于单独修改一个镜头。

## 先试一个镜头

已有账号时，在**设置 → 模型服务**配置个人密钥。先选择对话模型，再按需接入图像、视频或音频服务。首次搭建请从[本地启动](#本地启动)开始。

> 为一家夜间营业的花店写一支 15 秒竖屏短片。分成三个镜头，分别写出景别、运镜、时长和环境音。先只写分镜，等我选定一个镜头再生成画面。

1. 在首页输入这段话，可用 `#` 选择风格或体裁。在画布中用 `@` 指定产品图、角色或其他参考节点。
2. 在**画布基调与记忆**中设定 `9:16`、色调和光线。保留默认的**生成前确认**，在确认卡中先勾选一个镜头，核对模型、尺寸和费用估算。
3. 选好关键帧后，拖动节点的 `+` 端口连接视频节点，按模型支持的方式指定首帧或参考图。素材齐备后打开**分镜剪辑台**，调整节奏、配音与字幕，导出 MP4。

[创作者指南](./docs/USER_GUIDE.md)还演示了如何修改局部、并行生成一组镜头，以及处理保存冲突和任务状态未确认的情况。

## 工作台

| 想做的事 | 可用工具 |
| --- | --- |
| 让几个镜头沿用同一套设定 | 用画布基调记录画幅、光影与镜头语言，用角色卡复用外貌和音色参考，也可以从样图提取风格卡。 |
| 保留原图，试几种改法 | 圈选画面并写批注，在图像工坊里裁剪、扩图、局部重绘、抠图或调整光线。通过版本切换对比结果。 |
| 从现有视频或录音继续创作 | 在视频工坊里拆分镜头、截帧和修剪，在音频工坊里变速、变调、调节响度或提取字幕。 |
| 剪出可交付的版本 | 在视频、人声、音效、配乐和字幕轨上安排素材。可导出 MP4、SRT 或包含 FCPXML 的工程包。 |
| 邀请同事审片 | 在个人或团队空间管理项目，在画布上定点批注。对外展示前核对画布内容，再开启公开只读链接，审片结束后可关闭。 |

### 模型与费用

| 用途 | 项目已接入的模型系列举例 |
| --- | --- |
| 对话与镜头规划 | DeepSeek、Doubao Seed |
| 图像生成和编辑 | Seedream、Wan Image、Qwen Image、Z-Image |
| 视频生成 | Seedance、Kling、Hailuo、Wan |
| 语音、声音复刻和配乐 | Seed Audio、CosyVoice、Qwen TTS、火山 ICL、MiniMax Speech / Music |

可用模型、参考槽位与输出规格取决于账号权限和节点选项。团队画布中的成员各自配置个人密钥（BYOK）。在**设置 → 偏好**中可以切换**生成前确认**、**仅写参数**或**全自动**。仅写参数时由你手动触发素材生成，对话和分析仍可能产生费用。

**提交后没有收到确认时，先核对任务状态和供应商记录。** 再点生成可能发起新的付费任务。停止等待或撤销画布编辑无法撤回供应商已受理的请求。费用估算和用量记录可用于核对，实际扣费以供应商账单为准。

### 外部工具和用量

在**设置 → 连接器**中接入远程 HTTP MCP 服务，选择所需工具并设置写入确认方式。打开 `#/audit` 可核对用量，团队和全站视图按权限显示。管理员可在 `#/admin/evals` 比较 Agent 评测结果。

## 本地启动

使用 Docker Compose 启动 PostgreSQL 16 和 Redis 7。API、ARQ Worker 和前端在本机运行。需要 Git、Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node.js 和 npm。推荐使用与 CI 一致的 Node.js 24。

### 1. 初始化新环境

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git
cd Lumen
cp .env.example .env
```

先编辑仓库根目录的 `.env`。将 `JWT_SECRET_KEY` 改为随机生成的长密钥，给 `BOOTSTRAP_ADMIN_PASSWORD` 设置独立的初始密码。已有安装请保留原配置。示例中的数据库和 Redis 地址对应本机 Compose 服务。

```bash
docker compose up -d --wait
(cd backend && uv sync --locked && uv run --no-sync alembic upgrade head)
(cd frontend && npm ci)
```

### 2. 在三个终端分别启动

每个终端都从仓库根目录开始，保持三个进程运行。

**终端一 · API**

```bash
cd backend
uv run --no-sync uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

**终端二 · 后台任务**

```bash
cd backend
uv run --no-sync arq app.workers.arq_worker.WorkerSettings
```

**终端三 · 前端**

```bash
cd frontend
npm run dev -- --host localhost
```

### 3. 检查服务并登录

打开[就绪检查](http://127.0.0.1:8000/api/v1/ready)，确认 `database`、`redis` 和 `worker` 均为 `ok`，再访问 [Lumen 工作台](http://localhost:5173)。

- 空用户表首次启动时，若配置了初始密码，使用 `admin` 登录并按提示修改密码。显式留空会跳过自动创建。已有用户时，改这个变量不会重置密码或授予权限。
- 首页能打开但任务排队时，先查看第二个终端和就绪检查。只有 API 存活时，[存活检查](http://127.0.0.1:8000/api/v1/health) 也可能成功。
- 停止本地环境时，在三个终端按 `Ctrl+C`，再从仓库根目录执行 `docker compose stop`。下次启动先执行 `docker compose up -d --wait`。

## 升级与维护

**从 `0013_canvas_recovery` 升级时**，先暂停新任务，待在途任务结束，停止旧 Worker 并备份数据库和媒体。迁移到 `0014_direct_jobs` 后使用同一版本的 Worker、API 和前端。旧 Worker 无法处理新的手动生成消息。详见[升级与回退步骤](./docs/STABILITY.md#升级顺序)。

| 入口 | 内容 |
| --- | --- |
| [更新日志](./docs/CHANGELOG.md) | 版本变化、兼容性和升级提示 |
| [配置模板](./.env.example) | 数据库、存储、模型与评测配置。默认使用本地存储，TOS、OSS、S3 分别需要 `volcengine`、`oss`、`s3` 可选依赖。 |
| [架构与维护约定](./docs/ARCHITECTURE.md) | 画布状态、Agent 编排、生成任务及媒体处理的代码入口 |
| [稳定性与回归指南](./docs/STABILITY.md) | 备份恢复、进程退出、运行监控与隔离测试 |
| [持续集成](./.github/workflows/stability.yml) | 后端测试、迁移检查、前端构建和双用户浏览器测试 |

<details>
<summary>一次生成请求如何回到画布</summary>

```mermaid
flowchart LR
    UI["React 画布"] -->|HTTP| API["FastAPI"]
    API -->|记录受理| DB[("PostgreSQL")]
    API -->|入队| Queue["Redis / ARQ"]
    Queue --> Worker["Worker"]
    Worker -->|生成| Models["模型服务"]
    Worker -->|保存文件| Storage["媒体存储"]
    Worker -->|提交结果| DB
    Worker -->|进度| Queue
    Queue -->|事件| API
    API -->|SSE| UI
```

Worker 领取手动任务后才开始生成。输出与任务完成状态在 PostgreSQL 中一并提交。即使提交响应丢失，浏览器也能按原请求查询结果。模型适配和媒体处理分别见 [providers](./backend/app/providers/) 和 [services](./backend/app/services/)。

</details>

<details>
<summary>常用管理与评测命令</summary>

在 `backend/` 下运行。三条命令分别列出管理员、离线校验评测用例结构、查看评测命令帮助。

```bash
uv run --no-sync python -m app.cli admin list
uv run --no-sync python -m app.cli eval validate
uv run --no-sync python -m app.cli eval --help
```

如需为已有用户授予管理员权限，使用 `uv run --no-sync python -m app.cli admin grant USERNAME`，将 `USERNAME` 换成登录名。撤销权限时把 `grant` 换成 `revoke`。

</details>

---

## 开源协议与品牌声明

本项目源代码基于 **[Apache License 2.0](./LICENSE)** 协议开源。

根据 Apache License 2.0 第 6 条（Trademarks），开源许可不包含商标与品牌视觉标识授权：**Lumen** 品牌名称及原创图形标识（含 `frontend/src/components/common/LumenLogo.tsx`、`frontend/public/favicon.svg` 与 `docs/assets/logo-*.svg`）版权归原作者所有，未经书面授权不得在二次分发的衍生商业产品中直接沿用或造成品牌混淆。
