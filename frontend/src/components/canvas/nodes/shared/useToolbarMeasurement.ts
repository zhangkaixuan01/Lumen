import { useLayoutEffect, type RefObject } from 'react';
import { useStoreApi } from '@xyflow/react';
import type { LumenNode } from '@/types/canvas';

/** Measure mounted React Flow portals after pan, zoom, node changes and resize. */
export function useToolbarMeasurement(
  enabled: boolean,
  ref: RefObject<HTMLDivElement | null>,
  measure: (element: HTMLDivElement) => void,
) {
  const store = useStoreApi<LumenNode>();
  useLayoutEffect(() => {
    const element = ref.current;
    if (!enabled || !element) return;
    let frame: number | null = null;
    const schedule = () => {
      if (frame !== null) return;
      frame = requestAnimationFrame(() => {
        frame = null;
        measure(element);
      });
    };

    measure(element);
    schedule();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(schedule);
    observer?.observe(element);
    const stage = element.closest('.react-flow');
    if (stage) observer?.observe(stage);
    const unsubscribe = store.subscribe((state, previous) => {
      if (state.transform !== previous.transform || state.nodes !== previous.nodes) schedule();
    });
    window.addEventListener('resize', schedule);
    return () => {
      observer?.disconnect();
      unsubscribe();
      window.removeEventListener('resize', schedule);
      if (frame !== null) cancelAnimationFrame(frame);
    };
  }, [enabled, ref, measure, store]);
}
