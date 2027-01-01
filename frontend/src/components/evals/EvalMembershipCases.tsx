import { useState } from 'react';
import { ArrowUpRight } from 'lucide-react';
import type { EvalRunComparisonResponse } from '@/api/adminEvals';
import { EvalCompareDrawer } from './EvalCompareDrawer';
import { useCopy } from '@/lib/localeText';
import { evalText } from './evalRunLabels';

type CaseOwner = { runId: string; runLabel: string; side: string; caseKey: string };

export function EvalMembershipCases({ comparison }: {
  comparison: Pick<EvalRunComparisonResponse,
    'added_cases' | 'removed_cases' | 'baseline_run_id' | 'candidate_run_id' | 'baseline_run' | 'candidate_run'
  >;
}) {
  const [selected, setSelected] = useState<CaseOwner | null>(null);
  const copy = useCopy();
  const groups = [
    {
      keys: comparison.added_cases ?? [],
      runId: comparison.candidate_run_id,
      label: comparison.candidate_run?.name,
      title: copy('对比版新增用例', '對比版新增案例', 'Added cases'),
      empty: copy('无新增', '無新增', 'No additions'),
      side: evalText('对比 Run B'),
    },
    {
      keys: comparison.removed_cases ?? [],
      runId: comparison.baseline_run_id,
      label: comparison.baseline_run?.name,
      title: copy('基准版独有 / 已移除用例', '基準版獨有 / 已移除案例', 'Removed cases'),
      empty: copy('无移除', '無移除', 'No removals'),
      side: evalText('基准 Run A'),
    },
  ];

  return (
    <div className="grid grid-cols-1 gap-4 p-5 md:grid-cols-2">
      {groups.map(({ keys, runId, label, title, empty, side }) => (
        <div key={side} className="rounded-[12px] border border-line bg-control/35 p-4">
          <div className={`mb-2 text-[12.5px] font-semibold ${keys === comparison.added_cases ? 'text-ok' : 'text-fg-muted'}`}>
            {title} ({keys.length})
          </div>
          {keys.length === 0 ? (
            <div className="text-[12px] text-fg-faint">{empty}</div>
          ) : (
            <div className="space-y-1.5">
              {keys.map((caseKey) => (
                <button
                  key={caseKey}
                  type="button"
                  disabled={!runId}
                  onClick={() => runId && setSelected({ runId, side, caseKey, runLabel: label || runId })}
                  className="flex w-full cursor-pointer items-center justify-between rounded-[8px] border border-line bg-panel px-3 py-2 text-left font-mono text-[12px] text-fg hover:border-line-strong"
                >
                  <span>{caseKey}</span>
                  <ArrowUpRight className="h-3.5 w-3.5 text-fg-faint" />
                </button>
              ))}
            </div>
          )}
        </div>
      ))}
      {/* A one-sided case uses the single-run review contract, including baseline-only cases. */}
      {selected && (
        <EvalCompareDrawer
          key={JSON.stringify([selected.runId, selected.caseKey])}
          open
          caseKey={selected.caseKey}
          baselineRunId={null}
          baselineRunLabel=""
          candidateRunId={selected.runId}
          candidateRunLabel={selected.runLabel}
          singleRunLabel={selected.side}
          onClose={() => setSelected(null)}
        />
      )}
    </div>
  );
}
