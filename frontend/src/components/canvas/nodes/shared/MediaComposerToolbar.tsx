import type { ReactNode, RefObject } from 'react';
import { NodeToolbar, Position } from '@xyflow/react';
import type { useToolbarViewportLayout } from './useClampedToolbarOffset';

interface Props {
  bottomToolbarRef: RefObject<HTMLDivElement | null>;
  toolbarLayout: ReturnType<typeof useToolbarViewportLayout>;
  active: boolean;
  children: ReactNode;
}

export function MediaComposerToolbar({ bottomToolbarRef, toolbarLayout, active, children }: Props) {
  return (
    <NodeToolbar
      isVisible
      position={Position.Bottom}
      align="center"
      offset={14}
      style={{ zIndex: 1020 }}
      className="lumen-node-hover-ui nodrag nopan nowheel"
    >
      <div
        ref={bottomToolbarRef}
        style={
          toolbarLayout.offsetX !== 0 ||
          toolbarLayout.offsetY !== 0 ||
          toolbarLayout.isCompactZoom
            ? {
                transform: `translate3d(${toolbarLayout.offsetX}px, ${toolbarLayout.offsetY}px, 0)${
                  toolbarLayout.isCompactZoom ? ' scale(0.88)' : ''
                }`,
                transformOrigin: 'top center',
              }
            : undefined
        }
        onPointerDown={(e) => e.stopPropagation()}
        onClick={(e) => e.stopPropagation()}
        className={`flex w-[min(520px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col justify-between rounded-[12px] border border-line-strong bg-elevated ${
          toolbarLayout.isCompactZoom ? 'p-2.5' : 'p-3'
        } text-fg shadow-lm-lg transition-[opacity,translate] ${
          active
            ? 'translate-y-0 opacity-100 duration-180'
            : 'pointer-events-none -translate-y-1.5 opacity-0 duration-120'
        }`}
      >
        {children}
      </div>
    </NodeToolbar>
  );
}
