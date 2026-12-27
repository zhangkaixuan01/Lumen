<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

### 一张 AI 画布，从分镜到成片

A self-hosted AI video studio with a director agent and a multitrack editor. **[English →](./README_EN.md)**

[![Stability](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml/badge.svg)](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

**[15 秒示例](./examples/night-florist/)** · [本地启动](#本地启动) · [创作者指南](./docs/USER_GUIDE.md) · [更新日志](./docs/CHANGELOG.md)

[![Lumen 画布实拍。左边是《夜班花店》的分镜对白，右边依次是雨夜花店、系花和归途三个镜头，第二镜已选中。](./docs/assets/after-hours-canvas.jpg)](./examples/night-florist/)

</div>

**「第二镜再近一点。雨夜和背影都别动。」**

Lumen 是一款可自行部署的开源 AI 影像工作台。每个镜头的脚本、参考图、生成版本和视频都留在同一张无限画布上。选中第二镜，圈出要改的花朵，让导演 Agent 试一版新构图。切换版本对比，选好后再放进时间线。

## 用三段素材剪出《夜班花店》

三个镜头，三句对白。试着把最后一句「送给今天的自己」换成「她明天就回来了」，看看同一个背影会讲出怎样的故事。

[**下载带字幕样片 · MP4**](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-zh.mp4)　·　[**取用素材和操作步骤 →**](./examples/night-florist/)

- **用现成素材试剪，无需模型密钥。** [启动 Lumen](#本地启动) 后，把示例中的三段静帧视频拖到空白画布，打开「分镜剪辑台」，粘贴字幕，导出自己的版本。
- **请导演 Agent 写分镜。** 在「设置 → 模型服务」填入自己的对话模型密钥（BYOK），在新画布的对话框粘贴下面这段话。对话会使用模型额度。

> 拍一支 15 秒的竖屏短片。一个晚归的人发现街角还有一家花店亮着灯。用三个镜头讲完，不出现正脸。每镜写清景别、动作、时长和声音。先只写分镜，等我选定试拍镜头。

想试拍时，接入图像模型，再说「只为第二镜生成一张关键帧」。默认开启**生成前确认**，你可以在确认卡里核对镜头、模型和预估费用，再决定是否生成。

[![Lumen 分镜剪辑台实拍。三段素材和三句字幕已排入时间线，播放头停在系花的特写上。](./docs/assets/after-hours-timeline.jpg)](./examples/night-florist/)

## 从一个镜头到整支片子

| 创作时遇到的问题 | 在 Lumen 里怎么做 |
| --- | --- |
| 同一个角色换了场景，如何延续造型和声音？ | 用角色卡绑定外貌和音色参考。在画布中输入 `@` 引用角色或素材，输入 `#` 选风格，画幅和光线记在画布基调里。 |
| 只想改画面的一小块？ | 圈选局部写批注，在图像工坊裁剪、扩图、重绘、抠图或重打光。切换历史版本比较，定稿后锁定节点。 |
| 关键帧选好了，下一步呢？ | 从节点的 `+` 端口连到视频节点，指定首帧或参考图。生成前核对模型、规格和估算费用。多镜头可以打组，按连线依赖执行。 |
| 已经有拍好的视频或录音？ | 直接上传，在视频工坊拆镜、截帧、修剪，在音频工坊变速、变调、调整响度或提取字幕。 |
| 要交给同事审片或继续剪辑？ | 在团队画布上定点批注，或检查内容后开启公开只读链接。可交付 MP4、SRT 或包含 FCPXML 和素材的工程包。 |

<details>
<summary><strong>模型与费用 · 个人密钥、生成确认和费用核对</strong></summary>

| 用途 | 项目已接入的模型系列举例 |
| --- | --- |
| 对话与镜头规划 | DeepSeek、Doubao Seed |
| 图像生成和编辑 | Seedream、Wan Image、Qwen Image、Z-Image |
| 视频生成 | Seedance、Kling、Hailuo、Wan |
| 语音、声音复刻和配乐 | Seed Audio、CosyVoice、Qwen TTS、火山 ICL、MiniMax Speech / Music |

可用模型、参考槽位与输出规格取决于账号权限和节点选项。团队画布中的成员各自配置个人密钥（BYOK）。在**设置 → 偏好**中可以切换**生成前确认**、**仅写参数**或**全自动**。仅写参数时由你手动触发素材生成，对话和分析仍可能产生费用。

**提交后没有收到确认时，先核对任务状态和供应商记录。** 再点生成可能发起新的付费任务。停止等待或撤销画布编辑无法撤回供应商已受理的请求。费用估算和用量记录可用于核对，实际扣费以供应商账单为准。

</details>

<details>
<summary><strong>外部工具与用量 · MCP、审计和 Agent 评测</strong></summary>

在**设置 → 连接器**中接入远程 HTTP MCP 服务，选择所需工具并设置写入确认方式。打开 `#/audit` 可核对用量，团队和全站视图按权限显示。管理员可在 `#/admin/evals` 比较 Agent 评测结果。

</details>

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

## 参与项目

如果想留着下次拍片用，可以点仓库右上角的 **Star**。试完示例后，欢迎[分享你的工作流或反馈问题](https://github.com/zhangkaixuan01/Lumen/issues)。告诉我们你做到了哪一步、希望发生什么，附图前请遮住密钥和私人素材。

准备改代码？从[架构入口](./docs/ARCHITECTURE.md)找到对应模块，再按[回归指南](./docs/STABILITY.md)验证改动。

## 升级与维护

**升级到 `0015_detach_receipts` 时**，先暂停新任务，待在途任务结束，停止旧 Worker 并备份数据库和媒体。迁移后使用同一版本的 Worker、API 和前端。删除节点会保留用于去重的请求编号，旧编号在保留期内无法重新提交。详见[升级与回退步骤](./docs/STABILITY.md#升级顺序)。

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
