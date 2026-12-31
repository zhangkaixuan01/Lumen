import { memo, useEffect, useState, type RefObject } from 'react';
import { useReactFlow } from '@xyflow/react';
import { Button } from '@/components/ui';
import { VIRTUALIZE_ABOVE } from '@/lib/flowGeometry';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { isRunTerminated, useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenNode } from '@/types/canvas';
import { canAutoFocus } from '@/hooks/canvasStream/viewport';
import { getLastCanvasInteractionAt } from '@/store/runtimeSession';
import { getCanvasEpoch } from '@/store/canvasSession';

export function computePureCanvasBottomClearancePx(stageEl: HTMLElement | null): number {
  if (useCanvasStore.getState().receptionOpen) return 0;
  const rt = useRuntimeStore.getState();
  const hasWaitingApproval =
    rt.activeRunStatus === 'waiting_approval' ||
    rt.composerBanner?.kind === 'waiting_approval' ||
    Object.values(rt.activeRunsByThread).some((r) => r.status === 'waiting_approval');
  const hasLivePill =
    Object.keys(useChatStreamStore.getState().streamingByThread).length > 0 ||
    Object.values(rt.activeRunsByThread).some(
      (r) =>
        r.status === 'running' ||
        r.status === 'planning' ||
        r.status === 'waiting_generation',
    );
  const hasPendingDeletes = rt.pendingConfirmations.some(
    (c) => c.status === 'pending' || c.status === 'executing',
  );
  const hasTallFloatingCard =
    Boolean(rt.floatingAgentCard) ||
    (hasWaitingApproval && !rt.waitingApprovalMinimized) ||
    hasPendingDeletes;
  if (!hasTallFloatingCard && !hasLivePill) return 0;

  const stageH = stageEl?.getBoundingClientRect().height || window.innerHeight;
  const stackEl =
    typeof document !== 'undefined'
      ? document.querySelector<HTMLElement>('[data-bottom-composer-stack="true"]')
      : null;
  const measuredStackH = stackEl ? Math.round(stackEl.getBoundingClientRect().height) : 0;
  const targetPx =
    measuredStackH > 0 ? measuredStackH + 96 : hasTallFloatingCard ? 280 : 156;
  return Math.min(Math.round(stageH * 0.56), Math.max(140, targetPx));
}

export function willSingleNodeOpenBottomParamDock(
  target: LumenNode | undefined,
  allNodes: readonly LumenNode[],
): boolean {
  if (!target || target.type !== 'mediaNode' || target.hidden) return false;
  const cs = useCanvasStore.getState();
  if (!cs.canEditActiveCanvas || target.data.locked) return false;
  const rt = useRuntimeStore.getState();
  if (rt.nodeRuntime[target.id]?.lockedByAgent) return false;
  const rawOut = target.data.output as Record<string, unknown> | undefined;
  const isUploaded = Boolean(
    target.data.params?.is_uploaded ||
      target.data.params?.source === 'upload' ||
      rawOut?.source === 'upload' ||
      rawOut?.is_uploaded,
  );
  if (isUploaded && target.data.modality !== 'text') return false;
  const hasTimelineSpec = Boolean(
    target.data.modality === 'video' &&
      ((target.data.timelineSpec && typeof target.data.timelineSpec === 'object') ||
        (target.data.params?.timeline_spec &&
          typeof target.data.params.timeline_spec === 'object')),
  );
  if (hasTimelineSpec) return false;

  let selectedMediaCount = 0;
  let selectedId = '';
  for (let i = 0; i < allNodes.length; i += 1) {
    const n = allNodes[i];
    if (n.selected && !n.hidden && n.type === 'mediaNode') {
      selectedMediaCount += 1;
      selectedId = n.id;
      if (selectedMediaCount > 1) return false;
    }
  }
  return selectedMediaCount === 0 || selectedId === target.id;
}

type Props = { stageRef: RefObject<HTMLElement | null>; maxZoom: number };

