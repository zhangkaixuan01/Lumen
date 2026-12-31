import { useCopy } from '@/lib/localeText';
import { scrollBehavior } from '@/lib/motion';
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
  busyLabel: string;
  isWaitingApproval: boolean;
  isBusy: boolean;
  lockedByAgent: boolean;
  isHoveredDraft: boolean;
} {
  const runtime = useRuntimeStore((s) => s.nodeRuntime[nodeId]);
  const isTaskAwaitingApproval = useRuntimeStore((s) => Boolean(s.awaitingApprovalNodeIds[nodeId]));
  const isHoveredDraft = useIsHoveredDraftNode(nodeId);
  const status: NodeStatus = runtime?.status ?? (hasOutput ? 'done' : 'idle');
  const busyLabel = status === 'queued' ? '排队中' : status === 'planning' ? '准备中'
    : runtime?.stage === '上传中' ? '上传中' : '生成中';
  const progress = status === 'generating' ? runtime?.progress ?? 0 : 0;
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
    busyLabel,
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
  const copy = useCopy();
  return (
    <span className="inline-flex items-center gap-1 rounded-[6px] border border-line-strong bg-panel px-1.5 py-0.5 text-caption font-medium text-fg-muted">
      <Clock className="h-2.5 w-2.5 shrink-0" strokeWidth={1.75} />
      <span>{copy('待确认', '待確認', 'Pending')}</span>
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
  const copy = useCopy();
  const flowNodeId = useNodeId();
  const resolvedNodeId = propNodeId ?? flowNodeId ?? undefined;
  const isHoveredDraft = useIsHoveredDraftNode(resolvedNodeId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  if (!canEditActiveCanvas) {
    if (hasContent) {
      return (
        <span
          className={`pointer-events-none absolute top-2 left-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-line-strong bg-panel px-2 py-1 text-caption font-medium text-fg-muted shadow-lm-sm ${
            isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
          }`}
        >
          <Clock className="h-3 w-3 shrink-0" strokeWidth={1.75} />
          <span>{copy('等待确认', '等待確認', 'Awaiting approval')}</span>
        </span>
      );
    }

    return (
      <div
        className={`pointer-events-none absolute inset-0 z-20 flex flex-col items-center justify-center gap-1.5 bg-panel px-3 text-center ${
          isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
        }`}
      >
        <span className="inline-flex items-center gap-1.5 rounded-[8px] border border-line-strong bg-panel px-2.5 py-1 text-caption font-medium text-fg">
          <Clock className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
          <span>{copy('等待确认', '等待確認', 'Awaiting approval')}</span>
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
          banner.scrollIntoView({ behavior: scrollBehavior(), block: 'nearest' });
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
        className={`nodrag absolute top-2 left-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-line-strong bg-panel px-2 py-1 text-caption font-medium text-fg shadow-lm-sm transition hover:bg-elevated cursor-pointer ${
          isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
        }`}
      >
        <Clock className="h-3 w-3 shrink-0" strokeWidth={1.75} />
        <span>{copy('待确认生成', '待確認生成', 'Review generation')}</span>
      </button>
    );
  }

  return (
    <button
      type="button"
      onClick={handleOpenApproval}
      className={`nodrag absolute inset-0 z-20 flex flex-col items-center justify-center gap-1.5 bg-panel px-3 text-center transition hover:bg-panel cursor-pointer ${
        isHoveredDraft ? 'ring-2 ring-warn/75 ring-offset-2' : ''
      }`}
    >
      <span className="inline-flex items-center gap-1.5 rounded-[8px] border border-line-strong bg-panel px-2.5 py-1 text-caption font-medium text-fg">
        <Clock className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
        <span>{copy('待确认生成', '待確認生成', 'Review generation')}</span>
      </span>
    </button>
  );
}
