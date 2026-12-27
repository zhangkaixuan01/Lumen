# Lumen 更新日志

[项目首页](../README.md) · [创作者指南](USER_GUIDE.md) · [升级与回退](STABILITY.md#升级顺序)

按提交日期倒序记录影响创作、协作和部署的变化。同一天有多轮改动时，按轮次区分。点击提交号可查看对应代码。

## 2026-12-27 · Agent 与画布创作回归

- 清理草稿时只预选空白且无关联的节点，确认前再次检查内容、编辑状态和引用。混合上传按卡片尺寸留出间距。窄窗口可以通过更多操作打开折叠的工具。
- 配音确认卡显示朗读原文或生成提示词。Agent 会检查缺失台词和误用标题的情况，切换模型时清除不兼容的旧音色。MiniMax Speech 单次朗读内容超过 10000 字符时会提示拆分，避免只生成前半段。
- 生成结果分别列出成功、失败、跳过和取消。刷新后按服务端时间恢复进度，媒体就绪后可以先预览。限定本画布记忆的独立问答减少了无关的工作区检索。
- 调整图片、语音和视频的费用预估，区分预留额度、预估和按用量核算的费用。用量延迟到达时更新对应运行的金额。
- 字幕提取兼容连续逐字时间码，异常时间轴不会写入新字幕。时间线分割、撤销和重做保留播放位置，导出检查区分源片和成片的规格。

**升级提示**　沿用 `0015_detach_receipts`。同步更新 API、Worker 和前端，按锁文件安装依赖以支持通过 SOCKS 代理连接语音识别服务。已有字幕和节点位置不会被批量改写。

## 2026-12-27 · 全模块回归与 Agent 协作修复

- 运行取消、完成或被其他执行器接管后，旧 Agent 工具会停止写入画布、生成任务和记忆。耗时准备完成后，提交前再次核对运行状态和执行权。
- 撤销 Agent 操作时保留手动改接的连线及其依赖节点，跳过已经被占用的首尾帧。拒绝审批、取消任务或生成入队失败时，保留已被用户修改的自动连线。
- 分享开关和画布设置并发保存时保留各自的改动。切换画布后，迟到的分享响应不会改变当前画布的分享状态。
- 团队与通知列表忽略过期响应。已读写入失败时保留原状态并重新核对未读数。保存设置期间暂停编辑，成功后显示服务器确认的资料，失败后保留输入以便重试。

**升级提示**　沿用 `0015_detach_receipts`，无需新增迁移。请同步更新 API、Worker 和前端。旧运行缺少连线快照，撤销时只能依据已有时间记录辅助判断后续修改。

## 2026-12-27 · 跨阶段回归修复

- 删除节点再撤销后，原手动生成请求在保留期内不会重复入队。创建、重接或恢复首尾帧时会检查冲突。交换首尾帧、撤销和重做分别用一次请求保存两条连线和对应参数。
- 保存与重连同步重叠时，等待相关写入结束后补读画布，避免遗漏连线或用旧快照覆盖草稿。
- 协作者权限被撤销时，保留已经完成的运行、任务结果与费用。
- 手动生成发送前检查上游标题、正文、摘要和有效媒体描述。重试后，旧任务的迟到通知不会覆盖新任务的结果。

**升级提示**　需要迁移到 `0015_detach_receipts`。先排空任务并备份，升级后同步更新 Worker、API 和前端。降回 0014 会丢失已删除节点的去重记录。详见[升级顺序](STABILITY.md#升级顺序)。

## 2026-12-27 · 8E 权限与模型规则

- 画布列表和详情使用一致的编辑权限判定。画布转移、撤权或长时间等待后，画布和文件夹加锁写入、手动作业复核会重新读取当前权限，保留同一会话中待保存的编辑。
- 取消标记、撤权通知和检查点清理等操作在数据库提交成功后执行。局部回滚保留外层已登记的操作。
- 修正部分图片张数、语音文本、音轨分离和视频参数的展示估价，统一小数舍入规则。后端费率与费用审批规则保持不变。
- 无需数据库迁移或新增配置。维护说明见 [8E 权限、事务与模型规则](ARCHITECTURE.md#8e-权限事务与模型规则)。

## 2026-12-26 · 8D 画布事件与媒体编辑

- 修复断线重连、切换画布或重新登录后，旧快照和延迟事件可能覆盖新进度、恢复已删除节点或混入其他任务回复的问题。其他成员的权限变更不再干扰当前用户的只读状态。
- 修复短回复可能丢失已接收片段，以及重复生成结果干扰新任务的问题。保留正在编辑或等待保存的提示词。取消后仍可接收已经付费并完成的结果。
- 交换视频首尾帧时一起保存连线和帧地址，支持一次撤销。Agent 面板延迟加载时保留画布控件的键盘焦点，避免撤销快捷键失效。协作者断开连线并替换帧地址时保留新地址。切换模型时清理不适用的参数，音频切换保留兼容的参考素材和派生关系。
- 样片升清前再次确认来源版本，保存失败、其他任务接管或样片变化时停止提交。重试原升清任务时重新核对样片，避免误发新的生成请求。升清失败后保留用户后续修改，上传新视频时保留历史版本并清除旧升清任务号。
- 无需数据库迁移。维护说明见 [8D 画布事件与媒体编辑](ARCHITECTURE.md#8d-画布事件与媒体编辑)。

## 2026-12-26 · 8C 会话与批处理

- 修复会话被其他进程接管后仍可能报告成功或唤醒下一轮的问题。回复保存失败时，对应的等待或完成状态一起回滚。
- 高费用任务、依赖任务和审批状态一起保存。后台领取任务前再次核对审批结果，避免提前执行或重复要求确认。等待期间收到新指令时，重新检查当前批次，避免用过期审批卡覆盖新安排。
- 流式用量短暂缺少字段时，恢复上报后只累计新增部分。保留原有计价规则。
- 修复同一批操作中多个别名指向旧素材的问题。批处理失败时恢复原来的别名，渲染取消时清理已记录的上传对象。撤销时跳过已被其他会话或手动生成任务占用的节点，保留任务回执和运行锁。
- 本轮无需数据库迁移。维护说明见 [8C 会话与批处理](ARCHITECTURE.md#8c-会话与批处理)。

## 2026-12-26 · 8B 节点生成稳定性

- 生成请求发出前再次检查取消状态与输入变化，防止等待审计写入期间已失效的任务继续调用模型。声音注册结果不明时停止自动重试。
- 生成期间可以继续编辑下一次提示词。切换音色、修改角色卡声音或解除配音视频关联后，旧结果不会覆盖这些改动。已有视频正忙、被锁定或来源不匹配时，配音结果另存到新节点。
- 准备配置和保存结果时均检查节点租约。任务取消后，旧 Worker 退出时不会把新排队的节点改回空闲。
- 已保存的结果遇到通知失败时仍可重新同步。拆分文本、图片、视频、音频和沙箱生成流程，保留现有接口，无需新增数据库迁移。维护说明见 [8B 节点生成与事务](ARCHITECTURE.md#8b-节点生成与事务)。

## 2026-12-26 · 8A 共享规则与会话缓存

- 修复风格卡更新后旧请求覆盖新列表、菜单加载状态异常的问题。刷新期间不再显示已失效的选项。退出或切换账号时清除上次会话缓存的标题和画幅，首页同步清除旧账号已选的风格卡。
- 整理音频编辑与生成参数、连线规则和团队查询，保留现有接口。本次无需数据库迁移。维护说明见 [8A 共享规则与会话缓存](ARCHITECTURE.md#8a-共享规则与会话缓存)。

## 2026-12-26 · 画布与生成稳定性

**升级提示**　当天新增 `0013_canvas_recovery` 和 `0014_direct_jobs` 两次数据库迁移。先暂停提交、排空任务、停止旧 Worker 并备份数据库和媒体。迁移后使用同一版本的 Worker、API 和前端，刷新旧页面。降回 0013 会删除手动生成记录。详细步骤见[稳定性指南](STABILITY.md#升级顺序)。

| 轮次 | 变化 | 提交 |
| --- | --- | --- |
| 第七轮 | 手动生成按请求编号去重，取消和超时后拦截迟到结果。分组按本次上游结果决定是否继续。全屏文本保存失败会保留草稿，音视频上传乱序完成时优先保留新选择。 | [`2e254fc`](https://github.com/zhangkaixuan01/Lumen/commit/2e254fcc63f3809dd31a2331b14bd2e6facde05a) |
| 第六轮 | 提交生成前等待节点和引用保存完成。切换画布、关闭工坊或修改素材后，过期操作会停止写回。服务退出时主动关闭事件流。 | [`d36b00b`](https://github.com/zhangkaixuan01/Lumen/commit/d36b00be881370fa3b5524e9832888857e6ec289) |
| 第五轮 | 拆分画布批量操作、生成编排、会话与前端状态模块。异步编辑完成时重新检查所属画布和节点。 | [`e979827`](https://github.com/zhangkaixuan01/Lumen/commit/e97982774826e64d5c06c4ca3ffad2e008bb21b2) |
| 第四轮 | 修复评测计量、预算判定和中断恢复。供应商是否受理尚不明确时停止自动重发生成请求，已有结果的上传可单独重试。 | [`767dd7f`](https://github.com/zhangkaixuan01/Lumen/commit/767dd7f434754241d85b2000518f88bb0fa3038d) |
| 第三轮 | 大画布按可见范围挂载节点，自动排版按需加载。工作区改进分页、搜索、排序、跨页选择和断线重连。 | [`8ba3281`](https://github.com/zhangkaixuan01/Lumen/commit/8ba328183686b356bcb47874583e0ea73b931729) |
| 第二轮 | 加强多人编辑的冲突检查，多个 Worker 共享时间轴渲染与工程包导出的并发额度。补充备份恢复验证和运行监控。 | [`4d967a3`](https://github.com/zhangkaixuan01/Lumen/commit/4d967a3ad1568798196314f225ff86a34f7ca725) |
| 第一轮 | 保存协作修改时校验原值。为节点删除保留限时恢复记录，协作通知投递失败后可重新同步画布。中断的媒体任务可由后台回收。 | [`eebfb07`](https://github.com/zhangkaixuan01/Lumen/commit/eebfb070a2bdb0d4cbbc5b7ff06fc6bba59eb58c) |

**关于已提交的生成任务**　响应丢失时请先核对任务状态。供应商已经接收的请求仍可能执行并计费，再次点击生成可能产生新费用。详见[任务与草稿常见问题](USER_GUIDE.md#遇到问题)。

## 2026-12-23 · 首页创作入口

首页增加六类创作模板，可用 `Tab` 填入当前灵感示例，或键入 `#` 选择风格与体裁。同步补充创作者指南。[`d681a2c`](https://github.com/zhangkaixuan01/Lumen/commit/d681a2caa37ee0b9a5f14d569f4ed78ab39248eb)

## 2026-12-20 至 22 日 · 画布基调与模型选择

- 在画布中编辑画幅、风格、运镜及声音基调。支持从参考图萃取个人或团队风格卡，组合风格与媒介体裁。[`f42b7c4`](https://github.com/zhangkaixuan01/Lumen/commit/f42b7c4d6c579032cfc0f656e1512f8e7f0219af) [`869fd47`](https://github.com/zhangkaixuan01/Lumen/commit/869fd47ddf1ac249ba27b2cb8179acd619737582)
- 图像工坊增加智能扩图，调整局部编辑蒙版的处理。修复对话插话、流式输出和个人模型密钥选择问题。[`869fd47`](https://github.com/zhangkaixuan01/Lumen/commit/869fd47ddf1ac249ba27b2cb8179acd619737582) [`b1c76ca`](https://github.com/zhangkaixuan01/Lumen/commit/b1c76ca3db459452825a0c8af46db2d567745b33)
- 扩展图像、视频和音频模型选择，调整 DeepSeek 与 Doubao Seed 的任务路由。[`d815d30`](https://github.com/zhangkaixuan01/Lumen/commit/d815d30298d76360141f0b1f252ae8b165c5ecc0)

## 2026-12-14 至 18 日 · 声音、字幕与外部工具

- 支持用参考音频复刻音色，改进逐字配音、角色音色隔离、重点字幕和视频截帧。[`d5856ac`](https://github.com/zhangkaixuan01/Lumen/commit/d5856ac25f18a3909f48ce6ff4bae2fd925bda0c) [`5236eca`](https://github.com/zhangkaixuan01/Lumen/commit/5236eca7edc50fa4c4ec1e68eae237624685b604)
- 音频剪辑支持变速、变调和拼接。节点可查看更完整的错误信息。[`f610c6d`](https://github.com/zhangkaixuan01/Lumen/commit/f610c6d085362dfea17e8bd7f0efda62095f0d89)
- 增加个人远程 HTTP MCP 连接器和写入确认，改进画布自动布局、审批卡与任务面板。[`ce7fd69`](https://github.com/zhangkaixuan01/Lumen/commit/ce7fd6902962b71149a28f2b3379cff37a1dc9d0) [`f42302a`](https://github.com/zhangkaixuan01/Lumen/commit/f42302acc3ae6422c2f5590d6eb2ed96c0a40b37)
- 精简重复界面文字，统一下拉选项和帮助提示。[`6ad7aa8`](https://github.com/zhangkaixuan01/Lumen/commit/6ad7aa8df3cd14ed703cc837a581edc16f247f13)

## 2026-12-13 · 多轨分镜剪辑台

- 加入视频、人声、音效、配乐及字幕轨。支持 FFmpeg 渲染、素材定位和 FCPXML / SRT 交付。[`1efc0b3`](https://github.com/zhangkaixuan01/Lumen/commit/1efc0b396b84dc63722fc938a1efdb6c895b763f)
- 默认启用生成前确认。支持将画布批注交给 Agent 处理，停止后续任务时可等待已发出的生成结果。[`6ed0677`](https://github.com/zhangkaixuan01/Lumen/commit/6ed067789716d5efeaf93f1932e65d505e1322a3)
- 优化画布加载和 Agent 执行，加入提示词历史，改进异常界面恢复。[`1b40fd2`](https://github.com/zhangkaixuan01/Lumen/commit/1b40fd228c9e922bc09ca75f8c35a35eb9847da7) [`d1037a2`](https://github.com/zhangkaixuan01/Lumen/commit/d1037a2a0babcde51755938a0fb88a242cec6dc2)

## 2026-12-12 · 用量、评测与存储

- 增加个人、团队和全站用量视图，支持修改密码和首次管理员初始化。[`a4ff5af`](https://github.com/zhangkaixuan01/Lumen/commit/a4ff5af30ebccf700afe53b1f9dee7fb9a135944)
- 增加 Agent 评测与规则版本管理，可用回归用例比较不同配置。[`9a5e34c`](https://github.com/zhangkaixuan01/Lumen/commit/9a5e34cebf59b96843ef29517d1fae952eed33e4)
- 支持向火山 TOS 直传素材，并兼容读取历史本地媒体。修复聊天回看时的滚动跳转。[`fe28162`](https://github.com/zhangkaixuan01/Lumen/commit/fe281628f1eb135e83b828d41f5427f76466e0ba) [`0d3b4d4`](https://github.com/zhangkaixuan01/Lumen/commit/0d3b4d48be2cbc9f8c1feda16697591dfd313b6a) [`558080a`](https://github.com/zhangkaixuan01/Lumen/commit/558080aa61cbd16acd323d790364cd435fbe7f08)

## 2026-12-06 至 11 日 · 素材组织与镜头拆解

- 支持拖动节点端口建立连线、拆解视频镜头、选择审批模型，改进 Agent 对画布布局和素材的理解。[`8c6b7a8`](https://github.com/zhangkaixuan01/Lumen/commit/8c6b7a8cc97b9828f235e24a5c8db36bee3982a5) [`04e3de8`](https://github.com/zhangkaixuan01/Lumen/commit/04e3de898f614785583ead7dc8dbff3a2c9e0011) [`8806699`](https://github.com/zhangkaixuan01/Lumen/commit/8806699dc2c5c080cb5acbaf40783bdeffbda785)
- 改进工作区加载、头像裁剪和大图缩放。素材库支持批量删除，Agent 可协助管理素材、角色与模板。[`ac87065`](https://github.com/zhangkaixuan01/Lumen/commit/ac8706578209e7d99c042cbb70cb8680859787ae) [`c05f961`](https://github.com/zhangkaixuan01/Lumen/commit/c05f9614c2cb6b3f4d9997e7b1d85c1a56a5a020) [`e50c1c8`](https://github.com/zhangkaixuan01/Lumen/commit/e50c1c868f7eaa7d0838c4889e0791571db0d915)
- 扩展 HappyWan、Seed Audio 和 Seedance 支持，修复角色别名绑定和模板标签问题。[`27cafa5`](https://github.com/zhangkaixuan01/Lumen/commit/27cafa5b7345170106b6721e425c622cbca79559) [`9854cc1`](https://github.com/zhangkaixuan01/Lumen/commit/9854cc16d010e5897799942445e36f6ecda07714)

## 2026-12-04 · 首次提交

Lumen 多模态创作画布首次入库，随后加入英文项目说明。[`bed0309`](https://github.com/zhangkaixuan01/Lumen/commit/bed03094e6b4ae6e49babb7dff0476d219ff7ad3) [`f8f02a6`](https://github.com/zhangkaixuan01/Lumen/commit/f8f02a623952e99ea3615889eb16095dcd728aa3)
