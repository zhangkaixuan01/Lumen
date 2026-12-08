import { useNodeId } from '@xyflow/react';
import { Clock } from 'lucide-react';
import { useCanvasStore } from '@/store/useCanvasStore';
import {
  resolveThreadIdForRun,
  useRuntimeStore,
  type NodeRuntimeInfo,
} from '@/store/useRuntimeStore';
import type { NodeStatus } from '@/types/canvas';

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
} {
  const runtime = useRuntimeStore((s) => s.nodeRuntime[nodeId]);
  const isTaskAwaitingApproval = useRuntimeStore((s) =>
    s.taskBoard.some(
      (t) =>
        t.targetNodeId === nodeId &&
        Boolean(t.awaitingApproval) &&
        t.status !== 'completed' &&
        t.status !== 'cancelled' &&
        t.status !== 'failed',
    ),
  );
  const status: NodeStatus = runtime?.status ?? (hasOutput ? 'done' : 'idle');
  const progress = runtime?.progress ?? 0;
  const isWaitingApproval = status === 'needs_review' || isTaskAwaitingApproval;
  const isBusy =
    !isWaitingApproval &&
    (status === 'generating' || status === 'planning' || status === 'queued');
  const lockedByAgent = Boolean(runtime?.lockedByAgent);
  return { runtime, status, progress, isWaitingApproval, isBusy, lockedByAgent };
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

  const handleOpenApproval = (e: React.MouseEvent) => {
    e.stopPropagation();
    const rt = useRuntimeStore.getState();
    const cs = useCanvasStore.getState();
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
        className="nodrag absolute top-2 left-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-warn/35 bg-elevated/92 px-2 py-1 text-[11px] font-medium text-amber-800 shadow-lm-sm backdrop-blur-xs transition hover:bg-elevated dark:text-warn cursor-pointer"
      >
        <Clock className="h-3 w-3 shrink-0" strokeWidth={1.75} />
        <span>待确认生成</span>
      </button>
    );
  }

  return (
    <div
      onClick={handleOpenApproval}
      className="nodrag absolute inset-0 z-20 flex flex-col items-center justify-center gap-1.5 bg-warn/[0.05] px-3 text-center backdrop-blur-[1px] transition hover:bg-warn/[0.09] cursor-pointer"
    >
      <span className="inline-flex items-center gap-1.5 rounded-[8px] border border-warn/30 bg-warn/12 px-2.5 py-1 text-[12px] font-medium text-amber-800 dark:text-warn">
        <Clock className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
        <span>待确认生成</span>
      </span>
      <span className="text-[11px] text-fg-faint">
        在右侧 Agent 面板或底部提示栏确认后开始生成
      </span>
    </div>
  );
}
