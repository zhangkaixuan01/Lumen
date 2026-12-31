import { useCallback, useRef, useState } from 'react';
import { useStore } from '@xyflow/react';
import { useToolbarMeasurement } from './useToolbarMeasurement';

export function useComposerLayout(enabled: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  const isCompactZoom = useStore((s) => enabled && s.transform[2] < 0.45);
  const [openBelow, setOpenBelow] = useState(false);

  // Only the menus flip. React Flow keeps the composer centered below its node.
  const measure = useCallback((element: HTMLDivElement) => {
    const rect = element.getBoundingClientRect();
    if (rect.width <= 0) return;
    const stage = element.closest('.react-flow')?.getBoundingClientRect();
    const top = Math.max(0, stage?.top ?? 0) + 52;
    const bottom = Math.min(window.innerHeight, stage?.bottom ?? window.innerHeight) - 56;
    setOpenBelow(rect.top - top < 220 && bottom - rect.bottom >= 230);
  }, []);
  useToolbarMeasurement(enabled, ref, measure);

  const menuPopDirectionCls = openBelow
    ? 'lumen-anim-popover-tl top-full mt-1.5'
    : 'lumen-anim-popover-up-left bottom-full mb-1.5';
  return { ref, isCompactZoom, menuPopDirectionCls };
}
