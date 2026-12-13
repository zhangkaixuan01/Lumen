import { useEffect, useRef } from 'react';
import { Handle, NodeToolbar, Position } from '@xyflow/react';
import { Plus } from 'lucide-react';
import {
  type BranchMenuItem,
  MODALITY_DOT_COLORS,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export function NodeBranchMenus({
  nodeId,
  leftBranchOpen,
  setLeftBranchOpen,
  rightBranchOpen,
  setRightBranchOpen,
  leftItems,
  rightItems,
  hideLeftBranch = false,
}: {
  nodeId: string;
  leftBranchOpen: boolean;
  setLeftBranchOpen: (open: boolean) => void;
  rightBranchOpen: boolean;
  setRightBranchOpen: (open: boolean) => void;
  leftItems: BranchMenuItem[];
  rightItems: BranchMenuItem[];
  hideLeftBranch?: boolean;
}) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  if (!canEditActiveCanvas) return null;

  return (
    <>
      {leftBranchOpen && !hideLeftBranch && (
        <NodeToolbar
          isVisible
          position={Position.Left}
          align="center"
          offset={34}
          style={{ zIndex: 1030 }}
          className="nodrag nopan"
        >
          <div
            data-lumen-popover="left-branch"
            data-lumen-popover-node={nodeId}
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => e.stopPropagation()}
            className="lumen-anim-popover-left w-[216px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-md"
          >
            <div className="px-2 pt-1 pb-1.5 text-[11px] font-medium text-fg-faint">
              接入上游参考
            </div>
            <div className="space-y-0.5">
              {leftItems.map(({ modality, title, desc, Icon }) => (
                <button
                  key={modality}
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    setLeftBranchOpen(false);
                    useCanvasStore.getState().branchUpstreamNode(nodeId, modality);
                  }}
                  className="flex w-full items-center gap-2.5 rounded-[8px] px-2 py-1.5 text-left transition-colors duration-120 hover:bg-control cursor-pointer"
                >
                  <span className="relative flex h-7 w-7 shrink-0 items-center justify-center rounded-[7px] border border-line bg-control text-fg">
                    <Icon className="h-3.5 w-3.5" strokeWidth={1.75} />
                    <span
                      style={{ backgroundColor: MODALITY_DOT_COLORS[modality] }}
                      className="absolute -top-0.5 -right-0.5 h-1.5 w-1.5 rounded-full"
                    />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block text-[12px] font-medium leading-snug text-fg">
                      {title}
                    </span>
                    <span className="mt-0.5 block truncate text-[11px] text-fg-faint">
                      {desc}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          </div>
        </NodeToolbar>
      )}

      {rightBranchOpen && (
        <NodeToolbar
          isVisible
          position={Position.Right}
          align="center"
          offset={34}
          style={{ zIndex: 1030 }}
          className="nodrag nopan"
        >
          <div
            data-lumen-popover="right-branch"
            data-lumen-popover-node={nodeId}
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => e.stopPropagation()}
            className="lumen-anim-popover-side w-[220px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-md"
          >
            <div className="px-2 pt-1 pb-1.5 text-[11px] font-medium text-fg-faint">
              衍生下游节点
            </div>
            <div className="space-y-0.5">
              {rightItems.map(({ modality, title, desc, Icon }) => (
                <button
                  key={modality}
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    setRightBranchOpen(false);
                    useCanvasStore.getState().branchDownstreamNode(nodeId, modality);
                  }}
                  className="flex w-full items-center gap-2.5 rounded-[8px] px-2 py-1.5 text-left transition-colors duration-120 hover:bg-control cursor-pointer"
                >
                  <span className="relative flex h-7 w-7 shrink-0 items-center justify-center rounded-[7px] border border-line bg-control text-fg">
                    <Icon className="h-3.5 w-3.5" strokeWidth={1.75} />
                    <span
                      style={{ backgroundColor: MODALITY_DOT_COLORS[modality] }}
                      className="absolute -top-0.5 -right-0.5 h-1.5 w-1.5 rounded-full"
                    />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block text-[12px] font-medium leading-snug text-fg">
                      {title}
                    </span>
                    <span className="mt-0.5 block truncate text-[11px] text-fg-faint">
                      {desc}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          </div>
        </NodeToolbar>
      )}
    </>
  );
}

