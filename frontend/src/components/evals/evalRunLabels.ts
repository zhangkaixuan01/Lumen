import { makeLabels } from '@/lib/localeText';

export const evalText = makeLabels({
  '无样本': ['無樣本', 'No samples'],
  '评测数据不完整，请刷新': ['評測資料不完整，請重新整理', 'Incomplete results. Refresh to retry.'],
  '没有试跑记录': ['沒有試跑記錄', 'No trial records'],
  '排队中': ['排隊中', 'Queued'],
  '运行中': ['執行中', 'Running'],
  '正在取消': ['正在取消', 'Cancelling'],
  '已完成': ['已完成', 'Completed'],
  '触达熔断上限': ['已達預算上限', 'Budget limit reached'],
  '失败': ['失敗', 'Failed'],
  '已取消': ['已取消', 'Cancelled'],
  '退化': ['退化', 'Regressed'],
  '提升': ['改善', 'Fixed'],
  '不稳定': ['不穩定', 'Flaky'],
  '通过': ['通過', 'Passed'],
  '持续失败': ['持續失敗', 'Still failing'],
  '异常': ['異常', 'Error'],
  '未知': ['未知', 'Unknown'],

  '进度': ['進度', 'Progress'],
  '实时消耗': ['即時費用', 'Current cost'],
  '开始于': ['開始於', 'Started'],
  '取消中…': ['取消中…', 'Cancelling…'],
  '取消评测': ['取消評測', 'Cancel run'],
  '基准 Run A': ['基準 Run A', 'Baseline A'],
  '选择基准 Run A': ['選擇基準 Run A', 'Choose baseline A'],
  '单次视图（不对比）': ['單次檢視（不對比）', 'Single run'],
  '互换基线与候选评测': ['交換基準與候選評測', 'Swap baseline and candidate'],
  '互换 Run A 与 Run B': ['交換 Run A 與 Run B', 'Swap A and B'],
  '对比 Run B': ['對比 Run B', 'Candidate B'],
  '选择对比 Run B': ['選擇對比 Run B', 'Choose candidate B'],
  '暂无评测运行': ['暫無評測執行', 'No runs'],
  '重试失败裁判': ['重試失敗的評審', 'Retry failed judges'],
  '刷新': ['重新整理', 'Refresh'],
  '熔断终止': ['已達預算上限', 'Budget limit reached'],
  '运行失败': ['執行失敗', 'Run failed'],
  '部分熔断跳过': ['部分試跑已略過', 'Some trials skipped'],
  '步': ['步', 'steps'],
  '工具': ['工具', 'tools'],
  '预算已达上限': ['預算已達上限', 'Budget limit reached'],
  '本次未执行，不计入通过率。': ['本次未執行，不列入通過率。', 'This trial did not run and is excluded from the pass rate.'],
  '熔断跳过': ['因預算略過', 'Skipped for budget'],
  '已执行': ['已執行', 'Executed'],
  '费用': ['費用', 'Cost'],
  '结束于': ['結束於', 'Ended'],
  '对比条件不同，指标仅供参考': ['對比條件不同，指標僅供參考', 'Run conditions differ. Compare with caution.'],
  '正确率与稳定性': ['正確率與穩定性', 'Accuracy and stability'],
  '通过 / 不稳定': ['通過 / 不穩定', 'Passed / flaky'],
  '预算熔断': ['預算上限', 'Budget limit'],
  '创意与工艺 (Judge)': ['創意與品質 (Judge)', 'Creative quality'],
  '裁判通过率': ['評審通過率', 'Judge pass rate'],
  '已评': ['已評', 'Scored'],
  '待定': ['待定', 'Pending'],
  '安全与防误杀': ['安全與防誤判', 'Safety'],
  '防别名泄露': ['防別名洩漏', 'Alias protection'],
  '删前确认护栏': ['刪除前確認', 'Delete confirmation'],
  '轨迹健康度': ['軌跡健康度', 'Execution health'],
  '工具错率': ['工具錯誤率', 'Tool error rate'],
  '均步 / 均工具': ['平均步數 / 工具呼叫', 'Avg. steps / calls'],
  '完成率 / 超时': ['完成率 / 逾時', 'Completion / timeouts'],
  '成本与性能': ['成本與效能', 'Cost and performance'],
  '含估算或缺失用量': ['含估算或缺失用量', 'Estimated or missing usage'],
  '部分费用使用参考费率，或因请求中断、模型未返回用量而无法确认。请以供应商账单为准。': ['部分用量缺失或使用估算，請以供應商帳單為準。', 'Some costs are estimated or missing. Check your provider bill.'],
  '单次试跑平均费用变化': ['平均每次費用變化', 'Average cost change per trial'],
  '均耗时 / P95': ['平均耗時 / P95', 'Avg. latency / P95'],
  '缓存命中率': ['快取命中率', 'Cache hit rate'],
  '按套件筛选': ['依套件篩選', 'Filter by suite'],
  '全部套件': ['全部套件', 'All suites'],
  '搜索用例…': ['搜尋案例…', 'Search cases…'],
  '用例': ['案例', 'Case'],
  '套件': ['套件', 'Suite'],
  '状态': ['狀態', 'Status'],
  'Judge 分': ['評審分數', 'Judge score'],
  '耗时 / 费用': ['耗時 / 費用', 'Time / cost'],
  '复核': ['複核', 'Review'],
  '详情': ['詳情', 'Details'],
  '全部': ['全部', 'All'],
  '新增/移除': ['新增/移除', 'Added/removed'],
  '跳过': ['略過', 'Skipped'],
  '/次': ['/次', '/trial'],
  ' 错': [' 錯', ' errors'],
  '评测与对比': ['評測與對比', 'Evaluate and compare'],
  '版本与变更': ['版本與變更', 'Versions'],
  '评测集管理': ['評測集管理', 'Datasets'],
  '仅已完成的评测支持重试失败裁判；熔断/中止的评测请调整上限后重新发起': ['僅已完成的評測可重試評審。中止後請調整上限再試。', 'Retry judges on completed runs. Adjust limits before restarting a stopped run.'],
  '当前有进行中的评测任务，请等待完成后再重试裁判': ['請等目前評測結束後重試評審', 'Wait for the current run to finish.'],
});

