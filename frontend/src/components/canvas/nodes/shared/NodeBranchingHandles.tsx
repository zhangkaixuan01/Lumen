import { Handle, NodeToolbar, Position, useStore } from '@xyflow/react';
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
  const branchUpstreamNode = useCanvasStore((s) => s.branchUpstreamNode);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  if (!canEditActiveCanvas) return null;

  return (
    <>
      <NodeToolbar
        isVisible={leftBranchOpen && !hideLeftBranch}
        position={Position.Left}
        align="center"
        offset={34}
        style={{ zIndex: 1030 }}
        className="nodrag nopan"
      >
        <div
          data-lumen-popover="left-branch"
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
                  branchUpstreamNode(nodeId, modality);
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

      <NodeToolbar
        isVisible={rightBranchOpen}
        position={Position.Right}
        align="center"
        offset={34}
        style={{ zIndex: 1030 }}
        className="nodrag nopan"
      >
        <div
          data-lumen-popover="right-branch"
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
                  branchDownstreamNode(nodeId, modality);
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
    </>
  );
}

export function NodeSideBranchButtons({
  nodeId,
  selected,
  isSingleSelected,
  leftBranchOpen,
  setLeftBranchOpen,
  rightBranchOpen,
  setRightBranchOpen,
  hideLeftBranch = false,
  leftTitle = '接入上游参考',
  rightTitle = '衍生下游节点',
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
  const connectionInProgress = useStore((s) => s.connection.inProgress);
  if (!canEditActiveCanvas) return null;
  return (
    <>
      {!hideLeftBranch && (
        <div
          className={`lumen-node-hover-ui nodrag absolute top-1/2 right-full z-30 flex -translate-y-1/2 items-center pr-2.5 ${
            connectionInProgress
              ? 'pointer-events-none opacity-0'
              : isSingleSelected || leftBranchOpen
                ? 'pointer-events-auto'
                : 'pointer-events-none group-hover:pointer-events-auto'
          }`}
        >
          <div
            className={`relative transition-[opacity,translate] duration-150 ${
              connectionInProgress
                ? 'pointer-events-none opacity-0'
                : isSingleSelected || leftBranchOpen
                  ? 'translate-x-0 opacity-100'
                  : 'translate-x-1 opacity-0 group-hover:translate-x-0 group-hover:opacity-100'
            }`}
          >
            <button
              type="button"
              data-lumen-popover="left-branch"
              onPointerDown={(e) => e.stopPropagation()}
              onMouseDown={(e) => e.stopPropagation()}
              onClick={(e) => {
                e.stopPropagation();
                const nextOpen = !leftBranchOpen;
                setLeftBranchOpen(nextOpen);
                setRightBranchOpen(false);
                if (nextOpen && selected) {
                  useCanvasStore
                    .getState()
                    .onNodesChange([{ id: nodeId, type: 'select', selected: false }]);
                }
              }}
              title={leftTitle}
              className={`flex h-[22px] w-[22px] items-center justify-center rounded-[6px] border shadow-lm-sm transition-colors cursor-pointer ${
                leftBranchOpen
                  ? 'border-accent bg-accent text-accent-fg'
                  : 'border-line-strong bg-elevated text-fg-muted hover:border-accent hover:text-accent'
              }`}
            >
              <Plus className="h-3 w-3" strokeWidth={2} />
            </button>
          </div>
        </div>
      )}

      <div
        className={`lumen-node-hover-ui nodrag absolute top-1/2 left-full z-30 flex -translate-y-1/2 items-center pl-2.5 ${
          connectionInProgress
            ? 'pointer-events-none opacity-0'
            : isSingleSelected || rightBranchOpen
              ? 'pointer-events-auto'
              : 'pointer-events-none group-hover:pointer-events-auto'
        }`}
      >
        <div
          className={`relative transition-[opacity,translate] duration-150 ${
            connectionInProgress
              ? 'pointer-events-none opacity-0'
              : isSingleSelected || rightBranchOpen
                ? 'translate-x-0 opacity-100'
                : '-translate-x-1 opacity-0 group-hover:translate-x-0 group-hover:opacity-100'
          }`}
        >
          <button
            type="button"
            data-lumen-popover="right-branch"
            onPointerDown={(e) => e.stopPropagation()}
            onMouseDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              const nextOpen = !rightBranchOpen;
              setRightBranchOpen(nextOpen);
              setLeftBranchOpen(false);
              if (nextOpen && selected) {
                useCanvasStore
                  .getState()
                  .onNodesChange([{ id: nodeId, type: 'select', selected: false }]);
              }
            }}
            title={rightTitle}
            className={`flex h-[22px] w-[22px] items-center justify-center rounded-[6px] border shadow-lm-sm transition-colors cursor-pointer ${
              rightBranchOpen
                ? 'border-accent bg-accent text-accent-fg'
                : 'border-line-strong bg-elevated text-fg-muted hover:border-accent hover:text-accent'
            }`}
          >
            <Plus className="h-3 w-3" strokeWidth={2} />
          </button>
        </div>
      </div>
    </>
  );
}

export function NodeFlowHandles({
  darkBorderClass = '',
}: {
  darkBorderClass?: string;
}) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const hasRefPickSession = useRuntimeStore((s) => Boolean(s.refPickSession));
  const canConnect = canEditActiveCanvas && !hasRefPickSession;
  const interactiveCls = canConnect
    ? "after:absolute after:-inset-1.5 after:content-[''] hover:!border-accent hover:!bg-accent"
    : '!pointer-events-none pointer-events-none';
  const handleStyle = canConnect
    ? { zIndex: 35 }
    : ({ zIndex: 35, pointerEvents: 'none' } as const);
  return (
    <>
      <Handle
        type="target"
        position={Position.Left}
        style={handleStyle}
        className={`!h-2 !w-2 !rounded-full !border-[1.5px] !border-[var(--lm-canvas-edge)] !bg-panel transition-colors ${interactiveCls} ${darkBorderClass}`}
      />
      <Handle
        type="source"
        position={Position.Right}
        style={handleStyle}
        className={`!h-2 !w-2 !rounded-full !border-[1.5px] !border-[var(--lm-canvas-edge)] !bg-panel transition-colors ${interactiveCls} ${darkBorderClass}`}
      />
    </>
  );
}