const WIRE_SLOT_LABELS: Record<string, string> = {
  first_frame: '首帧',
  last_frame: '尾帧',
  reference: '参考',
  audio_drive: '音驱',
  video_ref: '视频参考',
};

export interface NodeWireDragVisualState {
  active: boolean;
  isAnchor: boolean;
  isEligible: boolean;
  isIneligible: boolean;
  handleType: 'source' | 'target' | null;
  slotLabel: string;
}

export function useNodeWireDragVisual(nodeId: string): NodeWireDragVisualState {
  const sig = useRuntimeStore((s) => {
    const sess = s.wireDragSession;
    if (!sess) return '';
    if (sess.anchorNodeId === nodeId) return `anchor|${sess.handleType}|`;
    const el = sess.eligibilityByNodeId[nodeId];
    if (el?.ok) return `ok|${sess.handleType}|${el.resolvedSlot ?? ''}`;
    return `no|${sess.handleType}|`;
  });

  if (!sig) {
    return {
      active: false,
      isAnchor: false,
      isEligible: false,
      isIneligible: false,
      handleType: null,
      slotLabel: '',
    };
  }

  const [kind, rawHandle = 'source', rawSlot = ''] = sig.split('|');
  const handleType = rawHandle === 'target' ? 'target' : 'source';
  return {
    active: true,
    isAnchor: kind === 'anchor',
    isEligible: kind === 'ok',
    isIneligible: kind === 'no',
    handleType,
    slotLabel: rawSlot ? (WIRE_SLOT_LABELS[rawSlot] ?? '') : '',
  };
}

export function NodeWireDragOverlay({
  nodeId,
  roundedClass = 'rounded-[12px]',
}: {
  nodeId: string;
  roundedClass?: string;
}) {
  const state = useNodeWireDragVisual(nodeId);
  if (!state.active || state.isAnchor) return null;

  if (state.isIneligible) {
    return (
      <div
        aria-hidden="true"
        className={`pointer-events-none absolute inset-0 z-30 bg-canvas/55 transition-opacity duration-120 ${roundedClass}`}
      />
    );
  }

  return (
    <div
      aria-hidden="true"
      className={`pointer-events-none absolute inset-0 z-30 flex items-start justify-end p-2 ring-2 ring-inset ring-accent/70 bg-accent-soft/10 transition-opacity duration-120 ${roundedClass}`}
    >
      <span className="inline-flex items-center gap-1 rounded-[6px] border border-accent/40 bg-elevated/95 px-1.5 py-0.5 text-[10px] font-medium text-accent shadow-lm-sm">
        {state.handleType === 'target'
          ? '松手作为上游输入'
          : state.slotLabel
            ? `松手连入 · ${state.slotLabel}`
            : '松手连入'}
      </span>
    </div>
  );
}

/**
 * Unified `+` side handles:
 * - No small dot on card borders (`1x1` transparent Handle anchors keep edges flush with the card edge).
 * - Clicking `+` (`< 6px` movement) toggles the upstream/downstream quick-branch popover.
 * - Dragging from `+` (`>= 6px` movement) pulls out a manual connection wire!
 */
