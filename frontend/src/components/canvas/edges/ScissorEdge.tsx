import { memo, useState } from 'react';
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  type EdgeProps,
} from '@xyflow/react';
import { Unlink } from 'lucide-react';
import { useStore } from '@xyflow/react';
import { asEdgeSlotKind, type EdgeSlotKind } from '@/lib/connectionValidator';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, NodeModality } from '@/types/canvas';

const ALWAYS_VISIBLE_SLOT_LABELS: Partial<Record<EdgeSlotKind, string>> = {
  first_frame: '首帧',
  last_frame: '尾帧',
  audio_drive: '音驱',
  video_ref: '视频参考',
};

const ALL_SLOT_LABELS: Record<EdgeSlotKind, string> = {
  first_frame: '首帧',
  last_frame: '尾帧',
  reference: '参考',
  audio_drive: '音驱',
  video_ref: '视频参考',
};

const isZoomedOutForEdgeBadge = (s: { transform: [number, number, number] }) =>
  s.transform[2] < 0.42;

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
  data,
}: EdgeProps<LumenEdge>) {
  const [hovered, setHovered] = useState(false);
  const active = hovered || Boolean(selected);
  const isLowZoom = useStore(isZoomedOutForEdgeBadge);
  const removeEdge = useCanvasStore((s) => s.removeEdge);
  const updateEdgeSlot = useCanvasStore((s) => s.updateEdgeSlot);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });

  const slot = asEdgeSlotKind(data?.slot);
  const idleBadgeText = !isLowZoom && slot ? ALWAYS_VISIBLE_SLOT_LABELS[slot] : undefined;

  // Resolve endpoint titles & modalities lazily only when active
  let srcTitle = '上游';
  let dstTitle = '下游';
  let srcMod: NodeModality | null = null;
  let dstMod: NodeModality | null = null;
  let dstLocked = false;
  if (active) {
    const allNodes = useCanvasStore.getState().nodes;
    const sNode = allNodes.find((n) => n.id === source);
    const tNode = allNodes.find((n) => n.id === target);
    srcTitle = String(sNode?.data?.title ?? '上游');
    dstTitle = String(tNode?.data?.title ?? '下游');
    if (sNode?.type === 'mediaNode') srcMod = sNode.data.modality;
    if (tNode?.type === 'mediaNode') {
      dstMod = tNode.data.modality;
      dstLocked = Boolean(tNode.data.locked);
    }
  }

  const dstBusyOrLocked = useRuntimeStore((s) => {
    const rt = s.nodeRuntime[target];
    return (
      rt?.status === 'generating' ||
      rt?.status === 'queued' ||
      rt?.status === 'planning' ||
      Boolean(rt?.lockedByAgent)
    );
  });
  const dstImmutable = dstLocked || dstBusyOrLocked;

  const slotSwitchOptions: { slot: EdgeSlotKind; label: string }[] =
    active && canEditActiveCanvas && !dstImmutable && dstMod === 'video'
      ? srcMod === 'image'
        ? [
            { slot: 'first_frame', label: '首帧' },
            { slot: 'last_frame', label: '尾帧' },
            { slot: 'reference', label: '参考' },
          ]
        : srcMod === 'video'
          ? [
              { slot: 'first_frame', label: '接首帧' },
              { slot: 'video_ref', label: '视频参考' },
            ]
          : []
      : [];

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
        strokeWidth={22}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
      />
      {(active || idleBadgeText) && (
        <EdgeLabelRenderer>
          <div
            style={{
              position: 'absolute',
              transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
              pointerEvents: active ? 'all' : 'none',
              zIndex: active ? LAYERS.CANVAS_FLOATING : 12,
            }}
            onMouseEnter={() => setHovered(true)}
            onMouseLeave={() => setHovered(false)}
            className="nodrag nopan flex items-center gap-1"
          >
            {active ? (
              canEditActiveCanvas && !dstImmutable ? (
                <div className="inline-flex items-center gap-1 rounded-[8px] border border-line-strong bg-elevated p-0.5 shadow-lm-md">
                  {slotSwitchOptions.length > 0 ? (
                    <div className="inline-flex items-center gap-0.5 rounded-[6px] bg-control p-0.5">
                      {slotSwitchOptions.map((opt) => {
                        const isCur = slot === opt.slot;
                        return (
                          <button
                            key={opt.slot}
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              updateEdgeSlot(id, opt.slot);
                            }}
                            title={`设为「${opt.label}」槽位`}
                            className={`rounded-[5px] px-1.5 py-0.5 text-[11px] font-medium transition-colors cursor-pointer ${
                              isCur
                                ? 'bg-accent text-accent-fg shadow-lm-sm'
                                : 'text-fg-muted hover:text-fg'
                            }`}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  ) : slot && ALL_SLOT_LABELS[slot] ? (
                    <span className="rounded-[5px] bg-accent-soft px-1.5 py-0.5 text-[11px] font-medium text-accent select-none">
                      {ALL_SLOT_LABELS[slot]}
                    </span>
                  ) : null}

                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      removeEdge(id);
                    }}
                    title={`${srcTitle} → ${dstTitle} · 断开连线`}
                    aria-label="断开连线"
                    className="inline-flex items-center gap-1 rounded-[6px] px-1.5 py-0.5 text-[11px] font-medium text-fg-muted transition-colors hover:bg-danger/12 hover:text-danger cursor-pointer"
                  >
                    <Unlink className="h-3 w-3 shrink-0" />
                    <span>断开</span>
                  </button>
                </div>
              ) : (
                <span className="max-w-[164px] truncate rounded-[6px] border border-line-strong bg-elevated px-1.5 py-0.5 text-[11px] text-fg-muted shadow-lm-sm">
                  {srcTitle} → {dstTitle}
                  {slot && ALL_SLOT_LABELS[slot] ? ` · ${ALL_SLOT_LABELS[slot]}` : ''}
                </span>
              )
            ) : (
              <span className="rounded-[5px] border border-line bg-panel/95 px-1.5 py-0.5 text-[10px] leading-none font-medium text-fg-muted shadow-lm-sm select-none">
                {idleBadgeText}
              </span>
            )}
          </div>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

export const ScissorEdge = memo(ScissorEdgeComponent);
