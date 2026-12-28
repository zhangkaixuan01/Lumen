import { useCopy } from '@/lib/localeText';
import { labelFor } from '@/lib/collaborationLabels';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { formatCostCny } from './chatHelpers';

export function ApprovalBudget({ runId, selected }: { runId: string; selected: number }) {
  const copy = useCopy();
  const cost = useRuntimeStore((state) => state.runCostByRunId[runId]);
  if (!cost?.budgetCny || cost.budgetCny <= 0) return null;
  const reserved = cost.reservedCny ?? 0;
  const balance = cost.budgetCny - cost.spentCny - reserved - selected;
  const over = balance < -1e-6;
  return (
    <div
      className="mt-2 flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[11px] text-fg-muted tabular-nums"
      aria-live="polite"
    >
      <span>{labelFor("本轮预算 ¥")}{formatCostCny(cost.budgetCny)}</span>
      <span>{labelFor("已用 ¥")}{formatCostCny(cost.spentCny)}</span>
      <span>{labelFor("其他预留 ¥")}{formatCostCny(reserved)}</span>
      <span className={over ? 'font-medium text-warn' : 'font-medium text-fg'}>
        {over
          ? copy(`所选预计超出 ¥${formatCostCny(-balance)}，请减少勾选`,
            `預計超出 ¥${formatCostCny(-balance)}，請減少勾選`,
            `Over budget by ¥${formatCostCny(-balance)}. Select fewer tasks.`)
          : `${copy("所选执行后预计剩余","執行後預計剩餘","Estimated balance")} ¥${formatCostCny(Math.max(0, balance))}`}
      </span>
      {cost.hasUnpriced && <span>{labelFor("另有未定价调用")}</span>}
    </div>
  );
}
