export function datasetEmptyState(activeCount: number, suite: string, source: string, query: string) {
  const search = query.trim();
  const filtered = !!(suite || source || search);
  const fromAudit = suite === 'prod_regression' || source === 'prod_audit';
  return {
    title: filtered ? '没有匹配的评测用例' : '尚无可用的评测用例',
    description: search
      ? '试试其他用例名称，或清除筛选。'
      : fromAudit
        ? '可从用量审计的 Agent 调用详情创建回归用例，或手动新建。'
        : activeCount
          ? '当前筛选没有匹配结果。'
          : '同步 Git YAML 导入基线，或手动新建用例。',
    reset: filtered ? `清除筛选 · ${activeCount} 条未归档` : '',
  };
}
