import { useCopy } from '@/lib/localeText';
import { labelFor } from '@/lib/collaborationLabels';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { formatCostCny } from './chatHelpers';

export function ApprovalBudget({ runId, selected, skipped = 0 }: { runId: string; selected: number; skipped?: number }) {
  const copy = useCopy();
  const cost = useRuntimeStore((state) => state.runCostByRunId[runId]);
  if (!cost && !skipped) return null;
  const budget = cost?.budgetCny ?? 0;
  const spent = cost?.spentCny ?? 0;
  const reserved = cost?.reservedCny ?? 0;
  const balance = budget - spent - reserved - selected;
  const over = balance < -1e-6;
  return (
    <div
      className="mt-2 flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[11px] text-fg-muted tabular-nums"
      aria-live="polite"
    >
      {budget > 0 && <span>{labelFor("本轮预算 ¥")}{formatCostCny(budget)}</span>}
      {cost && <span title={`¥${spent.toFixed(6)}`}>{copy('本轮已用','本輪已用','Run spend')} {spent > 0 && spent < 0.01
        ? copy('少于 ¥0.01','少於 ¥0.01','Less than ¥0.01')
        : !spent && (cost.hasUnpriced || cost.costBasis === 'pending') ? copy('待核算','待核算','Pending') : '¥' + formatCostCny(spent)}</span>}
      <span>{copy('本次所选预计','本次所選預計','Selected estimate')} ¥{formatCostCny(selected)}</span>
      {skipped > 0 && <span>{copy('跳过项估价（未计入）','略過項估價（未計入）','Skipped estimate (excluded)')} ¥{formatCostCny(skipped)}</span>}
      {reserved > 0 && <span>{labelFor("其他预留 ¥")}{formatCostCny(reserved)}</span>}
      {budget > 0 && <span className={over ? 'font-medium text-warn' : 'font-medium text-fg'}>
        {over
          ? copy(`所选预计超出 ¥${formatCostCny(-balance)}，请减少勾选`,
            `預計超出 ¥${formatCostCny(-balance)}，請減少勾選`,
            `Over budget by ¥${formatCostCny(-balance)}. Select fewer tasks.`)
          : `${copy("所选执行后预计剩余","執行後預計剩餘","Estimated balance")} ¥${formatCostCny(Math.max(0, balance))}`}
      </span>}
      {cost?.hasUnpriced && <span>{labelFor("另有未定价调用")}</span>}
    </div>
  );
}
