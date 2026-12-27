# Lumen 架构与维护约定

第六轮工作室、生成依赖和服务退出的变更见[第六轮设计](ROUND6.md)。下文入口规模记录第五轮基线，现行约束以架构脚本为准。

## Agent 工具写入与协作

- [执行权校验](../backend/app/agents/tool_lease.py) 直接查询运行状态、画布和 `lease_epoch`，避免复用会话缓存。会话工具先检查执行权，再在正式写入的短事务内加锁复核。媒体准备在加锁前执行。没有租约的独立调用沿用原行为。已经发出的供应商请求仍按原结算规则处理。
- 画布设置、分享开关和图编辑写入共用画布锁。PostgreSQL 使用行锁，SQLite 在读取前[启动写事务](../backend/app/services/canvas_lock.py)。[首尾帧检查](../backend/app/agents/ops/frame_slots.py) 同时检查整批候选边，排除被替换的旧行，允许原子交换。
- 新增或更新连线时，变更集用 `after_edge` 记录两端节点、连接点和元数据。派生媒体的连线快照仅传回 Worker。撤销前按每条边最后一次操作比对，旧记录只能从时间戳推断部分后续修改。拒绝审批、取消和入队失败共用[自动连线回滚](../backend/app/agents/ops/edge_rollback.py)，对比快照后只广播实际删除的连线。
- [团队](../frontend/src/store/useTeamStore.ts)与[通知](../frontend/src/store/useNotificationStore.ts)分别按用户会话和请求顺序过滤迟到的回调。已读操作完成后合并期间的刷新请求。列表附带未读总数时直接使用，避免从截断的第一页推算。分享响应还要核对发起请求的画布。

## 跨阶段回归约束

- [手动作业](../backend/app/services/direct_jobs.py) 的去重键在节点删除时保留，已置空的外键不能在撤销时重新关联。入队、准备和调用前使用[上下文格式规则](../backend/app/orchestration/upstream_text.py)校验文案。发送后仍按原有素材、权限和任务归属校验结果。
- [画布编辑](../backend/app/services/canvas_edits.py) 在持有画布锁时检查创建、重接和整批恢复后的首尾帧占用情况。[画布历史](../frontend/src/store/canvasHistory.ts) 将首尾帧互换的撤销和重做合并为一次条件写入。运行取消先按编号锁定并刷新运行，核对发起人后按编号锁定任务。提交成功后再通知后台。
- [补读](../frontend/src/hooks/canvasStream/reconcile.ts) 跟踪请求期间的本地写入，跳过受影响的节点和边，队列结束后合并补读。切换会话、画布或卸载订阅会使旧回调失效。
- 手动生成的进度、结果、失败和取消事件附带 `direct_job_id` 与 `direct_job_created_us`。后者是作业受理时的 UTC 微秒时间。[订阅端](../frontend/src/hooks/canvasStream/nodeEvents.ts) 按节点区分作业。不同作业无法比较先后时只读核对，不能依赖 Redis 发布顺序，也不重发生成请求。

## 8E 权限、事务与模型规则

### 权限与协作

- [画布和文件夹权限](../backend/app/services/canvas_access.py) 先判定资源可见性，再判定管理权与编辑权。退出团队后，旧的创建者身份或文件夹授权不能恢复团队访问权。[HTTP 适配器](../backend/app/api/deps.py) 保留原接口与错误详情，资源不可见返回 404，已可见但只读返回 403。后台查询从服务模块直接引入。
- [列表元数据](../backend/app/services/access_metadata.py) 批量查询拥有者、团队与成员、关联文件夹、授权和待处理申请，随后复用详情页的角色判断。同一会话中既缓存命中也缓存缺失。画布与文件夹加锁读取、手动作业复核会刷新权限缓存及 ORM 对象。调用方暂缓自动写入时，保留已修改字段并重新读取其他字段。事务结束或关闭会话都会清除权限缓存。新增角色时在 [画布回归](../backend/tests/test_canvas_stability.py) 对照列表与单条读取，并核对查询次数。
- [权限清理](../backend/app/services/permission_cleanup.py) 和 [运行取消](../backend/app/services/run_cancellation.py) 只修改外层事务内的记录并登记待处理动作。提交成功后，由调用方执行 [flush_pending_user_revocations](../backend/app/services/post_commit.py)。保存点提交只合并到父事务，回滚或关闭丢弃本层动作。手动停止保留原有的显式运行取消信号，先提交已付费结果的收尾状态。通知、Redis 标记与检查点清理依旧尽力投递，进程崩溃后不会从数据库重放这份内存队列。
- 剪辑、视频拆解与自动标题通过 [事件发布接口](../backend/app/core/redis.py) 发送画布事件。写集成测试时在真实调用点替换发布函数，核对事件内容、事务顺序与失败路径。

