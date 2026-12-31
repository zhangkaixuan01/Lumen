import { useLayoutEffect } from 'react';
import { getViewportForBounds, useReactFlow, useStoreApi } from '@xyflow/react';
import type { LumenNode } from '@/types/canvas';
import { getCanvasEpoch } from '@/store/canvasSession';
import { getViewportIntentRevision } from '@/store/runtimeSession';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

/** Frame the graph once per entry, after the panels and the flow agree on its size. */
export function useInitialCanvasViewport(canvasId: string, maxZoom: number) {
  const store = useStoreApi<LumenNode>();
  const { getNodesBounds, setViewport } = useReactFlow<LumenNode>();
  const epoch = useCanvasStore(getCanvasEpoch);
  const account = useAuthStore(s => s.user?.id);
  useLayoutEffect(() => {
    if (!canvasId) return;
    const interaction = getViewportIntentRevision();
    let frame = 0;
    let previous = '';
    let disposed = false;
    function stop() {
      disposed = true;
      cancelAnimationFrame(frame);
      unsubscribe();
      unsubscribeFlow();
    }
    const unsubscribe = useRuntimeStore.subscribe(state => {
      if (state.viewportFocusRequest || state.followingUserId) stop();
    });
    function schedule() {
      if (!disposed && !frame) frame = requestAnimationFrame(measure);
    }
    // A hidden stage or a not-yet-mounted node must not start an endless frame loop.
    const unsubscribeFlow = store.subscribe(schedule);
    function measure() {
      frame = 0;
      const canvas = useCanvasStore.getState();
      const runtime = useRuntimeStore.getState();
      if (disposed || canvas.activeCanvasId !== canvasId || epoch !== getCanvasEpoch() ||
          account !== useAuthStore.getState().user?.id || interaction !== getViewportIntentRevision() ||
          runtime.viewportFocusRequest || runtime.followingUserId) return stop();

      const { domNode, width, height, nodeLookup, panZoom, minZoom } = store.getState();
      const rect = domNode?.getBoundingClientRect();
      const ids = canvas.nodes.filter(n => !n.hidden).map(n => n.id);
      const ready = rect && width > 0 && height > 0 && Math.abs(width - rect.width) < 1 &&
        Math.abs(height - rect.height) < 1 && panZoom && ids.every(id => {
          const size = nodeLookup.get(id)?.measured;
          return size?.width && size.height;
        });
      const bounds = ready && ids.length ? getNodesBounds(ids) : null;
      const key = ready ? [rect.width, rect.height, bounds?.x, bounds?.y, bounds?.width, bounds?.height].join('/') : '';
      if (!key || previous !== key) {
        previous = key;
        if (key) schedule();
        return;
      }
      stop();
      void setViewport(bounds ? getViewportForBounds(bounds, width, height, minZoom, maxZoom, 0.28)
        : { x: 0, y: 0, zoom: maxZoom });
    }
    schedule();
    return stop;
  }, [canvasId, epoch, account, store, getNodesBounds, setViewport, maxZoom]);
}