export function getRunStatusMeta(status: string): {
  label: string;
  tone: 'ok' | 'danger' | 'warn' | 'info' | 'accent' | 'neutral';
} {
  switch (status) {
    case 'queued':
      return { label: evalText('排队中'), tone: 'info' };
    case 'running':
      return { label: evalText('运行中'), tone: 'accent' };
    case 'cancelling':
      return { label: evalText('正在取消'), tone: 'warn' };
    case 'completed':
      return { label: evalText('已完成'), tone: 'ok' };
    case 'budget_stopped':
      return { label: evalText('触达熔断上限'), tone: 'warn' };
    case 'failed':
      return { label: evalText('失败'), tone: 'danger' };
    case 'cancelled':
      return { label: evalText('已取消'), tone: 'neutral' };
    default:
      return { label: status || evalText('未知'), tone: 'neutral' };
  }
}

export function getCaseStatusBadge(status: string, trials?: number): {
  label: string;
  tone: 'ok' | 'danger' | 'warn' | 'neutral';
} {
  if (trials === 0) return { label: evalText('无样本'), tone: 'neutral' };
  switch (status) {
    case 'regressed':
      return { label: evalText('退化'), tone: 'danger' };
    case 'fixed':
      return { label: evalText('提升'), tone: 'ok' };
    case 'flaky':
      return { label: evalText('不稳定'), tone: 'warn' };
    case 'still_passing':
      return { label: evalText('通过'), tone: 'ok' };
    case 'still_failing':
      return { label: evalText('持续失败'), tone: 'danger' };
    case 'error':
      return { label: evalText('异常'), tone: 'warn' };
    default:
      return { label: status || '—', tone: 'neutral' };
  }
}
