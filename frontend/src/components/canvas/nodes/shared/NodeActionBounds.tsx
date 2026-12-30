import { useRef, type ReactNode } from 'react';
import { useToolbarViewportLayout } from './useClampedToolbarOffset';

// The upper action strip is a separate React Flow portal from the bottom
// composer. Only mounted strips subscribe to pan and resize.
export function NodeActionBounds({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const { offsetX, offsetY } = useToolbarViewportLayout(true, ref);
  return (
    <div ref={ref} data-node-actions className="nowheel w-max [&>div]:flex-wrap"
      style={{ transform: `translate(${offsetX}px, ${offsetY}px)` }}>
      {children}
    </div>
  );
}
