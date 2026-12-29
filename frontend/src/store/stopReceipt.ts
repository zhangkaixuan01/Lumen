import { fetchCanvasRuntimeSnapshot, type stopReceptionRunApi } from '@/api/agentRuns';
import { getCanvasStoreState } from './canvasStoreRegistry';
import { getSessionGeneration } from './useNavigationStore';
import { parseChangesetSummary, stopCostFields } from './runtimePayloads';
import { unmarkRunTerminated } from './useChatStreamStore';
import { useRuntimeStore } from './useRuntimeStore';

function reconcileStop(runId: string) {
  const canvasId = getCanvasStoreState()?.activeCanvasId;
  if (!canvasId) return;
  const generation = getSessionGeneration();
  void fetchCanvasRuntimeSnapshot(canvasId).then((snapshot) => {
    const live = useRuntimeStore.getState();
    if (getSessionGeneration() !== generation || getCanvasStoreState()?.activeCanvasId !== canvasId ||
        (live.activeRunId && live.activeRunId !== runId)) return;
    live.hydrateFromSnapshot(snapshot, undefined, { preserveTransientUi: true });
  }).catch(() => { /* keep the warning when offline */ });
}

// HTTP and run.stopped can arrive in either order. Use one id and never invent a
// completed stop if the request lost a race with completion or the network.
export function recordStopReceipt(
  threadId: string | null | undefined,
  runId: string,
  response: Awaited<ReturnType<typeof stopReceptionRunApi>> | null,
) {
  const rt = useRuntimeStore.getState();
  const id = 'msg_stop_' + runId;
  const existing = threadId && rt.messagesByThread[threadId]?.find((m) => m.id === id);
  if (!response || (response.run_id && response.run_id !== runId)) {
    if (!existing) {
      unmarkRunTerminated(runId);
      reconcileStop(runId);
      rt.showToast('未能确认停止，请刷新核对运行状态', 'warning');
    }
    return;
  }
  if (response.status && response.status !== 'cancelled') {
    reconcileStop(runId);
    rt.showToast('任务状态已变化，请查看最终结果', 'info');
    return;
  }
  const landing = Number(response.landing_count ?? 0);
  const notice = '已停止后续步骤，仍有 ' + landing + ' 项生成状态待确认，已提交的请求可能计费';
  if (threadId && threadId !== '__default__' && (!existing || response.stop_content)) {
    rt.appendThreadMessage(threadId, {
      id,
      role: 'system_stopped',
      ...stopCostFields(response),
      content: response.stop_content || (landing > 0 ? notice : '你已停止本次回复'),
      changesetSummary: parseChangesetSummary(response.changeset_summary),
      selectedNodeIds: response.selected_node_ids,
      runId,
      createdAt: new Date().toISOString(),
    });
  }
  if (landing > 0 && (!rt.activeRunId || rt.activeRunId === runId) &&
      (!threadId || rt.activeComposerThreadId === threadId)) {
    rt.setComposerBanner({ kind: 'delivered', agentText: notice });
  }
}
