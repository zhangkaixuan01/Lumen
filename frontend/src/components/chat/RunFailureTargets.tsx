import { useShallow } from 'zustand/react/shallow';
import { nodeLabel } from '@/lib/nodeIdentity';
import { useCopy } from '@/lib/localeText';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenNode } from '@/types/canvas';

// A receipt may outlive the task board. Only offer a shortcut for a known
// failure of this run. Never infer the failed node from selection or title.
export function RunFailureTargets({ runId, nodesById, onFocusNode }: {
  runId: string;
  nodesById: Map<string, LumenNode>;
  onFocusNode: (id: string) => void;
}) {
  const copy = useCopy();
  const ids = useRuntimeStore(useShallow(s => {
    const failed = new Set<string>();
    for (const task of s.taskBoard) {
      if (task.runId === runId && task.targetNodeId && task.status === 'failed' &&
          !task.supersededUnapproved && !task.awaitingApproval) {
        failed.add(task.targetNodeId);
      }
    }
    return [...failed];
  }));
  const matches = ids.flatMap(id => {
    const node = nodesById.get(id);
    return node && !node.hidden ? [node] : [];
  });
  if (!matches.length) return null;
  const locate = copy('定位失败项', '定位失敗項', 'Locate failed task');
  const buttons = matches.map(node => {
    const label = nodeLabel(nodesById, node, copy);
    return <button key={node.id} type="button" aria-label={locate + ' · ' + label} title={label}
      className="lm-action min-h-7 max-w-full cursor-pointer truncate rounded-lg bg-control px-2 text-xs font-medium text-accent hover:bg-hover"
      onClick={() => onFocusNode(node.id)}>
      {matches.length > 1 ? label : locate}
    </button>;
  });
  return matches.length === 1 ? buttons[0] : (
    <details className="max-h-24 max-w-full overflow-y-auto text-xs text-accent">
      <summary className="cursor-pointer py-1">{locate} · {matches.length}</summary>
      <div className="flex flex-wrap gap-1">{buttons}</div>
    </details>
  );
}
