import { useCallback, useLayoutEffect, useMemo, type SetStateAction } from 'react';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { isRunTerminated, useRuntimeStore } from '@/store/useRuntimeStore';
import { draftKey, readDraft, saveDraft } from '@/store/tabDrafts';
import type { TaskBoardItem } from '@/types/canvas';

// An SSE update can finish the run or open a later batch before the POST returns.
export function captureApprovalGuard(
  canvasId: string,
  runId: string,
  threadId: string | undefined,
  taskIds: string[],
) {
  const session = getSessionGeneration();
  const reviewed = new Set(taskIds);
  return () => {
    const canvas = useCanvasStore.getState();
    const runtime = useRuntimeStore.getState();
    const active = threadId ? runtime.activeRunsByThread[threadId] : undefined;
    return session === getSessionGeneration() && canvas.activeCanvasId === canvasId &&
      canvas.canEditActiveCanvas && !isRunTerminated(runId) && (!active || active.runId === runId) &&
      !runtime.taskBoard.some((task) => task.runId === runId && task.awaitingApproval &&
        !task.supersededUnapproved && task.status === 'pending' && !reviewed.has(task.id));
  };
}

type Price = { modelSpec: string; estimatedCny: number; mergedParams: Record<string, unknown>; effectivePrompt: string };
type Choice = {
  id: string;
  quote: string;
  checked: boolean;
  changed?: boolean;
  description?: string;
  reason?: string;
};

function quoteDescription(price?: Price) {
  if (!price) return '';
  const p = price.mergedParams;
  return [price.modelSpec.split(':').pop(), p.resolution ?? p.size, p.ratio ?? p.aspect_ratio,
    p.duration ? String(p.duration) + 's' : '', '¥' + price.estimatedCny].filter(Boolean).join(' · ');
}

function quoteKey(task: TaskBoardItem, price?: Price, locked?: boolean) {
  const p = price?.mergedParams;
  return JSON.stringify([task.targetNodeId, price?.modelSpec, price?.estimatedCny, price?.effectivePrompt,
    p?.resolution, p?.size, p?.duration, p?.ratio, p?.aspect_ratio, p?.generate_audio, p?.with_audio, typeof p?.audio === 'boolean' ? p.audio : null, p?.sound, task.dependsOn, Boolean(locked)]);
}

// Persist positive choices, including an empty selection. Recompute lock/dependency skips
// from the live graph. A cold snapshot is not evidence of the user's consent.
export function useApprovalSelection(
  runId: string,
  pending: TaskBoardItem[],
  prices: Map<string, Price>,
  nodes: ReadonlyMap<string, { locked: boolean }>,
) {
  const canvasId = useCanvasStore((s) => s.activeCanvasId);
  const key = draftKey('approval', canvasId, runId);
  const selection = useRuntimeStore((s) => s.approvalSelections[runId]);
  const snapshot = useMemo(() => {
    const saved = readDraft<Record<string, Choice[]>>(key);
    const batches = new Map<string, Map<string, Choice>>();
    const uncheckedIds = new Set<string>();
    const changed = new Map<string, string>();
    for (const task of pending) {
      const batch = String(task.batchId ?? 1);
      let choices = batches.get(batch);
      if (!choices) {
        const entries = saved?.[batch];
        choices = new Map(Array.isArray(entries) ? entries.filter((x) => x?.id).map((x) => [x.id, x]) : []);
        batches.set(batch, choices);
      }
      const previous = choices.get(task.id);
      const price = prices.get(task.id);
      const quote = quoteKey(task, price, nodes.get(task.targetNodeId ?? '')?.locked);
      const description = quoteDescription(price);
      let reason = '';
      if (previous && previous.quote !== quote) {
        reason = previous.description && previous.description !== description
          ? previous.description + ' → ' + description : '任务内容、目标、锁定状态或依赖有变化';
      } else if (previous?.changed) {
        reason = previous.reason || '请重新核对';
      } else if (!previous && saved?.[batch]) {
        reason = '新增任务';
      } else if (!previous && task.restoredApproval) {
        reason = '尚未选择，请勾选要生成的项目';
      }
      const unsafe = Boolean(reason);
      if (unsafe) changed.set(task.id, reason);
      if (unsafe || (previous && previous.checked !== true) ||
          (selection?.canvasId === canvasId && selection.skipped.get(task.id) === (task.batchId ?? 1))) {
        uncheckedIds.add(task.id);
      }
      choices.set(task.id, { id: task.id, quote, description, checked: !uncheckedIds.has(task.id), changed: unsafe, reason });
    }
    return { key, batches, uncheckedIds, changed };
  }, [key, pending, prices, nodes, selection, canvasId]);

  const persist = useCallback((ids?: Set<string>) => {
    if (!key || !pending.length) return;
    const updates: Record<string, Choice[]> = {};
    for (const [batch, choices] of snapshot.batches) {
      updates[batch] = [...choices.values()].map((entry) => {
        if (!ids || !pending.some((t) => t.id === entry.id)) return entry;
        return { ...entry, checked: !ids.has(entry.id), changed: ids.has(entry.id) && entry.changed };
      });
    }
    saveDraft(key, updates);
  }, [snapshot, key, pending]);
  useLayoutEffect(() => { persist(); }, [persist]);

  const setUncheckedIds = useCallback((change: SetStateAction<Set<string>>) => {
    const ids = typeof change === 'function' ? change(new Set(snapshot.uncheckedIds)) : change;
    persist(ids);
    useRuntimeStore.setState((state) => {
      const existing = state.approvalSelections[runId];
      const skipped = new Map(existing?.canvasId === canvasId ? existing.skipped : undefined);
      for (const task of pending) {
        if (ids.has(task.id)) skipped.set(task.id, task.batchId ?? 1);
        else skipped.delete(task.id);
      }
      const approvalSelections = { ...state.approvalSelections };
      if (skipped.size || key) approvalSelections[runId] = { canvasId, skipped };
      else delete approvalSelections[runId];
      return { approvalSelections };
    });
  }, [canvasId, pending, runId, snapshot, persist, key]);
  return { uncheckedIds: snapshot.uncheckedIds, setUncheckedIds, needsReview: snapshot.changed };
}
