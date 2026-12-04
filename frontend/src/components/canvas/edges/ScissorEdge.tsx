import { memo, useState } from 'react';
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  type EdgeProps,
} from '@xyflow/react';
import { Unlink } from 'lucide-react';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';

function ScissorEdgeComponent({
  id,
  source,
  target,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  markerEnd,
  selected,
}: EdgeProps) {
  const [hovered, setHovered] = useState(false);
  const active = hovered || Boolean(selected);
  const removeEdge = useCanvasStore((s) => s.removeEdge);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });

  // Only resolve titles lazily when active — zero subscription to s.nodes when idle or dragging
  let srcTitle = '上游';
  let dstTitle = '下游';
  if (active) {
    const allNodes = useCanvasStore.getState().nodes;
    srcTitle = String(allNodes.find((n) => n.id === source)?.data?.title ?? '上游');
    dstTitle = String(allNodes.find((n) => n.id === target)?.data?.title ?? '下游');
  }

  return (
    <>
      <BaseEdge
        id={id}
        path={edgePath}
        markerEnd={markerEnd}
        style={{
          strokeWidth: active ? 2 : 1.5,
          stroke: active ? 'var(--lm-accent)' : 'var(--lm-canvas-edge)',
        }}
      />
      <path
        d={edgePath}
        fill="none"
        stroke="transparent"
        strokeWidth={20}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
      />
      {active && (
        <EdgeLabelRenderer>
          <div
            style={{
              position: 'absolute',
              transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
              pointerEvents: 'all',
              zIndex: LAYERS.CANVAS_FLOATING,
            }}
            onMouseEnter={() => setHovered(true)}
            onMouseLeave={() => setHovered(false)}
            className="nodrag nopan flex items-center gap-1.5"
          >
            {canEditActiveCanvas ? (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  removeEdge(id);
                }}
                title={`${srcTitle} → ${dstTitle} · 断开连线`}
                aria-label="断开连线"
                className="inline-flex items-center gap-1 rounded-[6px] border border-line-strong bg-elevated px-1.5 py-0.5 text-[11px] font-medium text-fg shadow-lm-sm hover:border-danger/40 hover:bg-danger/12 hover:text-danger cursor-pointer"
              >
                <Unlink className="h-3 w-3 shrink-0" />
                <span>断开连线</span>
              </button>
            ) : (
              <span className="max-w-[144px] truncate rounded-[6px] border border-line-strong bg-elevated px-1.5 py-0.5 text-[11px] text-fg-muted shadow-lm-sm">
                {srcTitle} → {dstTitle}
              </span>
            )}
          </div>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

export const ScissorEdge = memo(ScissorEdgeComponent);
