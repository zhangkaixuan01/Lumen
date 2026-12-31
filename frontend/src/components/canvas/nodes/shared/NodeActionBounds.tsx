import { useRef, type ReactNode } from 'react';
import { useClampedToolbarOffset } from './useClampedToolbarOffset';

// The upper action strip is a separate React Flow portal from the bottom
// composer. Only mounted strips subscribe to pan and resize.
export function NodeActionBounds({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const { x, y } = useClampedToolbarOffset(ref);
  return (
    <div ref={ref} data-node-actions className="nowheel w-max [&>div]:flex-wrap"
      style={{ transform: `translate(${x}px, ${y}px)` }}>
      {children}
    </div>
  );
}
