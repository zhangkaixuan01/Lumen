import { Check, Plus } from 'lucide-react';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { NodeModality } from '@/types/canvas';

export interface NodeRefPickState {
  active: boolean;
  isTarget: boolean;
  isEligible: boolean;
  isIneligible: boolean;
  ineligibleReason: string;
  isPicked: boolean;
  pickOrder: number;
  slotLabel: string;
  togglePick: () => void;
}

export function useNodeRefPickState(
  nodeId: string,
  modality: NodeModality,
  hasMedia = true,
): NodeRefPickState {
  // Primitive selector so nodes never re-render needlessly when refPickSession is null
  const sig = useRuntimeStore((s) => {
    const sess = s.refPickSession;
    if (!sess) return '';
    const slot = sess.slotLabel || '';
    if (sess.targetNodeId === nodeId) return `target|${slot}`;
    const allowed = sess.allowedModalities.includes(modality);
    if (!allowed) return `ineligible:type|${slot}`;
    if (sess.frameSlot && !hasMedia) {
      return `ineligible:empty_frame|${slot}`;
    }
    const idx = sess.selectedSourceIds.indexOf(nodeId);
    return idx >= 0 ? `picked:${idx + 1}|${slot}` : `eligible|${slot}`;
  });

  const toggleRefPickSource = useRuntimeStore((s) => s.toggleRefPickSource);

  if (!sig) {
    return {
      active: false,
      isTarget: false,
      isEligible: false,
      isIneligible: false,
      ineligibleReason: '',
      isPicked: false,
      pickOrder: 0,
      slotLabel: '',
      togglePick: () => {},
    };
  }

  const [kind, slotLabel = ''] = sig.split('|');
  const isTarget = kind === 'target';
  const isIneligible = kind.startsWith('ineligible:');
  const ineligibleReason =
    kind === 'ineligible:empty_frame'
      ? '该图片节点暂无图片，无法选为首尾帧'
      : kind === 'ineligible:empty'
        ? '该节点暂无内容，无法作为参考素材'
        : '该类型节点不可作为当前节点的参考素材';
  const isPicked = kind.startsWith('picked:');
  const pickOrder = isPicked ? Number(kind.slice('picked:'.length)) : 0;
  const isEligible = !isTarget && !isIneligible;

  return {
    active: true,
    isTarget,
    isEligible,
    isIneligible,
    ineligibleReason,
    isPicked,
    pickOrder,
    slotLabel,
    togglePick: () => {
      if (isEligible) {
        toggleRefPickSource(nodeId);
      }
    },
  };
}

interface NodeRefPickOverlayProps {
  state: NodeRefPickState;
  roundedClass?: string;
}

export function NodeRefPickOverlay({
  state,
  roundedClass = 'rounded-[12px]',
}: NodeRefPickOverlayProps) {
  if (!state.active) return null;

  if (state.isTarget) {
    return (
      <div
        onPointerDown={(e) => {
          e.stopPropagation();
        }}
        onClick={(e) => {
          e.stopPropagation();
          e.preventDefault();
        }}
        className={`nodrag nopan pointer-events-auto absolute inset-0 z-40 flex items-start justify-end p-2 cursor-default ${roundedClass}`}
      >
        <span className="inline-flex items-center gap-1 rounded-[6px] border border-line-strong bg-elevated/95 px-2 py-0.5 text-[11px] font-medium text-fg shadow-lm-sm">
          目标节点
        </span>
      </div>
    );
  }

  if (state.isIneligible) {
    return (
      <div
        title={state.ineligibleReason}
        onPointerDown={(e) => {
          e.stopPropagation();
        }}
        onClick={(e) => {
          e.stopPropagation();
          e.preventDefault();
        }}
        className={`nodrag nopan pointer-events-auto absolute inset-0 z-40 bg-scrim/40 cursor-not-allowed ${roundedClass}`}
      />
    );
  }

  return (
    <div
      role="button"
      tabIndex={-1}
      title={
        state.isPicked
          ? `点击取消选为${state.slotLabel || '参考素材'}`
          : `点击选为${state.slotLabel || '参考素材'}`
      }
      onPointerDown={(e) => {
        e.stopPropagation();
      }}
      onClick={(e) => {
        e.stopPropagation();
        e.preventDefault();
        state.togglePick();
      }}
      className={`group/pick nodrag nopan pointer-events-auto absolute inset-0 z-40 flex items-start justify-end p-2 transition-colors duration-150 cursor-pointer ${roundedClass} ${
        state.isPicked
          ? 'bg-accent-soft ring-2 ring-inset ring-accent'
          : 'ring-1 ring-inset ring-transparent hover:bg-accent-soft/45 hover:ring-accent/65'
      }`}
    >
      <span
        className={`flex h-6 min-w-6 items-center justify-center gap-1 rounded-[6px] px-1.5 text-[11px] font-semibold tabular-nums shadow-lm-sm transition-colors duration-150 ${
          state.isPicked
            ? 'bg-accent text-accent-fg'
            : 'border border-line-strong bg-elevated/92 text-fg group-hover/pick:border-accent group-hover/pick:bg-accent group-hover/pick:text-accent-fg'
        }`}
      >
        {state.isPicked ? (
          <>
            <Check className="h-3.5 w-3.5 stroke-[2.2]" />
            <span>{state.slotLabel || state.pickOrder}</span>
          </>
        ) : (
          <Plus className="h-3.5 w-3.5 stroke-[2]" />
        )}
      </span>
    </div>
  );
}