### 模型与估价

| 改动 | 后端入口 | 前端入口 |
| --- | --- | --- |
| 增加模型或兼容旧名称 | [目录与别名](../backend/app/core/model_catalog.py) | [目录](../frontend/src/config/models/catalog.ts)、[名称识别](../frontend/src/config/models/names.ts)、[归一化](../frontend/src/config/models/normalization.ts) |
| 选择默认模型或限制降档 | [选择线索](../backend/app/agents/model_hints.py)、[档位约束](../backend/app/agents/model_policy.py)、[智能选择](../backend/app/agents/model_selection.py) | [选型](../frontend/src/config/models/selection.ts) 与 [音频](../frontend/src/config/models/audio.ts)、[视频](../frontend/src/config/models/video.ts)、[图像](../frontend/src/config/models/image.ts) 能力 |
| 展示价格与校验开关 | [权威估价](../backend/app/core/pricing.py)、[参数解释](../backend/app/core/model_params.py) | [展示估价](../frontend/src/config/models/pricing.ts)、[跨语言对照](../frontend/tests/pricing.test.js) |
| 节点与连线事件、撤销快照 | [事件快照](../backend/app/agents/ops/event_snapshots.py) | [流式节点事件](../frontend/src/hooks/canvasStream/nodeEvents.ts) |

[serializers.py](../backend/app/agents/ops/serializers.py) 和 [models.ts](../frontend/src/config/models.ts) 兼容旧导入。新规则直接引用所属模块，避免通过展示入口引入图标和状态库。DeepSeek TTS 仅在后端兼容目录保留。前端经济档与质量档默认值对照图像和视频，自动档继续交由选型逻辑判断。

估价读取保存时的参数。举例来说，音频驱动视频可能按小数秒估价，旧分辨率需要按模型查找适用档位，不能先套用当前控件选项。通用估价开关识别明确开启的值，未提供开关时沿用模型默认值，部分供应商请求仍兼容历史非空字符串。合成语音缺少正文时按模型选择备用文本或最低估价。图片序列与分层参数、音轨数和时长依照后端字段优先级读取。展示估价按后端规则舍入到四位小数，不参与审批与费用结算。

## 8D 画布事件与媒体编辑

[画布订阅入口](../frontend/src/hooks/useCanvasStream.ts) 随当前画布和登录会话创建与清理。即使一次渲染内离开后又打开同一画布，旧回调也会失效。[事件传输层](../frontend/src/api/agentRuns.ts) 继续处理带编号事件去重、重连和 `Last-Event-ID`。新增业务事件时，先检查它会改变哪些状态，再为对应的合并规则补回归。

