# Lumen 稳定性迭代与回归指南

## 升级顺序

本轮包含数据库迁移 `0013_canvas_recovery`。先备份数据库，安排旧版客户端结束编辑。执行数据库升级后，部署同一版本的 API、Worker 和前端，并让用户刷新旧页面。

```bash
cd backend
uv sync --locked --extra dev
uv run --frozen alembic upgrade head
uv run --frozen alembic check
```

新表 `canvas_deletions` 保存删除快照，`canvas_sync_requests` 用于在协作通知投递失败时重新同步。回退到 0012 会删除两张表，回退前应先处理待恢复操作。迁移不会恢复旧版本运行期间已经丢失的历史记录。存量库若有索引差异，先检查原始 0004 至 0008 的 SQL 和当前索引定义，再决定迁移方案。

## 编辑与协作约定

- 前端根据实际改动构造 PATCH。标题、提示词等会带上 `expected` 中的原值。同一字段已变化时返回 409，客户端请求重新同步。其他集成应采用同样的条件写入方式。未附条件的旧客户端仍可以提交一般字段。
- 对已有时间轴优先使用专用草稿接口并传 `expected_revision`。通用 PATCH 修改已有时间轴时必须传正确的 `expected_revision` 并写入更高的版本号。切换输出版本由后端从保留的快照生成新修订。
- 编辑器删除节点时发送 `operation_id`，恢复时向 `POST /api/v1/canvases/{canvas_id}/nodes/restore` 提交 `operation_ids` 数组。只允许原操作人且仍有当前画布编辑权限时恢复。服务端保留 24 小时，恢复后清除快照正文。没有操作 ID 的旧调用不会产生可撤销记录。
- 页面内撤销记录上限为 50 步，页面刷新、账号切换或远端结构变化可能清除本地撤销栈。服务端快照用于保障恢复时的数据完整性，不能替代长期工程备份。已取消的任务不会因恢复节点自动重启。
- 画布列表使用 `before_updated_at` 和 `before_id` 联合游标，继续查询时保持原筛选条件，可传 `search` 搜索标题。默认每页 100 项。工作区合并所有页面供本地排序和多选使用。首页最近项目仍使用显式上限。
- 只更新标题、描述、封面或视口的 PATCH 返回画布摘要，响应里的空 nodes、edges 和 threads 不能用来替换已加载的图。需要完整图时调用详情或 bootstrap。

## 后台执行和监控

- `GET /api/v1/health` 用于存活检查，`GET /api/v1/ready` 用于确认数据库、Redis 与 ARQ Worker 都可以提供服务。依赖不可用时，后者返回 503。
- 时间轴渲染和工程包导出共享每个 Worker 的媒体并发额度。`TIMELINE_MAX_CONCURRENT_JOBS` 默认 2。按内存和 CPU 负载调整，多个 Worker 的额度分别计算。ZIP 使用文件流上传。应结合素材下载、转码和成片内存监测峰值。
- 后台任务运行时每 20 秒刷新心跳，连续约 100 秒未续期后可被定时任务回收。排队时限为 40 分钟。每分钟的清理任务还会删除过期快照，并为滞留的协作通知发布重新同步信号。Worker 全部停机时要等至少一个实例恢复才能清理。
- 建议对 `/ready` 持续失败、任务回收异常和反复同步失败设置告警。关注 Redis 的 `timeline:job_deadlines` 中逾期的任务以及 SQL 表 `canvas_sync_requests` 中最早请求的等待时间。

## 本地验证

全套检查使用独立测试库和 Redis，不要把测试指向正在使用的业务数据库。GitHub Actions 中的服务配置见 [stability.yml](../.github/workflows/stability.yml)。测试不需要外部模型账号。运行 PostgreSQL 竞争测试时保持该测试队列无人消费。

以下命令从项目根目录执行。预先将 `DATABASE_URL` 设置为临时 PostgreSQL 16 的 asyncpg 连接串，`REDIS_URL` 指向独立的 Redis 7 测试库。保留这两个变量供浏览器测试使用。

```bash
export APP_ENV=test STORAGE_PROVIDER=local
export JWT_SECRET_KEY="$(openssl rand -hex 32)"
(
  cd backend
  uv sync --locked --extra dev
  uv run --frozen ruff check app tests
  uv run --frozen ruff format --check app tests
  uv run --frozen alembic upgrade head
  uv run --frozen alembic check
  LUMEN_TEST_POSTGRES=1 uv run --frozen pytest -q -n0 tests/test_canvas_stability.py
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
  npm run test:e2e
)
```

浏览器测试需要本机 8000、4179 两个端口可用。已有 Chrome 的机器也可设置 `PLAYWRIGHT_CHANNEL=chrome`。价格对照测试直接调用后端虚拟环境的 Python，检查 TypeScript 和 Python 在同一组参数下的估算。测试结果不代表供应商报价、实际扣费或模型生成质量。

扩大试用前仍应在受控预算下抽查真实模型和存储，核对审批价格、实际用量、供应商异常、长片内存峰值和多用户负载。评测命令 validate 只检查 YAML 结构。
