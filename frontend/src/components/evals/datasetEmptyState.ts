export function datasetEmptyState(activeCount: number, suite: string, source: string, query: string) {
  const search = query.trim();
  const filtered = !!(suite || source || search);
  const fromAudit = suite === 'prod_regression' || source === 'prod_audit';
  return {
    title: filtered ? '没有匹配的评测用例' : '尚无可用的评测用例',
    description: fromAudit && !search
      ? '可从用量审计的 Agent 调用详情导入'
      : !activeCount && !filtered ? '同步 Git YAML 可导入基线用例' : undefined,
    reset: filtered ? `清除筛选 · ${activeCount} 条未归档` : '',
  };
}