| 修改内容 | 从哪里开始 | 需要保持的行为 |
| --- | --- | --- |
| 节点进度和输出 | [nodeEvents](../frontend/src/hooks/canvasStream/nodeEvents.ts) | 同时看活动版本、历史记录和裁剪前的最大版本。重复输出不重置新任务，也不重复提示。编辑中或等待保存的提示词优先。远端补丁不触发保存或加入撤销历史 |
| 线程文本和思考片段 | [threadDeltas](../frontend/src/hooks/canvasStream/threadDeltas.ts) | 每次订阅独立缓冲，按线程、运行号刷新。收到完成或停止事件时先处理对应片段，离开画布时清空待处理内容 |
| 断线补读 | [reconcile](../frontend/src/hooks/canvasStream/reconcile.ts) 与 [snapshotRules](../frontend/src/hooks/canvasStream/snapshotRules.ts) | 同时只读一份快照。合并前复核游标、待保存记录、变化的节点和边及边的端点。与实时事件冲突时最多追加一次追赶读取，重试同样遵守合并规则。网络错误只重试读取 |
| 音频引用 | [audioEdgeRules](../frontend/src/components/canvas/nodes/audioEdgeRules.ts) 与 [audioParams](../frontend/src/components/canvas/nodes/audioParams.ts) | 根据目标模型与用途按原顺序保留兼容来源，跳过派生连线。组件执行删除与提示 |
| 视频设置与帧 | [videoNodeRules](../frontend/src/components/canvas/nodes/videoNodeRules.ts) 与 [videoFrameActions](../frontend/src/components/canvas/nodes/videoFrameActions.ts) | 保存、运行、换模共用能力约束。显式槽位优先。交换时将两条连线和帧地址放进同一次条件写入。纯本地帧只写节点 |
| 样片升清和上传 | [videoDraftActions](../frontend/src/components/canvas/nodes/videoDraftActions.ts)、[mediaTarget](../frontend/src/components/canvas/nodes/shared/mediaTarget.ts) 与 [uploadNodeMedia](../frontend/src/components/canvas/nodes/shared/uploadNodeMedia.ts) | 保存成功后再次核对样片版本及任务号。`draft_task_id` 仅用于当次升清。等待保存期间如果运行状态已由其他任务接管，则放弃提交和错误回写。失败时只恢复仍属于本次操作的参数。结果未确认时沿用请求号查询，重试前核对已恢复的参数与样片身份。上传保留此前的版本记录 |

[事件样例](../backend/tests/fixtures/canvas_events.json) 由 [Python 发布测试](../backend/tests/test_canvas_event_contract.py) 和 [客户端订阅测试](../frontend/tests/canvasStream.test.ts) 共同读取。媒体参数和异步写入分别见 [规则测试](../frontend/tests/mediaPlans.test.ts) 和 [保存与提交测试](../frontend/tests/studioActions.test.ts)。修改帧逻辑时还要运行 [浏览器用例](../frontend/e2e/workspace.spec.ts)，核对真实写入次数和撤销后的数据。

## 8C 会话与批处理

[会话入口](../backend/app/orchestration/session_runner.py) 持有租约、心跳、模型循环和退出清理。修改等待、计量或撤销时，先确认谁能提交状态、什么条件下可以发布事件。

| 修改位置 | 需要保留的行为 |
| --- | --- |
| [用量](../backend/app/orchestration/session_usage.py) 和 [推进规则](../backend/app/orchestration/session_policy.py) | 每次模型尝试单独计算累计值的增量。流式快照遗漏字段时保留已记录值。请求号按出现顺序去重。停止、预算、结果审看和依赖范围判断不读写数据库。 |
| [审批准备](../backend/app/orchestration/session_progress.py) 和 [会话持久化](../backend/app/orchestration/lease.py) | 高费用任务在加锁后重新检查，按会话、任务、节点的顺序取锁。任务、节点和等待状态一起提交。[Worker](../backend/app/orchestration/task_executor.py) 领取前再次确认任务没有转为待审批。最终回复和[上下文用量](../backend/app/orchestration/session_meter.py)在同一笔收尾事务中写入。 |
| [等待切换](../backend/app/orchestration/session_wait.py) 和 [新指令替换审批](../backend/app/orchestration/session_steer.py) | 先保存等待状态再释放租约。等待生成时先发布已保存的中间回复。等待审批时先检查新指令，避免展示已被替换的审批卡。释放后再次核对代次。本轮返回 `waiting_generation` 时，下一轮 `generation_done` 可能已经入队。 |
| [媒体预检](../backend/app/agents/ops/media_planning.py) 和 [虚拟图](../backend/app/agents/ops/media_graph.py) | [画布](../backend/app/agents/ops/media_canvas_plan.py)、[媒体片段](../backend/app/agents/ops/media_clip_plan.py)和[时间线](../backend/app/agents/ops/media_timeline_plan.py)按输入顺序推演。所有别名查找同一节点的最新状态。进入[渲染](../backend/app/agents/ops/media_rendering.py)前结束可安全释放的只读事务。渲染返回前由预处理代码跟踪和清理上传对象，返回后交给[批处理入口](../backend/app/agents/ops/batch_executor.py)。 |
| [撤销入口](../backend/app/agents/ops/changeset.py) 和 [冲突检查](../backend/app/agents/ops/revert_plan.py) | 加锁后先检查版本、更新时间、时间线修订、其他会话与手动作业占用，再按原操作逆序处理[节点和边](../backend/app/agents/ops/revert_graph.py)、[设置和角色卡](../backend/app/agents/ops/revert_settings.py)、[素材和模板](../backend/app/agents/ops/revert_library.py)。节点锁由取得锁的执行进程释放。子模块不提交、不发布事件。 |

