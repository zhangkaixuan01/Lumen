import { NodeTargetLabel } from './NodeTargetLabel';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useId, type ReactNode } from 'react';
import { NodeToolbar, Position, useNodeId } from '@xyflow/react';
import type { useComposerLayout } from './useComposerLayout';

interface Props {
  toolbarLayout: ReturnType<typeof useComposerLayout>;
  active: boolean;
  children: ReactNode;
}

export function MediaComposerToolbar({ toolbarLayout, active, children }: Props) {
  const nodeId = useNodeId();
  const dual = useCanvasStore(s => s.receptionOpen);
  const labelId = useId();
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
        ref={toolbarLayout.ref}
        data-node-composer
        role="group"
        aria-labelledby={nodeId && dual ? labelId : undefined}
        style={toolbarLayout.isCompactZoom ? { transform: 'scale(0.88)', transformOrigin: 'top center' } : undefined}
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
        {nodeId && dual && <NodeTargetLabel id={nodeId} labelId={labelId} />}
        {children}
      </div>
    </NodeToolbar>
  );
}