export function NodeSideBranchButtons({
  nodeId,
  selected,
  isSingleSelected,
  leftBranchOpen,
  setLeftBranchOpen,
  rightBranchOpen,
  setRightBranchOpen,
  hideLeftBranch = false,
  leftTitle = '点击新建上游 · 拖拽手动连线',
  rightTitle = '点击衍生下游 · 拖拽手动连线',
}: {
  nodeId: string;
  selected?: boolean;
  isSingleSelected: boolean;
  leftBranchOpen: boolean;
  setLeftBranchOpen: (open: boolean) => void;
  rightBranchOpen: boolean;
  setRightBranchOpen: (open: boolean) => void;
  hideLeftBranch?: boolean;
  leftTitle?: string;
  rightTitle?: string;
}) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const hasRefPickSession = useRuntimeStore((s) => Boolean(s.refPickSession));
  const wireDrag = useNodeWireDragVisual(nodeId);
  const downPtRef = useRef<{ x: number; y: number } | null>(null);

  const canConnect = canEditActiveCanvas && !hasRefPickSession;
  const canLeftConnect = canConnect && !hideLeftBranch;

  useEffect(() => {
    if (wireDrag.active) {
      setLeftBranchOpen(false);
      setRightBranchOpen(false);
    }
  }, [wireDrag.active, setLeftBranchOpen, setRightBranchOpen]);

  const showLeftDuringWire =
    wireDrag.active &&
    ((wireDrag.isAnchor && wireDrag.handleType === 'target') ||
      (wireDrag.isEligible && wireDrag.handleType === 'source'));
  const showRightDuringWire =
    wireDrag.active &&
    ((wireDrag.isAnchor && wireDrag.handleType === 'source') ||
      (wireDrag.isEligible && wireDrag.handleType === 'target'));

  return (
    <>
      <Handle
        type="target"
        position={Position.Left}
        isConnectable={canLeftConnect}
        style={{
          zIndex: 35,
          width: 1,
          height: 1,
          minWidth: 0,
          minHeight: 0,
          border: 'none',
          background: 'transparent',
          ...(canLeftConnect ? {} : { pointerEvents: 'none' }),
        }}
        className="nodrag nopan !border-0 !bg-transparent"
      >
        {canLeftConnect && (
          <div
            data-lumen-popover="left-branch"
            data-lumen-popover-node={nodeId}
            title={leftTitle}
            onPointerDown={(e) => {
              downPtRef.current = { x: e.clientX, y: e.clientY };
            }}
            onClick={(e) => {
              e.stopPropagation();
              const pt = downPtRef.current;
              downPtRef.current = null;
              if (pt && Math.hypot(e.clientX - pt.x, e.clientY - pt.y) >= 6) {
                return;
              }
              const nextOpen = !leftBranchOpen;
              setLeftBranchOpen(nextOpen);
              setRightBranchOpen(false);
              if (nextOpen && selected) {
                useCanvasStore
                  .getState()
                  .onNodesChange([{ id: nodeId, type: 'select', selected: false }]);
              }
            }}
            className={`lumen-node-hover-ui touch-none absolute top-1/2 right-full flex -translate-y-1/2 items-center pr-2.5 ${
              wireDrag.active
                ? showLeftDuringWire
                  ? 'pointer-events-auto'
                  : 'pointer-events-none opacity-0'
                : isSingleSelected || leftBranchOpen
                  ? 'pointer-events-auto'
                  : 'pointer-events-none group-hover:pointer-events-auto'
            }`}
          >
            <div
              className={`flex h-[22px] w-[22px] items-center justify-center rounded-[6px] border shadow-lm-sm transition-[opacity,translate,transform,background-color,border-color,color] duration-150 cursor-pointer active:cursor-grabbing ${
                wireDrag.active
                  ? showLeftDuringWire
                    ? 'translate-x-0 scale-110 border-accent bg-accent text-accent-fg opacity-100'
                    : 'opacity-0'
                  : leftBranchOpen
                    ? 'translate-x-0 border-accent bg-accent text-accent-fg opacity-100'
                    : isSingleSelected
                      ? 'translate-x-0 border-line-strong bg-elevated text-fg-muted opacity-100 hover:border-accent hover:text-accent'
                      : 'translate-x-1 border-line-strong bg-elevated text-fg-muted opacity-0 group-hover:translate-x-0 group-hover:opacity-100 hover:border-accent hover:text-accent'
              }`}
            >
              <Plus className="pointer-events-none h-3 w-3" strokeWidth={2} />
            </div>
          </div>
        )}
      </Handle>

      <Handle
        type="source"
        position={Position.Right}
        isConnectable={canConnect}
        style={{
          zIndex: 35,
          width: 1,
          height: 1,
          minWidth: 0,
          minHeight: 0,
          border: 'none',
          background: 'transparent',
          ...(canConnect ? {} : { pointerEvents: 'none' }),
        }}
        className="nodrag nopan !border-0 !bg-transparent"
      >
        {canConnect && (
          <div
            data-lumen-popover="right-branch"
            data-lumen-popover-node={nodeId}
            title={rightTitle}
            onPointerDown={(e) => {
              downPtRef.current = { x: e.clientX, y: e.clientY };
            }}
            onClick={(e) => {
              e.stopPropagation();
              const pt = downPtRef.current;
              downPtRef.current = null;
              if (pt && Math.hypot(e.clientX - pt.x, e.clientY - pt.y) >= 6) {
                return;
              }
              const nextOpen = !rightBranchOpen;
              setRightBranchOpen(nextOpen);
              setLeftBranchOpen(false);
              if (nextOpen && selected) {
                useCanvasStore
                  .getState()
                  .onNodesChange([{ id: nodeId, type: 'select', selected: false }]);
              }
            }}
            className={`lumen-node-hover-ui touch-none absolute top-1/2 left-full flex -translate-y-1/2 items-center pl-2.5 ${
              wireDrag.active
                ? showRightDuringWire
                  ? 'pointer-events-auto'
                  : 'pointer-events-none opacity-0'
                : isSingleSelected || rightBranchOpen
                  ? 'pointer-events-auto'
                  : 'pointer-events-none group-hover:pointer-events-auto'
            }`}
          >
            <div
              className={`flex h-[22px] w-[22px] items-center justify-center rounded-[6px] border shadow-lm-sm transition-[opacity,translate,transform,background-color,border-color,color] duration-150 cursor-pointer active:cursor-grabbing ${
                wireDrag.active
                  ? showRightDuringWire
                    ? 'translate-x-0 scale-110 border-accent bg-accent text-accent-fg opacity-100'
                    : 'opacity-0'
                  : rightBranchOpen
                    ? 'translate-x-0 border-accent bg-accent text-accent-fg opacity-100'
                    : isSingleSelected
                      ? 'translate-x-0 border-line-strong bg-elevated text-fg-muted opacity-100 hover:border-accent hover:text-accent'
                      : '-translate-x-1 border-line-strong bg-elevated text-fg-muted opacity-0 group-hover:translate-x-0 group-hover:opacity-100 hover:border-accent hover:text-accent'
              }`}
            >
              <Plus className="pointer-events-none h-3 w-3" strokeWidth={2} />
            </div>
          </div>
        )}
      </Handle>
    </>
  );
}

/**
 * Lightweight 1x1 invisible `<Handle>` anchors mounted ONLY inside Low-Zoom LOD cards (`zoom < 0.38`)
 * where `NodeSideBranchButtons` is unmounted, keeping all connected edges visible at every zoom level.
 */
export function NodeFlowHandles(_props: {
  nodeId?: string;
  hideTargetHandle?: boolean;
  targetDisabled?: boolean;
  darkBorderClass?: string;
}) {
  return (
    <>
      <Handle
        type="target"
        position={Position.Left}
        isConnectable={false}
        style={{
          width: 1,
          height: 1,
          minWidth: 0,
          minHeight: 0,
          border: 'none',
          background: 'transparent',
          pointerEvents: 'none',
        }}
        className="nodrag nopan !border-0 !bg-transparent"
      />
      <Handle
        type="source"
        position={Position.Right}
        isConnectable={false}
        style={{
          width: 1,
          height: 1,
          minWidth: 0,
          minHeight: 0,
          border: 'none',
          background: 'transparent',
          pointerEvents: 'none',
        }}
        className="nodrag nopan !border-0 !bg-transparent"
      />
    </>
  );
}