[会话回归](../backend/tests/test_session_boundaries.py) 在 SQLite 和 PostgreSQL 上覆盖等待、抢占、消息写入失败与唤醒。[严格外键和回滚测试](../backend/tests/test_canvas_fk_and_rollback.py) 覆盖工具回滚、审批中断、多别名、上传清理和撤销冲突。运行方法见[稳定性指南](STABILITY.md)。

## 8B 节点生成与事务

手动作业由 [direct_jobs.py](../backend/app/services/direct_jobs.py) 受理和领取。Agent 作业由 [task_executor.py](../backend/app/orchestration/task_executor.py) 领取和决定是否重试。两条路径都调用 [execute_node_directly](../backend/app/orchestration/direct_runner.py)，各自保留原有任务编号、回执和取消规则。

| 修改场景 | 首先查看 | 需要保持的行为 |
| --- | --- | --- |
| 单次参数与模型选择 | [direct_inputs](../backend/app/orchestration/direct_inputs.py)、[direct_models](../backend/app/orchestration/direct_models.py) | 复制参数后分离遮罩、临时角色、草稿任务号与覆写确认。沙箱和真实生成复用模型及画幅决策 |
| 模型输入与结果解析 | [文本](../backend/app/orchestration/direct_text.py)、[图像](../backend/app/orchestration/direct_image.py)、[视频](../backend/app/orchestration/direct_video.py)、[音频](../backend/app/orchestration/direct_audio.py)、[沙箱](../backend/app/orchestration/direct_sandbox.py) | 每个模态准备请求并返回候选结果与待写资源。沙箱不发起计费调用，已有视频任务号时禁止用模拟结果代替续查 |
| 请求、取消与用量 | [direct_dispatch](../backend/app/orchestration/direct_dispatch.py)、[provider_call](../backend/app/orchestration/provider_call.py) | 在审计开始前、审计等待结束后复核执行条件。实际注册音色前另行检查。视频只有显式支持 `resume_task_id` 的方法可以续查 |
| 结果合并与派生节点 | [direct_result](../backend/app/orchestration/direct_result.py)、[derived_outputs](../backend/app/orchestration/derived_outputs.py)、[voice_backfill](../backend/app/orchestration/voice_backfill.py) | 用加锁后重新读取的节点计算版本。合并结果时保留等待期间修改的提示词、音色选择和配音视频关联。撤销快照只返回给调用方 |

**发送前**，手动作业在新会话中复核权限、输入来源和准备阶段规范化的配置。Agent 复核任务状态和目标节点。声音注册和主生成均可能产生费用。遇到超时且无法确定是否受理时，沿用保守重试规则。已有视频任务号的续查与新建请求分开处理。

**写入时**，入口按画布、节点的顺序加锁。手动作业复核权限和来源，允许用户在等待时编辑下一次提示词。输出、资源记录、派生节点、手动任务完成回执和待同步记录一起提交。Agent 在提交前再次读取任务，区分取消和允许当前任务完成的 `stop_after_land`。提交前检查租约，失败时回滚本次结果事务。外部存储写入和供应商计费独立于数据库事务。

**并发编辑**时，角色卡回填要比较生成前和写入时的画布、文件夹与角色声音字段。匹配依据变化或文件夹正被锁定时，跳过自动回填，仍保存音频。配音视频仅在来源匹配且节点空闲可写时追加版本。仅最初缺少关联的旧输出允许从连线查找目标。取消后的节点恢复先核对任务归属，任务已经结束时不再重置节点。

**提交后**，入口发布 `node.output` 及相关事件。主输出和必要的 `canvas.patch` 均投递成功后，通过[独立短会话](../backend/app/services/canvas_delivery.py)确认同步。发布或确认失败时保留同步记录。封面更新失败不会触发重新生成。进度事件可能在提交前到达。

