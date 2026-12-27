import { useCallback, useMemo, type SetStateAction } from 'react';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { TaskBoardItem } from '@/types/canvas';

// Keep only the user's explicit exclusions. Locks and dependent skips must be
// recomputed from the live graph by each surface, including after an unlock.
export function useApprovalSelection(runId: string, pending: TaskBoardItem[]) {
  const canvasId = useCanvasStore((s) => s.activeCanvasId);
  const selection = useRuntimeStore((s) => s.approvalSelections[runId]);
  const selectedSkips = useCallback((entry: typeof selection) => {
    const ids = new Set<string>();
    if (entry && entry.canvasId === canvasId) {
      for (const task of pending) {
        if (entry.skipped.get(task.id) === (task.batchId ?? 1)) ids.add(task.id);
      }
    }
    return ids;
  }, [canvasId, pending]);
  const uncheckedIds = useMemo(() => selectedSkips(selection), [selectedSkips, selection]);
  const setUncheckedIds = useCallback((change: SetStateAction<Set<string>>) => {
    useRuntimeStore.setState((state) => {
      const existing = state.approvalSelections[runId];
      const ids = typeof change === 'function' ? change(selectedSkips(existing)) : change;
      const skipped = new Map(existing?.canvasId === canvasId ? existing.skipped : undefined);
      for (const task of pending) {
        if (ids.has(task.id)) skipped.set(task.id, task.batchId ?? 1);
        else skipped.delete(task.id);
      }
      const approvalSelections = { ...state.approvalSelections };
      if (skipped.size) approvalSelections[runId] = { canvasId, skipped };
      else delete approvalSelections[runId];
      return { approvalSelections };
    });
  }, [canvasId, pending, runId, selectedSkips]);
  return { uncheckedIds, setUncheckedIds };
}
