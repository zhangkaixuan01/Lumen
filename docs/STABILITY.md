# Lumen 稳定性迭代与回归指南

## 启动与发布检查

**首次安装**按[本地启动](../README.md#本地启动)执行。先在 `backend/` 同步依赖，再运行 `uv run --no-sync python -m scripts.lumen_check --local`。该模式检查贡献者路径的工具、锁文件、可用空间、Compose 归属及 5432、6379、8000、5173 四个监听端口。数据卷不完整时先核对备份，避免重建空卷。端口已占用时核对进程和项目。正常运行中的本机实例也会占用这些端口。

仅全新本地 Compose 项目在启动数据库前执行 `uv run --no-sync python -m scripts.lumen_init`。命令在不回显的终端设置初始密码，排他创建权限为 0600 的仓库根目录 `.env`。显式 `--skip-admin` 允许跳过管理员。该工具拒绝覆盖已有文件、遗留卷、媒体或冲突的目标配置。自管基础设施按[配置参考](../.env.example)在自己的配置管理系统中设置。

**已有实例**保留对应的数据库、媒体与原始 `JWT_SECRET_KEY`，安全备份配置。目标不符或文件丢失时先恢复对应配置。换用其他密钥会使旧会话及已保存凭证失效。恢复原密钥可重新读取仍完整的旧密文。不得用新文件覆盖旧配置。进程环境优先于根目录 `.env`，其次使用程序默认值。模型服务由创作者自行配置，后台评测使用独立的评测凭证。

**引导账号**在用户表为空时才创建。预发布及生产环境要求数据库已迁移，密码为 6–128 个字符，区分大小写，无首尾空白和换行。开发环境为兼容历史配置仍支持旧默认值，新装请使用独立密码。显式空串跳过创建。用户表非空时启动不会因用户名重置密码或提升权限。若没有管理员，先核对要授权的现有账号，在后端运行 `uv run --no-sync python -m app.cli admin list` 和 `uv run --no-sync python -m app.cli admin grant USERNAME`。从早于 0005 的数据库升级时，历史迁移首次新增管理员列有按用户名处理的兼容逻辑，升级前后需另行核对权限。

**存储**默认使用本地目录，相对路径从 `backend/` 解析。下文的 `uv sync --locked --extra dev` 用于本地介质。云存储每次同步都要同时保留所选依赖，例如 TOS 用 `uv sync --locked --extra dev --extra volcengine`，S3 和 OSS 分别将最后一项换成 `s3` 和 `oss`。只部署运行依赖时可以去掉 `--extra dev`。私有云桶设置 `STORAGE_PRIVATE_BUCKET=true`，保持原桶权限。诊断不会列桶。数据库迁移后从后端目录运行以下检查。

```bash
uv run --no-sync python -m scripts.lumen_check
uv run --no-sync python -m scripts.lumen_check --json
```

输出区分通过、失败、未知、跳过。退出码 0 表示当前模式没有阻塞项，1 表示存在阻塞项，2 表示参数或诊断本身出错。默认只读，不建表、不建账号、不上传、不调用模型。缺少有效的 `JWT_SECRET_KEY` 或沿用模板密钥时，常规检查会阻止继续探测写入。首次启动前进程证据可能未知。媒体探针在内存中编码并裁剪一段带音轨和中文字幕的样片。只有明确允许写入测试对象时才加 `--probe-storage`。它会在 `lumen-check/` 下写入一个随机 1 KiB 样本、回读比对并尝试清理。若报清理失败，只核对该条目列出的随机对象。验证本机能回读与确认外部服务能访问应分开进行。

**发布一致性**为每个实例设置长期稳定、互不重复的 `LUMEN_INSTANCE_ID`。构建前端和启动 API、Worker 时注入同一发布提交的 `GIT_COMMIT_SHA`。在仓库根运行 `export GIT_COMMIT_SHA="$(git rev-parse HEAD)"` 再执行 `(cd frontend && npm run build)`，随前端一起发布生成的 `lumen-release.json`。从后端目录用真实目标地址核对，确保反向代理保留就绪响应的 `X-Lumen-Runtime` 进程标识。

```bash
uv run --no-sync python -m scripts.lumen_check --release --wait 30 --timeout 6 \
  --ready-url "$ORIGIN/api/v1/ready" --frontend-manifest "$ORIGIN/lumen-release.json" --json
```

`ORIGIN` 指向待发布站点，不带末尾斜杠。省略参数时检查本机 `LUMEN_API_PORT`（默认 8000）及本地 `frontend/dist/lumen-release.json`，仅能证明本地制品版本。新进程每 15 秒刷新独立 Redis 心跳，45 秒到期。检查会比较实例、环境、提交、Worker 实际监听的队列、数据库目标及媒体配置，核对 API 响应与进程心跳是否对应。编码失败会阻止发布，无法确认字幕字体时需人工复核。任一 Worker 退出时，共用的 ARQ 心跳可能暂时消失，剩余 Worker 会在下一轮刷新，发布检查建议保留 `--wait 30`。旧进程只有共用的 ARQ 心跳，无法证明其版本。升级时隔离 Redis、停止旧 Worker 并等待旧心跳失效，发现混版或证据缺失先停止放量。相同路径名不能证明两台机器的磁盘实际共享，跨机部署需另做共享介质核验。队列只抽查最早到期的 256 项，等待时间为零仍可能有执行中、延迟或未抽到的任务。

## 本机开发与多实例

已有开发环境保留原 `.env`、卷和浏览器地址。新装按[本地启动](../README.md#本地启动)执行。以下命令都在根目录执行，适用于另一份全新检出。先同步依赖，再用相同选项预检和初始化。

```bash
cd backend &&
uv sync --locked --extra dev &&
uv run --no-sync python -m scripts.lumen_check --local --project studio2 --web-port 15173 --api-port 18000 --postgres-port 15432 --redis-port 16379 &&
uv run --no-sync python -m scripts.lumen_init --project studio2 --web-port 15173 --api-port 18000 --postgres-port 15432 --redis-port 16379
```

回到仓库根继续执行 README 中的首次启动、迁移和三个终端命令。端口占用时先查进程，给新项目另选一组空闲端口。项目名和容器前缀由初始化命令写入根目录 `.env`。新装的默认容器名与历史版本兼容。要并行启动另一套开发环境必须显式选用不同的 `--project` 与端口。即使容器名不同，也不能复用其他 Compose 项目名。

| 本机配置 | 生效位置 |
| --- | --- |
| `LUMEN_WEB_PORT` | Vite、热更新、允许的浏览器来源和本地媒体 URL。新装使用 `127.0.0.1`，老配置沿用原地址 |
| `LUMEN_API_PORT` | `scripts.lumen_dev api` 监听、Vite 的 API、ASR 和媒体代理、就绪检查 |
| `LUMEN_POSTGRES_PORT` / `LUMEN_REDIS_PORT` | 本机 Compose 映射，API、Worker 和 Alembic 使用相同的目标 |
| `COMPOSE_PROJECT_NAME` / `LUMEN_CONTAINER_PREFIX` | 原项目和容器归属。保留初始值，避免接入另一个库 |

前后端开发端口只读取根目录 `.env` 和进程环境，进程环境优先。请用不带前导零的十进制端口。Vite 的 `.env.local` 和模式配置不会覆盖这些端口。新开发实例停止后，保留的容器仍会标记其网页端口，避免其他实例复用浏览器登录状态。

自管服务可以显式指定 `DATABASE_URL`、`REDIS_URL`、`CORS_ORIGINS` 与 `STORAGE_PUBLIC_BASE_URL`。显式地址优先于推导值。已有外部服务时跳过对应的 Compose 启动步骤。避免另外给 Vite 传入冲突的 `--port`。旧媒体可能保存了原始绝对地址，请保留原入口。更换开发端口后需重新启动对应进程。

目录移动前停止三个进程并在原目录执行 `docker compose stop`。一起移动 `.env` 和本地媒体。若旧配置缺少项目名，先在原目录通过 `docker compose ls --all`、`docker volume ls` 核对原项目，在新目录保留相同的 `COMPOSE_PROJECT_NAME`。从新目录的 `backend/` 执行 `uv run --no-sync python -m scripts.lumen_dev sync --reinstall` 重建依赖脚本。回到根目录执行 `docker compose start --wait` 并重开三个终端。缺卷、缺容器或实例不符时停止并核对备份，不要执行初始化。已迁移的库只核对版本，迁移仍需显式执行。

日常在 `backend/` 运行 `uv run --no-sync python -m scripts.lumen_dev sync`。它保留 `dev` 和当前 `STORAGE_PROVIDER` 所需的 SDK。只有切换服务时才会变更对应的云存储依赖。自定义环境额外安装的包请按自己的依赖清单维护。

## 容器试用

从[试用入口](../README.md#本机容器试用)启动。使用本机 Docker 的 Linux 容器，需支持 BuildKit、Compose 的 `up --wait` 与健康检查启动间隔。准备可用的网络和数 GB 空间。首次构建下载基础镜像、锁定依赖和中文字幕字体。API 和 Worker 共用同一个后端镜像。进程只有在库版本、队列、Worker 和同源访问检查通过后才输出 `Ready`。没有干净 Git 版本的源码包会明确提示无法核对发布提交，仍会检查运行实例、前端清单和媒体编码器。

本地实测 ARM64 和 AMD64 每套的后端、Web、PostgreSQL、Redis 镜像逻辑大小合计约 1.8 GB。首次下载量受缓存和压缩影响，构建缓存、数据库和作品另占空间。

- `./lumen-trial list` 列出实例、端口和配置卷。`./lumen-trial check studio` 检查实际服务，`./lumen-trial logs studio` 查看近期日志。分享日志前遮住私人信息。
- `./lumen-trial init studio 5181` 为首次创建，省略端口时使用 5181。请使用 6–128 个字符的独立密码。再次启动使用 `./lumen-trial up studio`，无需重装和拉取镜像。移动目录后从同版源码根目录执行相同命令。保留每个实例的原始端口，停止状态也不复用。
- `./lumen-trial stop studio` 先关闭网页入口和 API，等待后台任务完成后再停 Worker、Redis 与数据库。30 秒后仍有未完成任务会保留后台服务，稍后再次停止。需要查看任务时可用 `up` 恢复入口。
- 实例 `studio` 的卷为 `lumen-trial-studio_config`、`lumen-trial-studio_pg`、`lumen-trial-studio_redis` 和 `lumen-trial-studio_media`。配置卷包含密钥和引导密码，请按敏感数据保护。数据库和队列只在实例网络内提供服务。清理 Docker 资源时保留上述卷和镜像。
- 只有第一次遇到空库才自动迁移。已有库错版、卷缺失、归属冲突或镜像丢失时，先恢复匹配的卷与镜像。试用入口不自动升级存量库。服务启动失败时先检查对应日志，依赖下载中断且尚未创建卷时可重新执行 `init`。
- 本地预览和裁剪无需外部模型。支持内联输入的模型仍受媒体类型和请求体积限制。只接收链接的模型无法拉取本机地址，需提供有权使用且该模型可访问的链接，或在自管部署配置对象存储后重新上传。试用命令不会公开媒体、调整桶权限或调用付费模型。

## 升级顺序

当前迁移为 `0018_stability_state`，从上一发布版 `0015_detach_receipts` 连续升级三步。升级前暂停新任务，让用户保存编辑，排空队列并停止旧 Worker，完成备份并核验后再升级数据库。新版本调整了带上游输入的手动任务校验。未排空的旧任务可能因输入校验失败而停止。升级后先启动同版的 Worker 与 API，核验就绪后再发布前端，通知用户刷新旧页面。

```bash
cd backend
uv sync --locked --extra dev
uv run --no-sync alembic upgrade head
uv run --no-sync alembic check
```

- 0016 为手动生成记录增加可空的 `poll_snapshot`。供应商已受理且有完整凭据时，Worker 按原任务号续查。受理后尚未持久化任务号就断开的请求需核对供应商记录，勿直接重提。
- 0017 为画布增加独立的编辑修订表，并为协作回执增加画布与时间的组合索引。旧画布首次编辑时开始计数。编辑和撤销需使用同版客户端。新界面按节点、分组和连线的原状态校验整批删除，冲突返回 409。旧版无条件删除接口仍可用，缺少这些校验。
- 0018 保存评测用例快照和 Agent 运行失败时刻。旧行留空。降回 0015 会丢失以上三步新增的数据，尤其影响在途任务续查和历史评测复现。降级前还需先在设置中核对未完成的云端音色清理，旧客户端不会展示待清理状态。

0015 将 `direct_jobs.node_id` 改为可空，节点删除后外键自动置空。SQLite 迁移会重建该表。升级后仍可查到现有节点的回执，之前已级联删除的记录无法补回。降到 0014 会删除已与节点断开关联的回执，失去这些编号的去重保护。

第一轮的 `canvas_deletions` 保存删除快照，`canvas_sync_requests` 用于在协作通知投递失败时重新同步。回退到 0012 会删除两张表，回退前应先处理待恢复操作。迁移不会恢复旧版本运行期间已经丢失的历史记录。存量库若有索引差异，先检查原始 0004 至 0008 的 SQL 和当前索引定义，再决定迁移方案。

升级前先排空旧版媒体任务并停止旧 Worker。第二轮把媒体配额调整为同一 Redis 库的所有 Worker 共享。混跑旧版和新版 Worker 会破坏这一约束。重新连接的 PATCH 增加了端点与关联修改，更新已有时间轴标题需要原始标题，请在 API 与 Worker 就绪后再发布前端。

## 语音与用量自检

在 Worker 的 `backend` 目录用 `.venv/bin/python -c 'from python_socks.async_.asyncio import Proxy; import websockets; print("WebSocket + SOCKS OK")'` 检查语音识别的代理依赖。这一步只加载模块，不连接供应商。若缺少模块，请按锁文件同步 Worker 依赖。服务端返回 403 时，另行核对对应语音资源、应用和音色授权。

按运行核费时，分别检查预留、生成调用、对话和分析工具。运行结束后，迟到用量会更新运行和回复金额。手动提取字幕等独立调用可能没有运行号，按调用记录另计。检查恢复流程时可在隔离环境运行 `pytest -n0 tests/test_run_costs.py tests/test_generation_progress.py`，覆盖迟到结算、崩溃遗留记录和任务恢复。

## 编辑与协作约定

- 前端根据实际改动构造 PATCH。标题、提示词等会带上 `expected` 中的原值。同一字段已变化时返回 409，客户端请求重新同步。其他集成应采用同样的条件写入方式。未附条件的旧客户端仍可以提交一般字段。
- 节点位置、尺寸采用服务端确认值校验。模型、标记、Agent 属性、活动版本和连线用各自原值校验。重接保留原连线 ID。首帧和尾帧各允许一条输入，来源追踪连线不占用槽位。交换首尾帧时，应在同一个连线请求中用 `slot_changes` 和 `node_changes` 同步修改关联槽位和目标配置。关联连线除 `expected_slot` 外还可用 `expected` 校验原端点。冲突整笔回滚。
- 已绑定节点保存草稿时，标题未改则省略 `title`。需要改名时同时发送 `title` 和 `expected_title`。标题已变化时返回 409 和 `current_title`。队列中更新成片也会核对标题与草稿版本，保存前重查当前权限。个人预览、工程包与个人导出进度只传给发起人。
- 对已有时间轴优先使用专用草稿接口并传 `expected_revision`。保存草稿或渲染并更新原节点时，若未传该字段，服务端会用提交的 `timeline_spec.revision` 校验。冲突后若重新加载失败，编辑器会保留本地草稿和冲突提示，请重试加载。通用 PATCH 修改已有时间轴时必须传正确的 `expected_revision` 并写入更高的版本号。切换输出版本由后端从保留的快照生成新修订。
- 编辑器删除节点时发送 `operation_id`，恢复时向 `POST /api/v1/canvases/{canvas_id}/nodes/restore` 提交 `operation_ids` 数组。只允许原操作人且仍有当前画布编辑权限时恢复。服务端保留 24 小时，恢复后清除快照正文。没有操作 ID 的旧调用不会产生可撤销记录。恢复时如遇首帧或尾帧冲突，整批返回 409，保留当前连线和删除记录。核对连线后可在有效期内重新请求恢复。
- 页面内撤销记录上限为 50 步，页面刷新、账号切换或远端结构变化可能清除本地撤销栈。服务端快照用于保障恢复时的数据完整性，不能替代长期工程备份。已取消的任务不会因恢复节点自动重启。
- 画布列表默认按更新时间倒序，用 `before_updated_at` 和 `before_id` 继续查询。传 `sort=created_desc` 或 `sort=created_asc` 时改用 `before_created_at` 和 `before_id`，同一时间戳的记录按同方向的 ID 排序。续页时保持空间、团队、项目、排序和搜索条件一致。标题搜索按字面量匹配，`%` 和 `_` 不作为通配符。列表默认仍返回会话，可传 `include_threads=false` 省去会话加载，传 `include_total=true` 从 `X-Total-Count` 读取匹配总数。
- 工作区每次展示 48 个画布，多取 1 个判断是否有下一页。标题搜索停顿 250 毫秒后请求服务端，项目名仍在本地筛选。全选时按需补齐其余页面，仅选择本人拥有的内容，超过 200 个画布会提示缩小范围。批量操作失败不会自动重发。首页最近画布与项目内切换列表保留原有用途。
- 断网重连后，读取协作快照遇到临时错误会延迟重试，最多 3 次。生成提交没有收到确认时先同步任务状态，避免自动重复扣费。时间轴保存失败后保留本地修改，暂停自动保存，请核对最新状态后点击重试。同一编辑会话创建草稿时复用 `operation_id`，服务端在当前用户与画布范围内检查已创建的节点。重复请求返回同一份草稿，内容不同则返回 409 并附上 `draft_node_id`，由编辑器提供冲突处理。关闭页面后不保证保留未保存的本地内容。
- 只更新标题、描述、封面或视口的 PATCH 返回画布摘要，响应里的空 nodes、edges 和 threads 不能用来替换已加载的图。需要完整图时调用详情或 bootstrap。

## 后台执行和监控

- `GET /api/v1/health` 用于存活检查，`GET /api/v1/ready` 用于确认数据库、Redis 与 ARQ Worker 都可以提供服务。依赖不可用时，后者返回 503。
- 时间轴 ARQ 渲染和工程包导出通过 Redis 共享并发额度。`TIMELINE_MAX_CONCURRENT_JOBS` 默认 2，所有 Worker 应统一配置。内存较小的实例可从 1 开始实测。额度不足时延迟 5 秒重新排队，释放 ARQ 执行名额。同一任务只能从 queued 领取一次。被中断的任务进入失败或取消状态，需要用户重新提交，避免重复执行。
- 时间轴已授权云端素材优先使用存储 SDK 流式下载，粗剪大素材使用临时文件。时间轴、粗剪 MP4 和工程 ZIP 使用文件流上传。瞬时故障最多尝试 3 次，临时预览在上传前登记过期清理。普通成片上传前写入 Redis 待确认记录，落库后移除。每小时检查滞留 24 小时以上的记录，仅对指定成片目录下、数据库资产表未引用的随机对象键执行清理。Redis 不可用期间的手动导出会记录日志，需要核对对象清单。不同部署请隔离数据库、Redis 和对象存储命名空间。
- 后台任务运行时每 20 秒刷新心跳，连续约 100 秒未续期后可被定时任务回收。排队时限为 40 分钟。每分钟的清理任务还会删除过期快照，并为滞留的协作通知发布重新同步信号。Worker 全部停机时要等至少一个实例恢复才能清理。
- 建议对 `/ready` 持续失败、任务回收异常和反复同步失败设置告警。关注 Redis 的 `timeline:job_deadlines` 中逾期的任务以及 SQL 表 `canvas_sync_requests` 中最早请求的等待时间。

## 备份、恢复验证与告警

[备份脚本](../backend/scripts/lumen_backup.py) 适用于本机 PostgreSQL 与本地媒体目录。默认数据库为 `lumen`，默认本地媒体目录为 `/opt/lumen/storage`，备份目录为 `/opt/lumen/backup/sets`。运行前核对生产实际路径、数据库、磁盘余量与 Python 虚拟环境。Linux 上以 root 启动时由 postgres 系统账号执行数据库命令。容器环境可附加 `--container 容器名` 在 PostgreSQL 容器内运行数据库工具。

从部署目录执行以下命令。先完成一次备份和恢复验证，再启用定时任务。

```bash
cd /opt/lumen/app/backend
.venv/bin/python -m scripts.lumen_backup create
.venv/bin/python -m scripts.lumen_backup verify
.venv/bin/python -m scripts.lumen_monitor
```

- 备份目录权限为 0700，脚本先写临时目录，生成 PostgreSQL 自定义格式备份、本地媒体归档与 SHA-256 清单，校验后整体改名。默认不清理历史。定时模板使用 `--retain-days 7`，只轮换符合命名规则且校验通过的完整备份集，至少留下最近两份。请另存一份加密异地副本。
- `verify` 默认读取最新备份，也可用 `--name` 指定目录名。它校验文件，解包到临时目录，在随机新建的 `lumen_verify_*` 数据库执行还原，读取迁移版本、画布和节点数，结束后删除本次演练库。按创建时间倒序抽查至多 64 个仍被节点当前输出的 `asset_id` 或 `object_key` 引用的本地图像、音频和视频，跳过 `previews/`。检查读取和已知文件大小，缺失或不符时按资产 ID 报错。成功结果中的 `active_local_media_checked` 为抽查数量，零表示没有匹配记录。不覆盖当前业务库。只对受信任来源的备份执行恢复。恢复演练至少预留一份解压后媒体与数据库的空间。
- 备份不包含 TOS、S3、OSS 远端对象、Redis 中的在途任务、密钥和环境文件。对象存储需要独立配置版本保留、异地复制并抽检对象可读性，密钥与 `.env` 单独加密保管。数据库和文件按顺序采集，重要升级前应先暂停写入并排空队列。灾难恢复时使用独立库、独立 Redis 和独立存储目录核验用户、画布、版本与媒体，再切换服务。
- [监控脚本](../backend/scripts/lumen_monitor.py) 从后端工作目录加载应用配置，输出 JSON。退出码 0 表示正常，1 表示存在告警。检查就绪接口、排队超过 5 分钟的任务、超期 90 秒仍未回收的心跳、超过 3 分钟未同步的画布、近 15 分钟创建且失败的 Agent 运行数达到 5、最新备份超过 36 小时、备份盘或 Linux 可用内存低于 10%。队列检查只采样最早 256 项并排除正在执行的任务。另输出 `failures_observed_15m`，按失败发生时间统计，覆盖较早启动的长任务，不改动原告警阈值。备份新鲜度检查不能代替完整恢复演练。
- [systemd 模板](../deploy/systemd) 每日 03 点 15 分后随机延迟最多 5 分钟备份，每分钟监控一次。将四个文件复制到 `/etc/systemd/system/` 后运行 `systemctl daemon-reload` 及 `systemctl enable --now lumen-backup.timer lumen-monitor.timer`。用 `journalctl -u lumen-monitor.service -u lumen-backup.service` 检查结果。外部通知需由现有告警平台接入失败状态或日志。停用时执行 `systemctl disable --now lumen-backup.timer lumen-monitor.timer`。
- [Nginx HTTPS 示例](../deploy/nginx-https.conf.example) 需要替换域名、证书、前端根目录、上游地址与上传限制。备份原站点配置，确认 DNS 和证书就绪，保留证书续签所需路径，再执行 `nginx -t`。验证登录、SSE 重连和历史媒体访问。回退时恢复原配置并再次测试，成功后重载。

## 第四轮评测、费用与自动成片

升级时先让在途评测结束或取消，再同步更新 API 和 Worker，最后更新前端。旧评测结果不会重算。对比新旧模型时，用相同用例、模型参数、裁判和每例次数重跑基线。新批次会在排队时保存用例正文、初始画布、执行参数和评分规则，执行、裁判重试和试验详情共用该快照。比较时优先展示候选批次的元数据。旧批次无快照，展示和重试仍依赖当前用例，无法追溯过去被覆盖的内容。

- **评测判定**　每轮检查使用当轮结束时的画布。纯文本回合只有标点或空白时不通过。裁判缺项、重复评分或返回额外维度时保留为未知。严格全通过要求每例跑满指定次数。全被预算跳过的用例不参与计分或用例增删比较，先看运行状态与实际执行数，再比较得分。
- **用量和预算**　费用上限支持 0.0001 至 10000 元，最多四位小数。页面按两组示例 Token 用量试算，实际成本受路由、上下文、工具轮次和缓存影响。候选模型和裁判共用预算，包含结构化输出重试和文本回退。达到费用或 Token 上限后停止新请求，在途请求仍可产生费用。取消时保留已返回的用量。已发出请求但响应丢失时暂停后续请求。缺失用量和外部参考费率需结合供应商账单核对。
- **生成重试**　后台生成遇到提交超时、无法确定供应商是否受理时停止重发。先核对供应商任务记录，再决定是否重新生成。视频提供方明确支持续查时沿用原供应商任务 ID。已取得的媒体上传遇到临时故障时，沿用同一对象键，合计最多尝试三次。
- **离线验证**　`tests/test_eval_stability.py` 用脚本响应驱动 Agent，在三镜头用例中实际调用 FFmpeg 合成视频、音频和字幕，随后只改草稿。测试用低分辨率视频和校准音，单条占位素材最长 360 秒，自动时长使用 5 秒样本。该限制只作用于评测。真实镜头的角色一致性、配音表现、模型指令遵循率和供应商扣费需在受控预算下另行验证。

## 第五轮架构与维护

模块分工和变更检查见 [架构与维护约定](ARCHITECTURE.md)。后端架构脚本从仓库读取 Python 和 TypeScript 文件，前端静态导入检查由 `npm test` 执行。两项都不需要真实供应商密钥。

## 第六轮工作室、发布与磁盘维护

本轮设计和测试范围见[第六轮稳定性设计](ROUND6.md)。没有数据库迁移。生成请求的保存依赖、剪辑和上传回调、分组执行以及退出演练均有对应回归。工作室自动化测试使用 Vite 同源静态资源代理，不依赖向外部存储请求图片。

### 长连接退出

对使用 systemd 和 Uvicorn 命令行的 API，可在核对现有单元后安装[退出配置](../deploy/systemd/lumen-api.service.d/drain.conf)。确认服务名、现有 ExecStop 顺序、运行目录权限和启动参数。显式命令行参数会覆盖 Uvicorn 环境变量。不要覆盖已有的同名配置。该配置不应用于 Worker。

1. 在同样的启动环境演练。将配置放到 `/etc/systemd/system/lumen-api.service.d/drain.conf`，执行 `systemctl daemon-reload`，通过 `systemctl cat lumen-api` 检查实际配置。在排空在途任务后按正常发布步骤启动新版。
2. 新进程运行时共用一个停止标记文件，每个 API 进程只开一个监视任务。系统停服时创建标记，关闭画布和通知 SSE。普通请求仍有 40 秒退出窗口，systemd 预留至 75 秒。启动前移除旧标记。首次替换旧版本时，旧进程尚不具备此能力。
3. 在演练环境保持画布和通知连接，切换服务后检查浏览器重连、事件续传、就绪接口、Worker 和下一次定时巡检。遇到退出超时检查剩余连接及在途请求，不将监控失败静默处理。回退时恢复原配置并重新加载 systemd。

### 历史发布占用

[发布清理工具](../backend/scripts/lumen_releases.py) 面向 `/opt/lumen/app` 与 `backup/pre-<提交号>` 结构。发布结束、没有并发切换时从后端目录执行以下预览。

```bash
.venv/bin/python -m scripts.lumen_releases --root /opt/lumen --days 14
```

预览输出当前提交、预计可回收文件字节数和相对路径。确认清单及可用恢复点后，在相同参数后加 `--apply` 才执行。默认保留 14 天，最短 7 天，另保留当前、直接回退版本和最近两次完成的发布。仅处理过期发布的安装包、旧虚拟环境，以及旧清单能确认且内容匹配的冗余前端缓存。缺失当前或回退记录时停止。没有完整记录的遗留文件应单独核对。

工具不删除历史应用源码、环境配置、数据库转储、媒体或常规备份集。更早的版本如需恢复，可能需要用锁文件重建虚拟环境。长期未刷新的浏览器标签页在旧资源清理后可能需要重新加载。常规备份轮换和异地副本仍按原方案执行。

## 第七轮手动生成、分组与全屏编辑

设计和复核记录见[第七轮设计与验收](ROUND7.md)。

- `POST /api/v1/nodes/{node_id}/execute-direct` 接受可选的 `request_id`。节点未被删除时，同一发起人、同一请求号、同一节点和参数在记录保留期间返回原作业。换参数复用请求号，或同节点还有活动任务时提交新请求，返回 409。旧客户端不传请求号时由服务端生成，无法靠重发原请求确认结果。正常结束后主动再次生成会产生新任务，可能再次计费。
- `GET /api/v1/canvases/{canvas_id}/direct-jobs?requests=a,b` 只返回发起人自己的记录，每批最多 50 条。分组按本次请求确认，成功的输出被替换会返回 `superseded`，下游提交还要核对 `parent_requests`。在同一批次内，查无记录宽限 30 秒，读取持续失败约 60 秒或单轮等待约 60 分钟后标为未确认。未确认不会重发生成，也不会使用历史结果触发下游。中止前端等待并不取消已受理的任务。
- 未领取的任务在 15 分钟后失效，运行任务的回收期限为领取时起 `arq_job_timeout_seconds` 加 120 秒，默认共 37 分钟。Worker 启动和定时扫描处理过期记录，每次最多 100 条，Worker 停机期间需要等它恢复。已结束记录保留约 7 天，每次扫描最多清理 500 条。删除节点会立即解除回执关联，旧任务不能继续领取或写回。后台扫描会把断开关联的活动记录标为已取消。撤销删除不会重新关联回执，在保留期内沿用原编号提交会收到 409，画布查询也不会返回这些旧任务。失败或取消后请先核实供应商是否已受理，再决定是否重新发起。
- 全屏文本关闭前等待最后一次保存。遇到冲突先复制保留编辑内容，再查看最新版本。草稿保留在打开的编辑器中，刷新页面或放弃草稿可能丢失未确认的内容。
- 回退前同样暂停提交并排空队列。用 `SELECT status, count(*) FROM direct_jobs WHERE status IN ('queued','running') GROUP BY status` 确认没有活动记录，并核对队列和 Worker。优先保留增量表与迁移版本，一并回退前端、API 和 Worker 的代码。若必须降级数据库，先备份并用含当前迁移的版本执行，降回 0013 会删除手动生成记录。

## 本地验证

全套检查使用独立测试库和 Redis，不要把测试指向正在使用的业务数据库。GitHub Actions 中的服务配置见 [stability.yml](../.github/workflows/stability.yml)。测试不需要外部模型账号。运行 PostgreSQL 竞争测试时保持该测试队列无人消费。

以下命令从项目根目录执行。预先将 `DATABASE_URL` 设置为临时 PostgreSQL 16 的 asyncpg 连接串，`REDIS_URL` 指向独立的 Redis 7 测试库。保留这两个变量供浏览器测试使用。

```bash
export APP_ENV=test STORAGE_PROVIDER=local
export JWT_SECRET_KEY="$(openssl rand -hex 32)"
(
  cd backend
  uv sync --locked --extra dev
  uv run --frozen python -m scripts.lumen_architecture
  uv run --frozen ruff check app tests scripts/lumen_*.py
  uv run --frozen ruff format --check app tests scripts/lumen_*.py
  uv run --frozen alembic upgrade head
  uv run --frozen alembic check
  LUMEN_TEST_POSTGRES=1 uv run --frozen pytest -q -n0 tests/test_canvas_stability.py tests/test_media_stability.py tests/test_eval_stability.py tests/test_session_boundaries.py tests/test_generation_budget.py tests/test_result_review.py
  export DATABASE_URL="sqlite+aiosqlite:///$(mktemp -d)/test.db"
  uv run --frozen alembic upgrade head
  uv run --frozen alembic check
  uv run --frozen pytest -q
  uv run --frozen python -m app.cli eval validate
)
(
  cd frontend
  npm ci
  npm test
  npm run build
  npx playwright install chromium
  LUMEN_BENCH=1 npm run test:e2e -- --workers=1
)
```

浏览器测试使用独立的团队创建者和获授权的编辑者两个账号，需要本机 8000、4179 两个端口可用。已有 Chrome 的机器也可设置 `PLAYWRIGHT_CHANNEL=chrome`。价格对照测试直接调用后端虚拟环境的 Python，检查 TypeScript 和 Python 在同一组参数下的估算。测试结果不代表供应商报价、实际扣费或模型生成质量。

### 多标签与交付回归

在上面的隔离环境中，进入 `frontend` 目录运行 `LUMEN_BENCH=1 npm run test:e2e -- --grep 'six tabs share|versioned delivery' --workers=1 --reporter=list`。测试会按 1、2、4、5、6 个标签页记录健康请求的协议、浏览器排队和总耗时，同时检查画布事件流、协作通知接管、草稿恢复，以及交付卡刷新和 ZIP 下载。健康请求只能定位连接等待，模型响应时间请查看用量审计。

HTTP/1.1 下，浏览器优先通过 Web Locks 协调同源画布事件流，目标为最多四条，前三条持续工作。第四条有其他标签页等待时会轮换，按各自的游标恢复并重新核对画布。标签页较多时，流式回复可能分批出现。HTTP/2 和 HTTP/3 不使用此限制。

同账号的通知通过 BroadcastChannel 共享事件类型、未读数和原因。Web Locks 不可用时，页面通过独立的 BroadcastChannel 协调连接，仅广播临时编号和加入、存活、离开信号。每 3 秒发送一次存活信号，超过 15 秒未响应的页面会被移出。后台标签页被系统限速时，连接数可能短时波动。若 BroadcastChannel 也不可用，通知仍由每页单独订阅，多标签页可能出现排队。

排查慢请求时，先区分浏览器连接排队、服务端并发限制和模型处理时间。浏览器性能面板里的 `lumen:` 时间标记可按运行 ID 对照提交、首个反馈、审批、任务返回、预览和下载。`worker-start` 记录浏览器收到任务开始事件的时间，`download` 记录文件请求成功并交给浏览器的时间。图片或播放控件进入视口不表示媒体已经完整播放。

### 大画布回归

`LUMEN_BENCH=1` 会在隔离测试库创建 500、1000、2000 个文本节点及相邻连线，分别用全新浏览器上下文运行。构建后可以单独运行 `LUMEN_BENCH=1 npm run test:e2e -- large-canvas --workers=1 --reporter=list`。测试记录从导航到首个可见卡片的耗时、首屏挂载峰值和浏览器长任务，检查连线、拖拽保存、撤销保存、框选及缩放，并验证整组拖动和撤销各只发送一次批量保存。CI 检查功能和是否退回全量挂载，不按固定毫秒数判定。不同设备、浏览器和网络的耗时不可直接比较。

设置 `LUMEN_SWITCH_ROUNDS=24` 可在 2000 节点用例中增加往返切换次数。Chromium 在垃圾回收后采样 JS 堆、事件监听器和 DOM 节点数量。仅对同环境下的变化趋势作比较，不能代表浏览器进程总内存或实际连续使用数小时后的表现。

大画布的首屏裁剪和自动排版共用未挂载节点的尺寸估计，挂载后优先使用真实测量结果。预估尺寸和锚点不会写入画布数据。自动排版在点击时加载独立 Worker，最长运行 60 秒。切换画布时终止计算，排版期间若图数据已变则放弃旧结果。排版资源仍较大，生产环境需允许从本站加载 Worker 脚本。

扩大试用前仍应在受控预算下抽查真实模型和存储，核对审批价格、实际用量、供应商异常、长片内存峰值和多用户负载。评测命令 validate 只检查 YAML 结构。