验证入口包括[输入与重试](../backend/tests/test_direct_generation.py)、[手动作业和 Agent 竞争](../backend/tests/test_canvas_stability.py)、[视频续查和停止](../backend/tests/test_confirm_mode_and_graceful_stop.py)及[声音注册](../backend/tests/test_voice_cloning.py)。按[稳定性指南](STABILITY.md)使用隔离的 PostgreSQL 与 Redis 执行并发用例。

## 8A 共享规则与会话缓存

- [styleMentionCache.ts](../frontend/src/store/styleMentionCache.ts) 管理风格卡列表、预热请求和订阅。只复用同一用户范围与刷新计数下仍有效的请求。清空缓存会废弃请求并通知打开的菜单。菜单从同一份快照读取数据，刷新失败不能重新启用旧版本。首页在登录身份变化时清空已选风格卡，保留正在编辑的正文。[styleReferences.ts](../frontend/src/store/styleReferences.ts) 保存历史消息回填所需的标题和画幅，退出或切换账号后只保留内置默认值。
- [edge_rules.py](../backend/app/agents/ops/edge_rules.py) 统一连线槽位、别名和派生关系判断。新增别名时同步检查错误提示和连线校验。旧的序列化模块继续转出同一实现。
- [team_access.py](../backend/app/services/team_access.py) 只查询拥有和加入的团队 ID，不提交事务。资源库入口先去除用户 ID 两端空白，团队路由和视频拆解沿用原值。具体资源的授权仍由各调用方校验。
- [audioParams.ts](../frontend/src/components/canvas/nodes/audioParams.ts) 根据表单快照和本次变更生成编辑或运行参数，显式返回配音缓存的变化。音频节点读取最新歌词、应用缓存、清理连线、保存并发起请求。确认覆盖只对当次运行生效。参考音频数量上限由 [mediaParams.ts](../frontend/src/lib/mediaParams.ts) 提供。

针对性回归见[样式请求乱序](../frontend/tests/styleMentionCache.test.ts)、[切换账号](../frontend/tests/styleSession.test.ts)、[音频参数](../frontend/tests/audioParams.test.ts)和[连线与团队查询](../backend/tests/test_shared_rules.py)。修改组件时还需运行[工作区浏览器用例](../frontend/e2e/workspace.spec.ts)，核对首页重复打开风格菜单的请求数和音频格式保存次数。

## 第七轮维护边界

[第七轮设计与验收](ROUND7.md)记录手动任务、分组和编辑的并发约束。以下模块延续原有入口，架构脚本同步收紧生成入口、会话入口、音频节点和视频节点的行数上限。

- [direct_jobs.py](../backend/app/services/direct_jobs.py) 管理请求受理、领取、取消、输出校验和回收。成功写入和任务完成由生成入口在同一事务提交。[node_lease.py](../backend/app/orchestration/node_lease.py) 只维护 Redis 执行锁，数据库记录决定任务能否提交。
- [session_meter.py](../backend/app/orchestration/session_meter.py) 根据会话历史和模型用量计算上下文数据，主循环仍负责会话流程和唤醒。
- [groupExecution.ts](../frontend/src/components/canvas/nodes/groupExecution.ts) 负责分组依赖与任务结果确认。[uploadNodeMedia.ts](../frontend/src/components/canvas/nodes/shared/uploadNodeMedia.ts) 合并图像、音频及视频上传结果，[saveFullscreenText.ts](../frontend/src/components/canvas/studios/saveFullscreenText.ts) 按编辑基线提交文本，二者共用当前画布与节点身份检查。

## 第五轮设计

本轮以 `767dd7f` 为基线。保留现有 HTTP、SSE、ARQ 任务、画布操作名、模型参数、数据库结构和用户界面。一次改动应能说明谁持有状态、谁有权提交、出错后谁负责恢复。按下表从后端到前端分步验证，每一步都可以独立回退代码。

