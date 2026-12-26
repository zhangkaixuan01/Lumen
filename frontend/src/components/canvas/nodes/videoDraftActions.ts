import { canEditMediaNode, videoDraftSource } from '@/lib/mediaNodeRules';
import { isJsonValueEqual } from '@/store/canvasHistory';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';
import { captureMediaTarget } from './shared/mediaTarget';
import { planDraftUpscale } from './videoNodeRules';

export function prepareDraftUpscale(
  id: string, data: MediaNodeData, model: string, resolution: '1080p' | '4k',
) {
  const target = captureMediaTarget(id);
  const source = videoDraftSource(data.output);
  const plan = planDraftUpscale(data.params, resolution, source.task);
  const sameSource = () => isJsonValueEqual(source, videoDraftSource(target.current()?.data.output));
  const current = target.current();
  if (!current || !source.task || !source.draft || !sameSource() ||
      current.data.model !== data.model || !isJsonValueEqual(current.data.params, data.params)) return;

  // The HTTP response and the event stream can report the same failure.
  let settled = false;
  let restored = false;
  function canRetry() {
    if (!restored) return false;
    const live = target.current();
    return live?.data.model === model && sameSource() &&
      isJsonValueEqual(live.data.params, plan.previous);
  }
  function rollback(persist: boolean) {
    if (settled) return false;
    settled = true;
    const live = target.current();
    const state = useCanvasStore.getState();
    const runtime = useRuntimeStore.getState().nodeRuntime[id];
    if (!live || !sameSource() || live.data.model !== model ||
        !canEditMediaNode(state.canEditActiveCanvas, live.data.locked, runtime?.lockedByAgent) ||
        !isJsonValueEqual(live.data.params, plan.persisted)) return false;
    runWithoutTemporalHistory(() => {
      void state.updateNodeData(id, { params: plan.previous }, persist);
    });
    restored = true;
    return true;
  }
  return { target, ...plan, rollback, canRetry };
}
