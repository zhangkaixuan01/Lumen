<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

# 让未知，自然浮现

**原生 AI Agent × AI 原生画布**<br />用自然语言创作和编辑图像、音频、视频。

[![Stability](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml/badge.svg)](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

[English](./README_EN.md) · **[本地启动](#本地启动)** · [创作者指南](./docs/USER_GUIDE.md) · [更新日志](./docs/CHANGELOG.md)

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen 工作台示意图。左侧画布展示脚本、图像、音频和视频节点，右侧 Agent 面板展示任务进度。" />

</div>

Lumen 是一款可自行部署的开源创作工作台。**你和 Agent 在同一张无限画布上工作。** 你可以把整个创作任务交给它，也可以只选中一个节点，请它接着改。

## 和 Agent 一起创作

1. **说出目标，指明范围。** 用 `@` 引用素材或角色，也可以直接在画面上框选、画箭头、写批注。Agent 会结合这些标记、节点连线和画布设定理解你的要求。
2. **让 Agent 搭好画布。** 它能拆解任务，创建并连接节点，为每一步选择可用模型、填写提示词和参数。你可以直接修改这些节点。
3. **选择要生成的内容。** 默认在生成前确认。你可以只勾选想先试的任务，Agent 会按依赖顺序调用工具。结果回到画布后，你可以接手编辑，或把批注交给 Agent 继续修改。

[了解 Agent 的生成模式与批注操作 →](./docs/USER_GUIDE.md#与-agent-协作)

## 图像、音频、视频

- **[图像](./docs/USER_GUIDE.md#图像)**　从文字或参考图起稿，在图像工坊裁剪、扩图、局部重绘、抠图或调整光线。比较不同版本，选定后下载原图。
- **[音频](./docs/USER_GUIDE.md#音频)**　生成配音、音乐和音效，或导入已有录音。在音频工坊裁剪片段，调整速度、音高和响度，添加淡入淡出后导出。
- **[视频](./docs/USER_GUIDE.md#视频)**　从文字或关键帧生成视频，或导入已有片段。拆分镜头、截帧、修剪，在多轨时间线上混音、加字幕并导出成片。

用 `#` 选取风格，用角色卡复用形象和音色。你可以把相关节点打组，交给团队成员在画布上定点批注。对外分享前，请先核对画布内容，再开启公开只读链接。

<details>
<summary><strong>模型、个人密钥与费用核对</strong></summary>

| 用途 | 项目已接入的模型系列举例 |
| --- | --- |
| 对话、写作与创意策划 | DeepSeek、Doubao Seed |
| 图像生成和编辑 | Seedream、Wan Image、Qwen Image、Z-Image |
| 语音、声音复刻和配乐 | Seed Audio、CosyVoice、Qwen TTS、火山 ICL、MiniMax Speech / Music |
| 视频生成 | Seedance、Kling、Hailuo、Wan |

可用模型、参考槽位与输出规格取决于账号权限和节点选项。团队画布中的成员各自配置个人密钥（BYOK）。在**设置 → 偏好**中可以切换**确认后生成**、**只写参数**或**自动生成**。选择「只写参数」时由你手动触发素材生成，对话和分析仍可能产生费用。

**提交后没有收到确认时，先核对任务状态和供应商记录。** 再点生成可能发起新的付费任务。停止等待或撤销画布编辑无法撤回供应商已受理的请求。费用估算和用量记录可用于核对，实际扣费以供应商账单为准。

</details>

<details>
<summary><strong>外部工具与用量 · MCP、审计和 Agent 评测</strong></summary>

在**设置 → 连接器**中接入远程 HTTP MCP 服务，选择所需工具并设置写入确认方式。打开 `#/audit` 可核对用量，团队和全站视图按权限显示。管理员可在 `#/admin/evals` 比较 Agent 评测结果。

</details>

## 本地启动

使用 Docker Compose 启动 PostgreSQL 16 和 Redis 7。API、ARQ Worker 和前端在本机运行。需要 Git、Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node.js 和 npm。推荐使用与 CI 一致的 Node.js 24。

只想先用自己的素材试一下？可选[本机容器试用](#本机容器试用)。

### 1. 初始化新环境

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git &&
cd Lumen &&
(cd backend && uv sync --locked && uv run --no-sync python -m scripts.lumen_check --local)
```

仅全新安装执行初始化。按提示在本机设置 6–128 个字符的初始管理员密码。用 `--skip-admin` 可跳过创建。工具会为这套安装生成实例标识和独立密钥，已有 `.env` 或发现旧数据时会停止。升级或恢复请保留原文件和对应数据卷，见[启动与发布检查](docs/STABILITY.md#启动与发布检查)。

```bash
(cd backend && uv run --no-sync python -m scripts.lumen_init) &&
docker compose up -d --wait &&
(cd backend && uv run --no-sync alembic upgrade head && uv run --no-sync python -m scripts.lumen_check) &&
(cd frontend && npm ci)
```

首次启动服务前，Worker 心跳和构建版本可显示为未知。遇到 `BLOCK` 请先处理对应项。并行开发、目录搬迁和存储依赖见[本机配置](docs/STABILITY.md#本机开发与多实例)。

### 2. 在三个终端分别启动

每个终端都从仓库根目录开始，保持三个进程运行。

**终端一 · API**

```bash
cd backend
uv run --no-sync python -m scripts.lumen_dev api
```

**终端二 · 后台任务**

```bash
cd backend
uv run --no-sync python -m scripts.lumen_dev worker
```

**终端三 · 前端**

```bash
cd frontend
npm run dev
```

### 3. 检查服务并登录

打开[就绪检查](http://127.0.0.1:8000/api/v1/ready)，确认 `database`、`redis` 和 `worker` 均为 `ok`，再访问 [Lumen 工作台](http://127.0.0.1:5173)。

- 空用户表首次启动时，若配置了初始密码，使用 `admin` 登录并按提示修改密码。显式留空会跳过自动创建。已有用户时，改这个变量不会重置密码或授予权限。
- 首页能打开但任务排队时，先查看第二个终端和就绪检查。只有 API 存活时，[存活检查](http://127.0.0.1:8000/api/v1/health) 也可能成功。
- 停止本地环境时，在三个终端按 `Ctrl+C`，再从仓库根目录执行 `docker compose stop`。下次启动先执行 `docker compose start --wait`。

使用旧配置时请打开 Vite 打印的原地址。第二个开发项目可在预检和初始化时都加上 `--project studio2 --web-port 15173 --api-port 18000 --postgres-port 15432 --redis-port 16379`。

## 本机容器试用

在源码根目录运行。需要本机 Docker、BuildKit、支持健康检查的新版 Docker Compose 和 POSIX 终端。首次构建需要联网，宿主机无需 Python 或 Node.js。

```bash
./lumen-trial init studio 5181
```

按提示设置密码。看到 `Ready` 后打开 [Lumen](http://127.0.0.1:5181)，用 `admin` 登录并修改密码。点「已有素材」选择图片，再点「仅导入画布」。选中图片后可裁剪、调整像素并导出副本，全程无需模型 Key。

```bash
./lumen-trial list
./lumen-trial check studio
./lumen-trial stop studio
./lumen-trial up studio
```

停止会保留配置与作品。再次使用同一个名字和端口，移动源码目录后也一样。第二套使用新名字和空闲端口。仅本机访问，默认本地存储。遇到问题请看[试用排障与数据位置](docs/STABILITY.md#容器试用)。

## 参与项目

如果 Lumen 对你的创作有帮助，欢迎点一个 **Star**，也欢迎[分享你的工作流或反馈问题](https://github.com/zhangkaixuan01/Lumen/issues)。反馈问题时请告诉我们你做到了哪一步、希望发生什么，附图前请遮住密钥和私人素材。

准备改代码？从[架构入口](./docs/ARCHITECTURE.md)找到对应模块，再按[回归指南](./docs/STABILITY.md)验证改动。

## 升级与维护

**升级到 `0018_stability_state` 时**，先暂停新任务，待在途任务结束，停止旧 Worker 并备份数据库和媒体。迁移后使用同一版本的 Worker、API 和前端。旧页面请刷新后再编辑或审批。新迁移会记录画布修订号、视频续查信息、评测输入和运行失败时间。详见[升级与回退步骤](./docs/STABILITY.md#升级顺序)。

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