| 边界 | 入口负责 | 独立模块负责 | 必须保持的行为 |
| --- | --- | --- | --- |
| 批量画布操作 | `execute_canvas_ops_batch` 负责幂等、锁、按序分派、提交、回滚和事件发送 | 媒体预处理、批次内索引和变更记录、按领域分组的操作处理器 | 同批引用可以前后衔接，单项校验失败可以继续，未捕获的异常回滚整批。提交前不发送变更事件 |
| 节点生成 | `execute_node_directly` 负责节点锁、取消、事务和投递 | 输入引用、模态请求、审计和结果合并 | 续查原任务、用量审计、输出版本与取消语义一致 |
| Agent 会话 | `run_canvas_agent_session` 负责租约、模型循环、挂起及恢复 | 上下文构造、生成结果汇总与恢复提示 | 跨轮信息、权限范围、任务唤醒与流式事件顺序一致 |
| 画布与运行状态 | Zustand 单例拥有生命周期和订阅 | 数据映射、派生索引、局部状态转换与动作分组 | 保留订阅引用、撤销边界、乱序事件保护和用户隔离 |
| 媒体节点与设置 | 节点保留交互编排，设置窗口管理导航 | 无副作用参数规则、通用交互、独立展示组件和设置分区 | 保留模型能力差异、引用顺序、计价和表单行为 |

## 依赖与变更规则

- 具体操作只接收本批次需要的上下文。每批新建可变集合，禁止在模块级缓存用户、别名、ORM 实例、鉴权结果或临时上传凭证。外部资源准备和事务提交分开。
- 处理器依赖领域规则和批次状态。领域规则不反向导入入口。共用规则移动到双方都能导入的模块，旧的对外入口可显式转发同一个实现。
- 前端只保留一份状态。纯转换通过参数接收快照和事件，界面按需订阅。复用已有权限校验和价格计算入口，前端展示的估价不能作为后端扣费依据。
- 新供应商先验证参数、价格、拒绝、丢失响应和续查行为。新增画布操作必须同步目录与分派测试。新增外部依赖应说明用途与替代方案，锁文件和运行环境一起验证。

## 验收与维护

1. 记录拆分前的关键行为，用回归覆盖顺序、部分失败、回滚、取消、模型参数和前端状态转换。
2. 拆分后检查依赖方向和大入口的规模。重点检查循环依赖、模块共享可变数据、重复提交和依赖外层局部变量的隐式行为。
3. 执行 [稳定性回归指南](STABILITY.md) 的本地与隔离数据库检查，运行构建、计价对照及浏览器测试。外部付费模型、供应商账单和真实并发容量另行验证。
4. 每次修改优先缩小被修改模块的职责。定期复查最大的入口、新增依赖、失败的定时任务及备份恢复记录。架构检查基线变更应在同一提交解释原因，避免用提高阈值掩盖增长。

## 模块索引

下表记录第五轮拆分时的入口文件行数。它用于定位剩余的大模块，不代表性能或缺陷率。业务实现已迁往同目录下的模块，入口名称保持兼容。

| 入口 | 基线行数 | 拆分后行数 | 修改时优先查看 |
| --- | ---: | ---: | --- |
| [batch_executor.py](../backend/app/agents/ops/batch_executor.py) | 15300 | 604 | `batch_context` 保存一次批处理的别名、待提交变更和缓存。`media_planning` 预检虚拟图，`media_rendering` 按依赖顺序生成素材。具体操作从 `dispatch_*` 查找 |
| [direct_runner.py](../backend/app/orchestration/direct_runner.py) | 11057 | 6184 | `input_references`、`upstream_media` 解析输入。`video_plan` 在沙箱和实际请求之间复用模型选择结果。`derived_outputs`、`audio_subtitles`、`voice_backfill` 在同一事务中准备派生数据 |
| [session_runner.py](../backend/app/orchestration/session_runner.py) | 6507 | 4471 | `session_context` 整理对话，`generation_review` 构建唤醒时的审片内容，`session_recovery` 判断重试，`session_completion` 核对租约并结束会话 |
| [useCanvasStore.ts](../frontend/src/store/useCanvasStore.ts) | 6790 | 1678 | `canvasState` 定义接口。`canvas*Actions` 使用入口传入的读写、队列和历史操作。`canvasSession` 管理缓存，`canvasDerived` 维护派生数据 |
| [useRuntimeStore.ts](../frontend/src/store/useRuntimeStore.ts) | 4892 | 1154 | `runtimeSnapshot` 恢复快照，`runtimeSelectors` 合并状态，`runtime*Actions` 处理消息、流、审批和编辑草稿 |
| [SettingsModal.tsx](../frontend/src/components/settings/SettingsModal.tsx) | 4842 | 383 | 外层负责弹窗、切换和保存，各个 `*Section` 维护自己的表单 |
| [音频、视频、图像节点](../frontend/src/components/canvas/nodes) | 5338 / 4552 / 1933 | 4569 / 4264 / 1833 | `shared/useMediaNodeActions`、`shared/MediaComposerToolbar`、`lib/mediaNodeRules` 统一交互、权限展示和版本计算。专用参数分别放在各类节点的规则文件中 |

