import {
  approveRunGenerationsApi, rejectRunGenerationsApi, fetchCanvasRuntimeSnapshot, type ApproveRunBatchOptions,
} from '@/api/agentRuns';
import { getCanvasEpoch, getCanvasSessionGeneration } from './canvasSession';
import { flushPendingNodeMutations } from './useCanvasStore';
import { getLatestStreamId, useRuntimeStore } from './useRuntimeStore';
import { compareStreamIds } from './runtimeSelectors';

// Both approval surfaces can be mounted. Take the lock before flushing edits.
// If a reply was lost, the next action is a read, never a replay of the POST.
const busy = new Set<string>();
const unresolved = new Set<string>();

function sameIds(received: string[] | undefined, expected: string[]) {
  return Array.isArray(received) && received.length === expected.length &&
    new Set(received).size === expected.length && expected.every(id => received.includes(id));
}

export async function submitApproval(
  canvasId: string, runId: string, decision: { approve: ApproveRunBatchOptions } | { skip: string[] },
  isCurrent: () => boolean,
) {
  const key = JSON.stringify([getCanvasSessionGeneration(), canvasId, runId]);
  const epoch = getCanvasEpoch();
  const live = () => epoch === getCanvasEpoch() && isCurrent();
  if (!live() || busy.has(key)) return;
  const ids = 'skip' in decision ? decision.skip : decision.approve.approvedTaskIds;
  if (!ids?.length || ('approve' in decision && !decision.approve.reviewedTasks)) return;
  busy.add(key);
  try {
    let reason = '';
    if (!unresolved.has(key)) {
      await flushPendingNodeMutations();
      if (!live()) return;
      try {
        const response = 'skip' in decision
          ? await rejectRunGenerationsApi(canvasId, runId, ids)
          : await approveRunGenerationsApi(canvasId, runId, decision.approve);
        const actual = 'rejected_task_ids' in response ? response.rejected_task_ids : response.approved_task_ids;
        if (response.run_id === runId && (response.status === 'running' || response.status === 'waiting_generation') &&
            ('rejected_task_ids' in response) === ('skip' in decision) && sameIds(actual, ids)) {
          return live() ? response : undefined;
        }
      } catch (error) {
        if (error instanceof Error && !(error instanceof TypeError || error instanceof SyntaxError)) reason = error.message;
      }
      unresolved.add(key);
    }
    if (!live()) return;
    try {
      const snapshot = await fetchCanvasRuntimeSnapshot(canvasId);
      if (!live()) return;
      // A partial success body cannot replace chat, task and approval state.
      // Keep the read-before-retry guard until a full snapshot is available.
      if (!Array.isArray(snapshot.tasks) || !Array.isArray(snapshot.threads) ||
          !snapshot.messages_by_thread || typeof snapshot.messages_by_thread !== 'object' ||
          Array.isArray(snapshot.messages_by_thread)) {
        throw new Error('运行快照不完整');
      }
      if (compareStreamIds(getLatestStreamId(), snapshot.latest_stream_id) > 0) {
        throw new Error('画布已有更新');
      }
      const pending = snapshot.tasks.some(t => t.run_id === runId && ids.includes(t.id) && t.awaiting_approval);
      const rt = useRuntimeStore.getState();
      rt.hydrateFromSnapshot(snapshot, undefined, { preserveTransientUi: true });
      unresolved.delete(key);
      rt.showToast(reason || (pending ? '任务仍待审批，请核对后再决定' : '已同步原任务状态，请查看进度'), pending || reason ? 'warning' : 'info');
    } catch {
      if (live()) useRuntimeStore.getState().showToast(
        reason || '审批结果尚未核实，未重新提交。恢复连接后请先核对原任务。', 'warning');
    }
  } finally {
    busy.delete(key);
  }
}
