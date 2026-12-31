import { useState } from 'react';
import { Loader2, Undo2 } from 'lucide-react';
import { Button, Dialog } from '@/components/ui';
import { useCopy } from '@/lib/localeText';
import { currentVersion, duplicateLabel, nodeLabel } from '@/lib/nodeIdentity';
import { getCanvasEpoch } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getSessionGeneration } from '@/store/useNavigationStore';
import type { AgentChangesetSummary, LumenNode, RevertSummary } from '@/types/canvas';
import { buildChangesetSummaryParts, revertLabel } from './chatHelpers';

export function RevertNotice({ summary, nodesById }: { summary?: RevertSummary; nodesById: Map<string, LumenNode> }) {
  const copy = useCopy();
  if (!summary?.skipped) return <span>{revertLabel(summary)}</span>;
  return <details className="max-h-28 max-w-full overflow-y-auto break-words text-xs text-fg-muted">
    <summary className="cursor-pointer text-warn">{revertLabel(summary)}</summary>
    {summary.retained.map((r, i) => {
      const node = nodesById.get(r.node_id);
      const suffix = node?.data.title === r.title ? duplicateLabel(nodesById, r.node_id, copy) : '';
      return <p key={i}>{r.title || r.node_id}{suffix} · {r.reason}</p>;
    })}
    {summary.skipped > summary.retained.length && <p>另有 {summary.skipped - summary.retained.length} 项保留</p>}
  </details>;
}

function context(runId: string) {
  return [getSessionGeneration(), getCanvasEpoch(), useCanvasStore.getState().activeThreadId, runId].join('/');
}

export function RunUndoAction({ runId, summary, nodesById, busy, disabled, onRevertRun }: {
  runId: string;
  summary?: AgentChangesetSummary;
  nodesById: Map<string, LumenNode>;
  busy: boolean;
  disabled: boolean;
  onRevertRun: (id: string) => void;
}) {
  const copy = useCopy();
  const [preview, setPreview] = useState<string | null>(null);
  const ids = summary?.changed_node_ids ?? [];
  const only = ids.length === 1 && nodesById.get(ids[0]);
  const direct = summary?.total === 1 && only && !only.hidden && !currentVersion(only)
    && (summary.moved === 1 || summary.created === 1);
  const label = '撤销本轮' + (summary?.total ? ' ' + summary.total + ' 项' : '改动');
  const close = () => setPreview(null);
  const confirm = () => {
    if (disabled || busy || preview !== context(runId)) return;
    close();
    onRevertRun(runId);
  };

  return <>
    <button type="button" disabled={busy || disabled}
      aria-haspopup={direct ? undefined : 'dialog'}
      title={disabled ? '运行中无法撤销，请先停止' : direct ? label : '查看撤销范围'}
      onClick={() => direct ? onRevertRun(runId) : setPreview(context(runId))}
      className="lm-action inline-flex min-h-7 shrink-0 cursor-pointer items-center gap-1 rounded-[8px] border border-line bg-control px-2 text-xs font-medium text-fg-muted hover:bg-hover hover:text-fg disabled:opacity-50">
      {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Undo2 className="h-3 w-3" />}
      <span>{label}</span>
    </button>
    {preview === context(runId) && <Dialog open dataConfirmDialog onClose={close} title={label}
      maxWidthClass="max-w-[420px]" footer={<>
        <Button onClick={close}>取消</Button>
        <Button disabled={busy || disabled} variant="danger" onClick={confirm}>确认撤销</Button>
      </>}>
      <div className="space-y-3 text-sm text-fg">
        {summary && <p className="tabular-nums">{buildChangesetSummaryParts(summary).join(' · ')}</p>}
        {ids.length > 0 ? <ul className="divide-y divide-line">
          {ids.map(id => {
            const node = nodesById.get(id);
            const version = node && currentVersion(node);
            const recorded = summary?.changed_node_versions?.[id];
            const drift = Boolean(version && recorded && version !== recorded);
            return <li key={id} className="flex flex-wrap items-center justify-between gap-1 py-2">
              <span className="min-w-0 break-all">{node ? nodeLabel(nodesById, node, copy) : '节点已不可用'}</span>
              {recorded && version !== recorded && <span className={drift ? 'text-warn' : 'text-fg-muted'}>
                本轮 v{recorded}{drift && ' · 主版已变更'}
              </span>}
            </li>;
          })}
        </ul> : <p className="text-fg-muted">本轮未记录具体节点。</p>}
        <p className="text-xs text-fg-muted">将撤销整轮改动。确认时会重新核对后续编辑。</p>
      </div>
    </Dialog>}
  </>;
}