### 修改共享规则

- **媒体保存与生成**。在异步操作前用 `shared/mediaTarget` 记录会话、画布和节点。上传结束时合并节点的最新字段。提交生成前等待 `save` 成功，它通过 `rethrow` 传递保存错误，并复核编辑权限。节点由其他任务接管时，旧请求不能覆盖当前任务的状态。
- **音色列表**。`audioVoiceClones` 按会话隔离列表和请求。打开菜单或需要查找音色时刷新，列表更新本身不触发请求。
- **模型和计价**。调整收费相关开关时，先检查 [model_params.py](../backend/app/core/model_params.py)。估价与操作校验仅接受明确开启的参数，部分供应商仍兼容历史非空值。保留两者的差异。涉及报价时同步核对 [后端估价](../backend/app/core/pricing.py)、[前端展示估价](../frontend/src/config/models/pricing.ts) 和 [报价对照测试](../frontend/tests/pricing.test.js)。
- **账号和异步响应**。从 `authAccess` 按需读取当前会话。收到响应后校验用户或会话代次，涉及画布时再确认画布和节点仍有效。切回同一账号也应丢弃退出前的响应。连接器的刷新请求还要比较请求序号。
- **画布和连线**。视口尺寸、中心点、时间戳由 [canvas_values.py](../backend/app/core/canvas_values.py) 规范化。连线元数据通过 [edgeMetadata.ts](../frontend/src/lib/edgeMetadata.ts) 创建副本，保留本地创建时间，避免回传服务器字段。
- **错误处理**。供应商原始错误和已翻译的错误分别测试。普通输入敏感提示不能直接判定为真人肖像拒审。新增错误类型时检查重试、提示和恢复逻辑是否需要同时调整。

### 自动检查与回退

在仓库根目录执行下列命令可以快速检查结构。完整回归还需执行 [稳定性回归指南](STABILITY.md) 中的数据库、构建和浏览器步骤。

```bash
(cd backend && uv run --frozen python -m scripts.lumen_architecture)
(cd frontend && npm test -- architecture.test.ts)
```

- [后端脚本](../backend/scripts/lumen_architecture.py) 扫描前后端文件规模和整个后端应用的顶层静态导入环。新文件默认上限为 3000 行，已有大文件和已缩小的关键入口有单独上限。保留画布操作与编排入口的依赖约束及分派函数的事务检查。服务、存储、Agent、编排与 Worker 禁止反向导入 API，包括函数内导入。权限服务由调用者控制事务，模型目录与意图线索仅依赖标准库。
- [前端检查](../frontend/tests/architecture.test.ts) 递归解析源码目录下的导入和再导出，包括别名与目录入口。Store 禁止依赖视图，画布事件、模型与音视频规则模块还检查对状态库、组件和图标库的间接依赖。显式纯类型依赖不参与运行时检查，字面量动态导入检查方向但不参与静态环判定。间接调用和事务顺序仍需行为测试。
- 新增操作在 [操作目录](../backend/app/agents/ops/ops_catalog.py) 和分派入口同步登记。先验证同批创建与连线，再模拟中途失败并用相同引用重试。检查提交后的消息、别名和跨会话状态。
- 本轮没有新增表、迁移、依赖或环境变量。回退时将对应入口、依赖模块、测试与构建产物按版本一起恢复，避免只替换入口。发布后核对运行中的 API 和 worker 版本，检查任务的恢复与去重。

生成入口上限为 1250 行。架构检查禁止生成子模块自行提交、回滚、发布完成事件或确认同步。新增供应商调用时，先补充取消、超时、恢复和用量断言。会话入口继续负责流式循环与挂起。音视频节点的专用参数表单仍然较大，可在对应模型规则变更时继续拆分。