export const AgentViewportNavigation = memo(function AgentViewportNavigation({ stageRef, maxZoom }: Props) {
  const { fitView, getViewport, setViewport } = useReactFlow();
  const viewportFocusRequest = useRuntimeStore((s) => s.viewportFocusRequest);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const viewportSuggestion = useRuntimeStore((s) => s.viewportSuggestion);
  const setViewportSuggestion = useRuntimeStore((s) => s.setViewportSuggestion);
  const viewEpoch = useCanvasStore(getCanvasEpoch);
  const [returnView, setReturnView] = useState<ReturnType<typeof getViewport> | null>(null);
  const viewThread = useCanvasStore(s => s.activeThreadId);
  const viewRun = useRuntimeStore(s => viewThread ? s.activeRunsByThread[viewThread]?.runId : undefined);
  useEffect(() => { setReturnView(null); }, [viewEpoch, viewThread]);
  useEffect(() => {
    if ((viewportSuggestion?.threadId && viewThread && viewportSuggestion.threadId !== viewThread) ||
        (viewportSuggestion?.runId && viewRun && viewportSuggestion.runId !== viewRun)) {
      setViewportSuggestion(null);
    }
  }, [viewportSuggestion, viewThread, viewRun, setViewportSuggestion]);

  // Smoothly execute programmatic viewport focus requests (from agent.viewport auto-jump or panel chips)
  useEffect(() => {
    if (!viewportFocusRequest) return;
    const targetIds = viewportFocusRequest.nodeIds;
    let raf2 = 0;

    const raf1 = window.requestAnimationFrame(() => {
      raf2 = window.requestAnimationFrame(() => {
        const { threadId, agent } = viewportFocusRequest;
        const rt = useRuntimeStore.getState();
        if (viewEpoch !== getCanvasEpoch() || rt.viewportFocusRequest !== viewportFocusRequest) return;
        const nowRunning = threadId && rt.activeRunsByThread[threadId]?.runId;
        const currentThread = useCanvasStore.getState().activeThreadId;
        const expiredAuto = agent === 'auto' && (!threadId || threadId !== currentThread ||
          !nowRunning || nowRunning !== viewportFocusRequest.runId || isRunTerminated(nowRunning));
        if (expiredAuto || (threadId && currentThread && threadId !== currentThread) ||
            (viewportFocusRequest.runId && nowRunning && nowRunning !== viewportFocusRequest.runId)) {
          requestViewportFocus(null);
          return;
        }
        if (agent === 'auto' && !canAutoFocus(rt, Date.now() - getLastCanvasInteractionAt(), false)) {
          rt.setViewportSuggestion({ ...viewportFocusRequest, createdAt: Date.now() });
          requestViewportFocus(null);
          return;
        }
        if (targetIds && targetIds.length > 0) {
          const curNodes = useCanvasStore.getState().nodes;
          const existingIds = targetIds.filter((id) => curNodes.some((n) => n.id === id));
          if (existingIds.length > 0) {
            if (agent !== 'auto') rt.pauseFollowing();
            if (agent) {
              const initial = getViewport();
              setReturnView(old => old ?? initial);
            }
            const bottomPadPx = computePureCanvasBottomClearancePx(stageRef.current);
            let dockBottomPadPx = 0;
            if (existingIds.length === 1) {
              const focusedNode = curNodes.find((n) => n.id === existingIds[0]);
              if (willSingleNodeOpenBottomParamDock(focusedNode, curNodes)) {
                const stageH =
                  stageRef.current?.getBoundingClientRect().height || window.innerHeight;
                const topPadPx = Math.round(stageH * 0.12);
                // Asymmetric bottom padding yielding a +90px upward screen-space Y shift for ~220px parameter dock
                dockBottomPadPx = Math.min(
                  Math.round(stageH * 0.54),
                  Math.max(220, topPadPx + 180),
                );
              }
            }
            const effectiveBottomPadPx = Math.max(bottomPadPx, dockBottomPadPx);
            void fitView({
              nodes: existingIds.map((id) => ({ id })),
              includeHiddenNodes: true,
              padding:
                effectiveBottomPadPx > 0
                  ? { top: '12%', right: '14%', left: '14%', bottom: `${effectiveBottomPadPx}px` }
                  : 0.28,
              maxZoom,
              // A smooth long-distance flight zooms out beyond both endpoints,
              // briefly mounting hundreds of otherwise virtualized cards.
              interpolate: curNodes.length > VIRTUALIZE_ABOVE ? 'linear' : 'smooth',
              duration: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 420,
            });
          }
        }
        if (useRuntimeStore.getState().viewportFocusRequest === viewportFocusRequest) {
          requestViewportFocus(null);
        }
      });
    });
    return () => {
      window.cancelAnimationFrame(raf1);
      if (raf2) window.cancelAnimationFrame(raf2);
    };
  }, [viewportFocusRequest, requestViewportFocus, fitView, getViewport, viewEpoch, viewThread, stageRef, maxZoom]);

  // Auto-dismiss ignored viewport suggestion pill after 16s
  useEffect(() => {
    if (!viewportSuggestion) return;
    const stamped = viewportSuggestion.createdAt;
    const timer = window.setTimeout(() => {
      if (useRuntimeStore.getState().viewportSuggestion?.createdAt === stamped) {
        setViewportSuggestion(null);
      }
    }, 16000);
    return () => window.clearTimeout(timer);
  }, [viewportSuggestion, setViewportSuggestion]);

  if (!returnView) return null;
  return (
    <div className="absolute top-16 left-1/2 flex -translate-x-1/2 items-center rounded-lg bg-elevated shadow-lm-md"
      style={{ zIndex: LAYERS.CANVAS_FLOATING }}>
      <Button size="sm" variant="ghost" onClick={() => {
        if (viewEpoch === getCanvasEpoch()) {
          useRuntimeStore.getState().pauseFollowing();
          void setViewport(returnView, { duration: 0 });
        }
        setReturnView(null);
      }}>返回刚才位置</Button>
      <button className="px-2" aria-label="保留当前视角" onClick={() => setReturnView(null)}>×</button>
    </div>
  );
});
