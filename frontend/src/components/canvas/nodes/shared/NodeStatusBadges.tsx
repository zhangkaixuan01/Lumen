import { useEffect } from 'react';
import { useNodeId } from '@xyflow/react';
import { Clock } from 'lucide-react';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import {
  resolveThreadIdForRun,
  useRuntimeStore,
  type NodeRuntimeInfo,
} from '@/store/useRuntimeStore';
import type { NodeStatus } from '@/types/canvas';

const DRAFT_HOVER_RING_CLASSES = [
  'ring-2',
  'ring-warn/75',
  'ring-offset-2',
  'ring-offset-canvas',
  '!border-warn',
  'border-dashed',
] as const;

export function useIsHoveredDraftNode(nodeId?: string): boolean {
  return useRuntimeStore((s) => {
    if (!nodeId) return false;
    const ids = (s as unknown as { hoveredDraftNodeIds?: string[] }).hoveredDraftNodeIds;
    return Array.isArray(ids) && ids.includes(nodeId);
  });
}

export function useNodeApprovalState(
  nodeId: string,
  hasOutput: boolean,
): {
  runtime: NodeRuntimeInfo | undefined;
  status: NodeStatus;
  progress: number;
  isWaitingApproval: boolean;
  isBusy: boolean;
  lockedByAgent: boolean;
  isHoveredDraft: boolean;
} {
  const runtime = useRuntimeStore((s) => s.nodeRuntime[nodeId]);
  const isTaskAwaitingApproval = useRuntimeStore((s) => Boolean(s.awaitingApprovalNodeIds[nodeId]));
  const isHoveredDraft = useIsHoveredDraftNode(nodeId);
  const status: NodeStatus = runtime?.status ?? (hasOutput ? 'done' : 'idle');
  const progress = runtime?.progress ?? 0;
  const isWaitingApproval = status === 'needs_review' || isTaskAwaitingApproval;
  const isBusy =
    !isWaitingApproval &&
    (status === 'generating' || status === 'planning' || status === 'queued');
  const lockedByAgent = Boolean(runtime?.lockedByAgent);

  useEffect(() => {
    if (!isHoveredDraft || !nodeId || typeof document === 'undefined') return;
    const escaped =
      typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(nodeId)
        : nodeId.replace(/"/g, '\\"');
    const cardEl = document.querySelector<HTMLElement>(
      `.react-flow__node[data-id="${escaped}"] .lumen-node-card`,
    );
    if (!cardEl) return;
    cardEl.classList.add(...DRAFT_HOVER_RING_CLASSES);
    return () => {
      cardEl.classList.remove(...DRAFT_HOVER_RING_CLASSES);
    };
  }, [isHoveredDraft, nodeId]);

  return {
    runtime,
    status,
    progress,
    isWaitingApproval,
    isBusy,
    lockedByAgent,
    isHoveredDraft,
  };
}

const LEGACY_SUBAGENT_NAMES = new Set(['Sunny', 'Ruby', 'Olive', 'Echo']);

export function NodeHeaderAgentBadge({
  agentName,
  agentColor,
}: {
  agentName?: string;
  agentColor?: string;
}) {
  const agentAppearance = useCanvasStore((s) => s.canvasSettings.agent_appearance ?? 'character');
  if (!agentName) return null;
  const displayLabel = LEGACY_SUBAGENT_NAMES.has(agentName) ? 'Agent' : agentName;
  const dotColor = agentColor || 'var(--lm-accent)';

  if (agentAppearance === 'dot') {
    return (
      <span
        title={`由 ${displayLabel} 创建`}
        style={{ backgroundColor: dotColor }}
        className="h-2 w-2 shrink-0 rounded-full ring-1 ring-line-strong"
      />
    );
  }

  return (
    <span
      title={`由 ${displayLabel} 创建`}
      className="inline-flex max-w-[104px] shrink-0 items-center gap-1 rounded-[6px] border border-line bg-control px-1.5 py-0.5 text-[11px] font-medium text-fg-muted"
    >
      <span
        style={{ backgroundColor: dotColor }}
        className="h-1.5 w-1.5 shrink-0 rounded-full"
      />
      <span className="truncate">{displayLabel}</span>
    </span>
  );
}

export function NodeHeaderWaitingBadge() {
  return (
    <span className="inline-flex items-center gap-1 rounded-[6px] border border-warn/25 bg-warn/12 px-1.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-warn">
      <Clock className="h-2.5 w-2.5 shrink-0" strokeWidth={1.75} />
      <span>待确认</span>
    </span>
  );
}

export function NodeCardWaitingOverlay({
  hasContent,
  nodeId: propNodeId,
}: {
  hasContent: boolean;
  nodeId?: string;
}) {
  const flowNodeId = useNodeId();
  const resolvedNodeId = propNodeId ?? flowNodeId ?? undefined;
  const isHoveredDraft = useIsHoveredDraftNode(resolvedNodeId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  if (!canEditActiveCanvas) {
    if (hasContent) {
      return (
        <span
          className={`pointer-events-none absolute top-2 left-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-warn/35 bg-elevated/95 px-2 py-1 text-[11px] font-medium text-amber-800 shadow-lm-sm dark:text-warn ${
            isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
          }`}
        >
          <Clock className="h-3 w-3 shrink-0" strokeWidth={1.75} />
          <span>等待确认</span>
        </span>
      );
    }

    return (
      <div
        className={`pointer-events-none absolute inset-0 z-20 flex flex-col items-center justify-center gap-1.5 bg-panel/88 px-3 text-center ${
          isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
        }`}
      >
        <span className="inline-flex items-center gap-1.5 rounded-[8px] border border-warn/30 bg-warn/12 px-2.5 py-1 text-[12px] font-medium text-amber-800 dark:text-warn">
          <Clock className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
          <span>等待确认</span>
        </span>
      </div>
    );
  }

  const handleOpenApproval = (e: React.MouseEvent) => {
    e.stopPropagation();
    const rt = useRuntimeStore.getState();
    const cs = useCanvasStore.getState();

    // Select the pending node on the canvas so its bottom <NodeToolbar> parameter dock opens immediately
    if (resolvedNodeId) {
      const storeWithOptSetNodes = cs as unknown as {
        setNodes?: (updater: (nds: typeof cs.nodes) => typeof cs.nodes) => void;
      };
      if (typeof storeWithOptSetNodes.setNodes === 'function') {
        storeWithOptSetNodes.setNodes((nds) =>
          nds.map((n) =>
            n.selected === (n.id === resolvedNodeId)
              ? n
              : { ...n, selected: n.id === resolvedNodeId },
          ),
        );
      } else {
        runWithoutTemporalHistory(() => {
          useCanvasStore.setState((s) => ({
            nodes: s.nodes.map((n) =>
              n.selected === (n.id === resolvedNodeId)
                ? n
                : { ...n, selected: n.id === resolvedNodeId },
            ),
          }));
        });
      }
    }

    rt.setWaitingApprovalMinimized(false);

    const waitingTask = resolvedNodeId
      ? rt.taskBoard.find(
          (t) =>
            t.targetNodeId === resolvedNodeId &&
            (Boolean(t.awaitingApproval) || t.status === 'pending') &&
            t.status !== 'completed' &&
            t.status !== 'cancelled' &&
            t.status !== 'failed',
        )
      : rt.taskBoard.find((t) => Boolean(t.awaitingApproval));

    let targetTid = waitingTask?.threadId;
    if (!targetTid && waitingTask?.runId) {
      targetTid = resolveThreadIdForRun(waitingTask.runId);
    }
    if (!targetTid) {
      for (const [tid, info] of Object.entries(rt.activeRunsByThread)) {
        if (info.status === 'waiting_approval') {
          targetTid = tid;
          break;
        }
      }
    }
    if (targetTid) {
      cs.setActiveThreadId(targetTid);
    }
    if (!cs.receptionOpen) {
      cs.setReceptionOpen(true);
    }

    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => {
        const banner = document.querySelector<HTMLElement>('[data-approval-banner="true"]');
        if (banner) {
          banner.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          const focusBtn = banner.querySelector<HTMLElement>('button:not([disabled])');
          focusBtn?.focus({ preventScroll: true });
        } else {
          document.querySelector<HTMLTextAreaElement>('[data-reception-input]')?.focus();
        }
      });
    });
  };

  if (hasContent) {
    return (
      <button
        type="button"
        onClick={handleOpenApproval}
        className={`nodrag absolute top-2 left-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-warn/35 bg-elevated/95 px-2 py-1 text-[11px] font-medium text-amber-800 shadow-lm-sm transition hover:bg-elevated dark:text-warn cursor-pointer ${
          isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
        }`}
      >
        <Clock className="h-3 w-3 shrink-0" strokeWidth={1.75} />
        <span>待确认生成</span>
      </button>
    );
  }

  return (
    <div
      onClick={handleOpenApproval}
      className={`nodrag absolute inset-0 z-20 flex flex-col items-center justify-center gap-1.5 bg-panel/88 px-3 text-center transition hover:bg-panel/92 cursor-pointer ${
        isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
      }`}
    >
      <span className="inline-flex items-center gap-1.5 rounded-[8px] border border-warn/30 bg-warn/12 px-2.5 py-1 text-[12px] font-medium text-amber-800 dark:text-warn">
        <Clock className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
        <span>待确认生成</span>
      </span>
      <span className="text-[11px] text-fg-faint">
        点击卡片可在下方微调参数，或在右侧面板确认生成
      </span>
    </div>
  );
}
