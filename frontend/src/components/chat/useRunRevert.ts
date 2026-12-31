import { create } from 'zustand';
import { revertReceptionRunApi } from '@/api';
import { getCanvasEpoch } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { revertLabel } from './chatHelpers';

// The same receipt can be mounted in the drawer and in a floating card.
// Take the lock synchronously before dispatch, across both surfaces.
type Pending = { epoch: number; session: number; id: string };
const usePending = create<{ request?: Pending }>(() => ({}));
const current = (p: Pending) => p.epoch === getCanvasEpoch() && p.session === getSessionGeneration();

export function useRunRevert(busy: boolean) {
  const revertingRunId = usePending(s => s.request && current(s.request) ? s.request.id : null);

  async function revert(runId: string) {
    const { activeCanvasId, canEditActiveCanvas, activeThreadId } = useCanvasStore.getState();
    const { showToast, markRunMessagesReverted } = useRuntimeStore.getState();
    const pending = usePending.getState().request;
    if (!activeCanvasId || !runId || (pending && current(pending))) return;
    if (!canEditActiveCanvas) return showToast('当前画布为只读浏览模式', 'warning');
    if (busy) return showToast('任务正在运行中，请先停止后再撤销', 'warning');
    const request = { epoch: getCanvasEpoch(), session: getSessionGeneration(), id: runId };
    usePending.setState({ request });
    try {
      const res = await revertReceptionRunApi(activeCanvasId, runId);
      if (!current(request)) return;
      if (res.finished || (res.finished == null && res.reverted > 0)) {
        markRunMessagesReverted(runId, res.revert_summary);
      }
      if (activeThreadId !== useCanvasStore.getState().activeThreadId) return;
      const skipped = res.skipped ?? [];
      const label = res.revert_summary ? revertLabel(res.revert_summary)
        : res.reverted ? '已撤销 ' + res.reverted + ' 项变更'
          : res.finished ? revertLabel() : '没有可撤销的变更';
      const detail = skipped.length && !res.revert_summary
        ? ' · 保留 ' + skipped.length + ' 项（' + skipped.map(item => item.reason).join('、') + '）' : '';
      showToast(label + detail, skipped.length || res.revert_summary?.skipped
        ? 'warning' : res.reverted ? 'success' : 'info');
    } catch (err) {
      if (current(request) && activeThreadId === useCanvasStore.getState().activeThreadId) {
        showToast(err instanceof Error ? err.message : '撤销失败', 'warning');
      }
    } finally {
      if (usePending.getState().request === request) usePending.setState({ request: undefined });
    }
  }
  return { revertingRunId, revert };
}
