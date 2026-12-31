import { useCopy } from '@/lib/localeText';
import { labelFor } from '@/lib/collaborationLabels';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { AgentCostState } from '@/types/canvas';
import { formatCostCny } from './chatHelpers';

interface ApprovalBudgetProps {
  runId: string;
  selected: number;
  skipped?: number;
  incomplete?: boolean;
}

// Match RunCostTracker.can_spend. Pending approval items are not in reservedCny.
// Missing prices can only increase the known subtotal. The server re-quotes on submit.
export function approvalBalance(cost: AgentCostState | undefined, selected: number) {
  const budget = cost?.budgetCny ?? 0;
  const spent = cost?.spentCny ?? 0;
  const reserved = cost?.reservedCny ?? 0;
  const committed = Math.round((spent + reserved) * 1e6);
  const remaining = (Math.round(budget * 1e6) - committed - Math.round(selected * 1e6)) / 1e6;
  return { spent, budget, reserved, balance: remaining, over: budget > 0 && remaining < -1e-6 };
}

export function focusApprovalSelection(button: HTMLButtonElement) {
  const task = button.closest('.lm-approval')
    ?.querySelector<HTMLButtonElement>('[role="checkbox"][aria-checked="true"]:not(:disabled)');
  task?.focus({ preventScroll: true });
  task?.scrollIntoView?.({ block: 'nearest' });
}

export function ApprovalBudget({ runId, selected, skipped = 0, incomplete = false }: ApprovalBudgetProps) {
  const copy = useCopy();
  const cost = useRuntimeStore((state) => state.runCostByRunId[runId]);
  if (!cost && !skipped && !incomplete) return null;
  const { budget, spent, reserved, balance, over } = approvalBalance(cost, selected);
  const pending = cost?.costBasis === 'pending';
  const unpriced = cost?.hasUnpriced || cost?.costBasis === 'unpriced';
  // Unknown charges can increase an overrun. They cannot establish a remaining balance.
  const unsettled = unpriced || pending;
  const spendLabel = spent > 0 && spent < 0.01
    ? copy('少于 ¥0.01', '少於 ¥0.01', 'Less than ¥0.01')
    : !spent && unsettled ? copy('待核算', '待核算', 'Pending') : '¥' + formatCostCny(spent);

  return (
    <div className="mt-3 space-y-1.5 text-caption text-fg-muted tabular-nums">
      <div aria-live="polite" aria-atomic="true" className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        {(!incomplete || selected > 0) && (
          <span className="text-label font-semibold text-fg">
            {incomplete ? copy('已估价部分', '已估價部分', 'Priced tasks')
              : copy('本次所选预计', '本次所選預計', 'Selected estimate')} <strong className="inline-block text-heading font-semibold">¥{formatCostCny(selected)}</strong>
          </span>
        )}
        {incomplete && <span className="font-medium text-warn">{copy('所选费用待核对', '所選費用待核對', 'Selected cost to be confirmed')}</span>}
        {budget > 0 && (over ? (
          <span className="font-medium text-warn">
            {copy(`所选预计超出 ¥${formatCostCny(-balance)}，请减少勾选`,
              `預計超出 ¥${formatCostCny(-balance)}，請減少勾選`,
              `Over budget by ¥${formatCostCny(-balance)}. Select fewer tasks.`)}
          </span>
        ) : !incomplete && !unsettled && (
          <span>{copy('所选执行后预计剩余', '執行後預計剩餘', 'Estimated balance')} ¥{formatCostCny(Math.max(0, balance))}</span>
        ))}
        {unpriced
          ? <span className="text-warn">{labelFor("另有未定价调用")}</span>
          : pending && <span>{copy('本轮费用待核算', '本輪費用待核算', 'Run cost pending')}</span>}
      </div>
      {(cost || skipped > 0) && (
        <details key={runId}>
          <summary className="w-fit cursor-pointer rounded-md py-1 font-medium text-accent">
            {copy('费用明细', '費用明細', 'Cost details')}
          </summary>
          <div className="flex flex-wrap gap-x-3 gap-y-1 py-1">
            {budget > 0 && <span>{labelFor("本轮预算 ¥")}{formatCostCny(budget)}</span>}
            {cost && <span title={!spent && unsettled ? undefined : `¥${spent.toFixed(6)}`}>{copy('本轮已用', '本輪已用', 'Run spend')} {spendLabel}</span>}
            {reserved > 0 && <span>{labelFor("其他预留 ¥")}{formatCostCny(reserved)}</span>}
            {skipped > 0 && <span>{copy('跳过项估价（未计入）', '略過項估價（未計入）', 'Skipped estimate (excluded)')} ¥{formatCostCny(skipped)}</span>}
          </div>
        </details>
      )}
    </div>
  );
}
