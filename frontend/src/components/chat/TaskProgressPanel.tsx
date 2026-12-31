import { useCopy } from '@/lib/localeText';
import { shortcut } from '@/lib/canvasShortcuts';
import { historicalStepSummary } from './chatHelpers';
import { useGenerationNow } from '@/hooks/useGenerationNow';
import { elapsedSeconds, hasOtherLiveTask } from '@/lib/taskProgress';
import { memo, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import {
  AlertCircle,
  ArrowUpRight,
  Brain,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  CornerUpLeft,
  Download,
  Eye,
  Loader2,
  Plug,
  RefreshCw,
  Settings,
  Sparkles,
  Square,
  Trash2,
  Undo2,
  X,
} from 'lucide-react';
import { cancelTaskItemApi, forceStopRunApi } from '@/api/canvasElements';
import {
  InlineWaitingApprovalBanner,
  type SelectiveApproveOptions,
} from '@/components/chat/ApprovalCards';
import { activityParts, revertLabel, formatCostCny, generationOutcomeParts } from '@/components/chat/chatHelpers';
import type { SendPromptOptions } from '@/components/chat/ChatMessageCard';
import { CandidateComparisonCard } from '@/components/chat/CandidateComparisonCard';
import { CreativeSpecsCard } from '@/components/chat/CreativeSpecsCard';
import { DeliverablesShowcaseCard } from '@/components/chat/DeliverablesShowcaseCard';
import { AssistantReplyBody } from '@/components/common/AssistantReplyBody';
import {
  getShortNodeModelLabel,
  isHappyWanVideoModel,
  isWan30VideoModel,
} from '@/config/models';
import { isDerivedEdge } from '@/lib/connectionValidator';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import type { StreamingThreadState } from '@/store/useChatStreamStore';
import {
  buildFallbackStyleRefs,
  type NodeRuntimeInfo,
  type QueuedSteerItem,
  type SettingsSection,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type {
  AgentClientAction,
  AgentCostState,
  EntityLinkItem,
  FloatingAgentReplyState,
  LumenNode,
  NodeStatus,
  TaskBoardItem,
} from '@/types/canvas';

const VALID_TERMINAL_NODE_STATUSES = new Set<NodeStatus>([
  'idle',
  'done',
  'failed',
  'needs_review',
]);

export function formatQueuedSteerLabel(
  steer: Pick<QueuedSteerItem, 'content' | 'styleRefs' | 'styleTitles' | 'styleCardIds'>,
): string {
  const trimmed = (steer.content || '').trim();
  if (trimmed) {
    return `「${trimmed}」`;
  }
  const titles: string[] = [];
  if (steer.styleRefs && steer.styleRefs.length > 0) {
    for (const r of steer.styleRefs) {
      const t = (r?.title || '').trim();
      if (t && !titles.includes(t)) titles.push(t);
    }
  }
  if (titles.length === 0 && steer.styleTitles && steer.styleTitles.length > 0) {
    for (const rawT of steer.styleTitles) {
      const t = (rawT || '').trim();
      if (t && !titles.includes(t)) titles.push(t);
    }
  }
  if (titles.length === 0 && steer.styleCardIds && steer.styleCardIds.length > 0) {
    for (const r of buildFallbackStyleRefs(steer.styleCardIds, steer.styleTitles)) {
      const t = (r.title || '').trim();
      if (t && !titles.includes(t)) titles.push(t);
    }
  }
  if (titles.length > 0) {
    return `风格：${titles.join('、')}`;
  }
  return '附带参考素材';
}

function inferResetNodeStatusFromCanvas(nodeId: string): 'done' | 'idle' {
  const node = useCanvasStore
    .getState()
    .nodes.find((n) => n.id === nodeId && n.type === 'mediaNode');
  if (!node || node.type !== 'mediaNode') return 'idle';
  const out = node.data.output;
  const hasOutput = Boolean(
    out?.url || (typeof out?.text === 'string' && out.text.trim().length > 0),
  );
  return hasOutput ? 'done' : 'idle';
}

function formatElapsedMmSs(elapsedSec: number): string {
  const safe = Math.max(0, Math.floor(elapsedSec));
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function normalizeEllipsis(text: string): string {
  if (!text) return text;
  return text
    .replace(/\.+…/g, '…')
    .replace(/…+\.+/g, '…')
    .replace(/…{2,}/g, '…');
}

function resolveStageText(
  task: TaskBoardItem,
  nodeRt: NodeRuntimeInfo | undefined,
  effectiveProgress: number,
): string {
  const isNodeLive = nodeRt?.status === 'generating' || nodeRt?.status === 'queued';
  const raw =
    task.stage?.trim() ||
    task.statusMessage?.trim() ||
    (isNodeLive ? nodeRt?.stage?.trim() || nodeRt?.message?.trim() : '') ||
    '';
  if (raw) {
    const cleaned = normalizeEllipsis(raw);
    return cleaned.length > 18
      ? `${cleaned.slice(0, 18).replace(/[.…]+$/g, '')}…`
      : cleaned;
  }
  if (task.status === 'ready') return '排队中';
  if (task.status === 'running') {
    return effectiveProgress <= 25 ? '排队中' : '渲染中';
  }
  return '';
}

function isVideoTaskItem(task: TaskBoardItem): boolean {
  if (task.modality === 'video') return true;
  if (!task.targetNodeId) return false;
  const found = useCanvasStore
    .getState()
    .nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode');
  return Boolean(found && found.type === 'mediaNode' && found.data.modality === 'video');
}

function hasNonEmptyMediaParam(raw: unknown): boolean {
  if (typeof raw === 'string') return raw.trim().length > 0;
  if (Array.isArray(raw)) return raw.length > 0;
  return false;
}

function countMediaParamList(raw: unknown): number {
  if (typeof raw === 'string') return raw.trim().length > 0 ? 1 : 0;
  if (Array.isArray(raw)) return raw.filter(Boolean).length;
  return 0;
}

function resolveTaskShortModelLabel(task: TaskBoardItem): string {
  const cvs = useCanvasStore.getState();
  const targetNode = task.targetNodeId
    ? cvs.nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode')
    : undefined;
  const rawMod =
    task.modality ??
    (targetNode && targetNode.type === 'mediaNode' ? targetNode.data.modality : undefined);
  const rawModel =
    task.modelSpec ||
    (targetNode && targetNode.type === 'mediaNode' ? targetNode.data.model : '') ||
    '';
  if (
    !rawModel ||
    (rawMod !== 'image' && rawMod !== 'video' && rawMod !== 'audio' && rawMod !== 'text')
  ) {
    return '';
  }
  return getShortNodeModelLabel(rawMod, rawModel);
}

function resolveHeavyVideoDurationHint(task: TaskBoardItem): string | null {
  if (!isVideoTaskItem(task)) return null;
  const cvs = useCanvasStore.getState();
  const targetNode = task.targetNodeId
    ? cvs.nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode')
    : undefined;
  const modelSpec =
    task.modelSpec || (targetNode && targetNode.type === 'mediaNode' ? targetNode.data.model : '');
  if (!isHappyWanVideoModel(modelSpec) && !isWan30VideoModel(modelSpec)) return null;

  const mergedParams: Record<string, unknown> = {
    ...(targetNode && targetNode.type === 'mediaNode' ? (targetNode.data.params ?? {}) : {}),
    ...(task.params ?? {}),
  };
  let audioRefs =
    countMediaParamList(mergedParams.reference_audios) +
    countMediaParamList(mergedParams.reference_audio_urls) +
    (hasNonEmptyMediaParam(mergedParams.audio_url) ||
    hasNonEmptyMediaParam(mergedParams.reference_audio_url) ||
    hasNonEmptyMediaParam(mergedParams.driving_audio_url)
      ? 1
      : 0);
  let videoRefs =
    countMediaParamList(mergedParams.reference_videos) +
    (hasNonEmptyMediaParam(mergedParams.reference_video_url) ? 1 : 0);
  let imageRefs = Math.max(
    countMediaParamList(mergedParams.reference_images),
    countMediaParamList(mergedParams.reference_image_urls),
    hasNonEmptyMediaParam(mergedParams.reference_image_url) ? 1 : 0,
  );

  if (task.targetNodeId) {
    const nodeById = new Map(cvs.nodes.map((n) => [n.id, n]));
    let edgeAudio = 0;
    let edgeVideo = 0;
    let edgeImage = 0;
    for (const e of cvs.edges) {
      if (e.target !== task.targetNodeId || isDerivedEdge(e)) continue;
      const slot = typeof e.data?.slot === 'string' ? e.data.slot : '';
      const src = nodeById.get(e.source);
      const srcMod = src && src.type === 'mediaNode' ? src.data.modality : undefined;
      if (slot === 'audio_drive' || srcMod === 'audio') edgeAudio += 1;
      else if (slot === 'video_ref' || srcMod === 'video') edgeVideo += 1;
      else if (srcMod === 'image' && slot !== 'first_frame' && slot !== 'last_frame') {
        edgeImage += 1;
      }
    }
    audioRefs = Math.max(audioRefs, edgeAudio);
    videoRefs = Math.max(videoRefs, edgeVideo);
    imageRefs = Math.max(imageRefs, edgeImage);
  }

  if (!(audioRefs > 0 || videoRefs > 0 || imageRefs + videoRefs + audioRefs > 1)) {
    return null;
  }
  const modelLabel = getShortNodeModelLabel('video', modelSpec) || '百炼视频';
  return `${modelLabel} 音频驱动或多参考视频通常需 3–5 分钟`;
}

export const ClientActionButtons = memo(function ClientActionButtons({
  actions,
  keyPrefix,
  downloadingActionKey,
  onClientAction,
  variant = 'drawer',
  readOnly = false,
}: {
  actions: AgentClientAction[];
  keyPrefix: string;
  downloadingActionKey: string | null;
  onClientAction: (act: AgentClientAction, key: string) => void;
  variant?: 'drawer' | 'floating';
  readOnly?: boolean;
}) {
  const pillActions = (actions ?? []).filter((act) => {
    const actionName = String(act.action);
    if (
      actionName === 'ask_specs' ||
      actionName === 'present_deliverables' ||
      actionName === 'compare_candidates'
    ) {
      return false;
    }
    if (
      readOnly &&
      (actionName === 'open_settings' ||
        actionName === 'retry_failed' ||
        actionName === 'auto_layout' ||
        Boolean(act.label && act.label.includes('调整预算')))
    ) {
      return false;
    }
    return true;
  });
  if (pillActions.length === 0) return null;

  return (
    <div className={variant === 'floating' ? 'flex flex-wrap gap-2 pt-0.5' : 'flex flex-wrap gap-2 pt-1'}>
      {pillActions.map((act, aIdx) => {
        const aKey = `${keyPrefix}_${act.action}_${aIdx}`;
        const isBusy = downloadingActionKey === aKey;
        const Icon =
          act.action === 'download_zip'
            ? Download
            : act.action === 'open_preview'
              ? Eye
              : Settings;
        return (
          <button
            key={aKey}
            type="button"
            disabled={isBusy}
            onClick={() => onClientAction(act, aKey)}
            className="inline-flex h-7 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
          >
            {isBusy ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Icon className="h-3.5 w-3.5 opacity-80" strokeWidth={1.75} />
            )}
            <span>{act.label}</span>
          </button>
        );
      })}
    </div>
  );
});

export function LiveStreamProgressCard({
  threadRunStatus,
  threadRunId,
  activeStream,
  activeRunCost,
  liveCostWarn,
  liveThinkingOpen,
  onToggleLiveThinking,
  showTaskBoardInCurrent,
  approvingRunId,
  rejectingRunId,
  onApproveRun,
  onRejectRun,
  nodesById,
  nodesByTitle,
  onFocusNode,
  onPreviewNode,
  onSendPrompt,
  onOpenSettings,
  visibleQueuedSteers,
  busySteerId,
  onRecallSteer,
  onRemoveSteer,
  renderLiveClientActions,
  readOnly = false,
}: {
  threadRunStatus: string | null;
  threadRunId: string | null;
  activeStream?: StreamingThreadState;
  activeRunCost?: AgentCostState;
  liveCostWarn: boolean;
  liveThinkingOpen: boolean;
  onToggleLiveThinking: () => void;
  showTaskBoardInCurrent: boolean;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onApproveRun: (runId: string, opts?: SelectiveApproveOptions) => void;
  onRejectRun: (runId: string, taskIds: string[]) => void;
  nodesById?: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode?: (nodeId: string) => void;
  onSendPrompt?: (
    text: string,
    explicitNodeIds?: string[],
    opts?: SendPromptOptions,
  ) => Promise<boolean | void> | boolean | void;
  onOpenSettings: (section: SettingsSection) => void;
  visibleQueuedSteers: QueuedSteerItem[];
  busySteerId?: string | null;
  onRecallSteer?: (steer: QueuedSteerItem) => void;
  onRemoveSteer?: (steer: QueuedSteerItem) => void;
  renderLiveClientActions: () => ReactNode;
  readOnly?: boolean;
}) {
  const copy = useCopy();
  const fallbackNodesById = useMemo(() => {
    if (nodesById) return nodesById;
    const map = new Map<string, LumenNode>();
    for (const nd of nodesByTitle.values()) {
      map.set(nd.id, nd);
    }
    return map;
  }, [nodesById, nodesByTitle]);

  const liveRichActions = useMemo(
    () =>
      (activeStream?.clientActions ?? []).filter(
        (a) =>
          a.action === 'ask_specs' ||
          a.action === 'present_deliverables' ||
          a.action === 'compare_candidates',
      ),
    [activeStream?.clientActions],
  );

  const visibleLiveSteps = useMemo(() => {
    const raw = activeStream?.steps ?? [];
    if (raw.length <= 1) return raw;
    const deduped: typeof raw = [];
    for (const st of raw) {
      const prev = deduped[deduped.length - 1];
      const curSummary = (st.summary ?? '').trim();
      const prevSummary = prev ? (prev.summary ?? '').trim() : '';
      if (
        prev &&
        curSummary === '正在准备界面快捷操作' &&
        prevSummary === '正在准备界面快捷操作'
      ) {
        const mergedNodeIds = Array.from(new Set([...prev.nodeIds, ...st.nodeIds]));
        deduped[deduped.length - 1] = {
          ...st,
          nodeIds: mergedNodeIds,
        };
      } else {
        deduped.push(st);
      }
    }
    return deduped;
  }, [activeStream?.steps]);

  const latestVisibleSteer =
    visibleQueuedSteers.length > 0
      ? visibleQueuedSteers[visibleQueuedSteers.length - 1]
      : null;
  const steerReplyText = latestVisibleSteer
    ? latestVisibleSteer.content.trim() || formatQueuedSteerLabel(latestVisibleSteer)
    : null;
  const activeRunningStep = visibleLiveSteps.length
    ? [...visibleLiveSteps].reverse().find((s) => s.status === 'running')
    : undefined;
  const [liveStepsExpanded, setLiveStepsExpanded] = useState(false);
  useEffect(() => {
    setLiveStepsExpanded(false);
  }, [threadRunId]);

  const canCollapseLiveSteps = visibleLiveSteps.length > 5;
  const displayedLiveSteps =
    canCollapseLiveSteps && !liveStepsExpanded
      ? visibleLiveSteps.slice(-3)
      : visibleLiveSteps;
  const displayedStepOffset = visibleLiveSteps.length - displayedLiveSteps.length;
  const hiddenErrorCount =
    canCollapseLiveSteps && !liveStepsExpanded
      ? visibleLiveSteps.slice(0, displayedStepOffset).filter((s) => s.status === 'error').length
      : 0;
  return (
    <div className="lumen-anim-msg space-y-3">
      {/* Status + Live Cost Badge Row */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-[13px] text-fg-muted">
          {threadRunStatus === 'waiting_approval' ? (
            <Clock className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
          ) : (
            <Loader2 className="h-4 w-4 shrink-0 animate-spin text-accent" strokeWidth={1.75} />
          )}
          <span className="font-medium text-fg">
            {threadRunStatus === 'waiting_approval'
              ? copy('等待确认', '等待確認', 'Awaiting approval')
              : threadRunStatus === 'waiting_generation' || activeStream?.waitingGeneration
                ? '等待生成完成后继续审片'
                : activeStream?.text
                  ? '正在回复...'
                  : activeRunningStep?.tool === 'mcp_call'
                    ? '正在调用外部连接器...'
                    : activeStream?.steps.length
                      ? '正在执行画布操作...'
                      : '正在思考与调度...'}
          </span>
        </div>

        {activeRunCost && (activeRunCost.spentCny > 0 || activeRunCost.reservedCny || activeRunCost.hasUnpriced) && (
          <div className="flex items-center gap-1.5">
            <span
              title={
                activeRunCost.hasUnpriced
                  ? '部分未知模型费用未计入估算'
                  : activeRunCost.budgetCny
                    ? `预算上限 ¥${formatCostCny(activeRunCost.budgetCny)}`
                    : '本次任务实时预估花费'
              }
              className={`rounded-[6px] border px-2 py-0.5 font-mono text-[11px] font-medium tabular-nums ${
                liveCostWarn
                  ? 'border-warn/30 bg-warn/12 text-warn'
                  : 'border-line bg-control text-fg-muted'
              }`}
            >
              {activeRunCost.costBasis === 'exact_usage' ? '已核算' : '约'} ¥{formatCostCny(activeRunCost.spentCny)}
              {activeRunCost.reservedCny ? ` + 预留 ¥${formatCostCny(activeRunCost.reservedCny)}` : ''}
              {activeRunCost.budgetCny ? ` / ¥${formatCostCny(activeRunCost.budgetCny)}` : ''}
              {activeRunCost.hasUnpriced ? '*' : ''}
            </span>
            {!readOnly && liveCostWarn && (
              <button
                type="button"
                onClick={() => onOpenSettings('preferences')}
                className="text-[11px] font-medium text-warn hover:underline cursor-pointer"
              >
                调整预算
              </button>
            )}
          </div>
        )}
      </div>

      {/* Collapsible Real-Time Thinking Stream */}
      {activeStream?.thinking && (
        <div>
          <button
            type="button"
            onClick={onToggleLiveThinking}
            className="inline-flex items-center gap-1.5 text-[12px] text-fg-muted hover:text-fg cursor-pointer"
          >
            <span className="h-1.5 w-1.5 rounded-full bg-accent animate-pulse" />
            <span>思考过程</span>
            {liveThinkingOpen ? (
              <ChevronDown className="h-3.5 w-3.5" strokeWidth={1.75} />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" strokeWidth={1.75} />
            )}
          </button>
          <div
            className={`grid transition-[grid-template-rows,opacity,margin] duration-180 ease-out ${
              liveThinkingOpen
                ? 'mt-1.5 grid-rows-[1fr] opacity-100'
                : 'mt-0 grid-rows-[0fr] opacity-0'
            }`}
          >
            <div className="overflow-hidden">
              <div className="max-h-36 overflow-y-auto border-l-2 border-line-strong pl-3 text-[12px] leading-relaxed whitespace-pre-wrap text-fg-muted">
                {activeStream.thinking}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Live Animated agent.step Checklist */}
      {visibleLiveSteps.length > 0 && (
        <div className="space-y-1.5 rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
          {canCollapseLiveSteps && (
            <button
              type="button"
              aria-expanded={liveStepsExpanded}
              onClick={() => setLiveStepsExpanded((v) => !v)}
              className="mb-1 inline-flex w-full items-center justify-between gap-1.5 rounded-[7px] border border-line bg-control/65 px-2.5 py-1 text-left text-[11.5px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
            >
              <span className="flex min-w-0 items-center gap-1.5">
                <span className="truncate">
                  已执行 {visibleLiveSteps.length} 步
                </span>
                {!liveStepsExpanded && hiddenErrorCount > 0 && (
                  <span className="shrink-0 rounded-[5px] border border-danger/30 bg-danger/10 px-1.5 py-0.5 text-[10.5px] font-medium text-danger tabular-nums">
                    含 {hiddenErrorCount} 步异常
                  </span>
                )}
              </span>
              {liveStepsExpanded ? (
                <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-75" strokeWidth={1.75} />
              ) : (
                <ChevronRight className="h-3.5 w-3.5 shrink-0 opacity-75" strokeWidth={1.75} />
              )}
            </button>
          )}
          {displayedLiveSteps.map((st, sIdx) => {
            const origIdx = displayedStepOffset + sIdx;
            const isRunning = st.status === 'running';
            const isMcpStep =
              st.tool === 'mcp_call' ||
              st.summary.startsWith('等待确认外部写入') ||
              st.summary.startsWith('调用外部连接器') ||
              st.summary.startsWith('已确认调用外部连接器') ||
              st.summary.startsWith('已取消外部连接器');
            const isWaitingExternalWrite = st.summary.startsWith('等待确认外部写入');
            return (
              <div
                key={`live_st_${st.step}_${origIdx}`}
                className="flex items-start justify-between gap-2 text-[12px]"
              >
                <div className="flex min-w-0 items-start gap-2">
                  {isRunning ? (
                    <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                  ) : st.status === 'error' ? (
                    <AlertCircle
                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-danger"
                      strokeWidth={1.75}
                    />
                  ) : isWaitingExternalWrite ? (
                    <Clock
                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warn"
                      strokeWidth={1.75}
                    />
                  ) : (
                    <Check
                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-ok"
                      strokeWidth={2}
                    />
                  )}
                  {isMcpStep && (
                    <span
                      title="外部连接器 (MCP)"
                      className="mt-0.5 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] border border-accent/25 bg-accent/10 text-accent"
                    >
                      <Plug className="h-2.5 w-2.5" strokeWidth={1.85} />
                    </span>
                  )}
                  <span
                    className={`min-w-0 leading-relaxed ${
                      isRunning ? 'font-medium text-fg' : 'text-fg-muted'
                    }`}
                  >
                    {normalizeEllipsis(isRunning ? st.summary : historicalStepSummary(st.summary))}
                  </span>
                </div>
                {st.nodeIds.length > 0 && fallbackNodesById.has(st.nodeIds[0]) && (
                  <button
                    type="button"
                    onClick={() => onFocusNode(st.nodeIds[0])}
                    className="shrink-0 rounded-[6px] border border-line bg-control px-1.5 py-0.5 text-[11px] font-medium text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    查看
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* waiting_generation Notice */}
      {(threadRunStatus === 'waiting_generation' || activeStream?.waitingGeneration) &&
        activeStream?.waitingGeneration?.titles &&
        activeStream.waitingGeneration.titles.length > 0 && (
          <div className="flex items-center gap-2 rounded-[8px] border border-warn/25 bg-warn/10 px-3 py-2 text-[11px] text-fg-muted">
            <Clock className="h-3.5 w-3.5 shrink-0 animate-pulse text-warn" strokeWidth={1.75} />
            <span className="min-w-0 flex-1 truncate">
              进行中：
              {activeStream.waitingGeneration.titles
                .map((t) => normalizeEllipsis(t.trim() || '生成任务'))
                .join('、')}
            </span>
          </div>
        )}

      {/* waiting_approval Notice */}
      {!showTaskBoardInCurrent && threadRunStatus === 'waiting_approval' && threadRunId && (
        <InlineWaitingApprovalBanner
          runId={threadRunId}
          approvingRunId={approvingRunId}
          rejectingRunId={rejectingRunId}
          onApprove={onApproveRun}
          onReject={onRejectRun}
          onFocusNode={onFocusNode}
          readOnly={readOnly}
        />
      )}

      {/* Real-Time Typewriter Text */}
      {activeStream?.text && (
        <AssistantReplyBody
          text={activeStream.text}
          nodesByTitle={nodesByTitle}
          nodesById={fallbackNodesById}
          onFocusNode={onFocusNode}
          streamingCursor
        />
      )}

      {/* Live Co-Creation Rich Cards (CreativeSpecsCard / CandidateComparisonCard / DeliverablesShowcaseCard) */}
      {liveRichActions.length > 0 && (
        <div className="space-y-2.5">
          {liveRichActions.map((act, rIdx) =>
            act.action === 'ask_specs' ? (
              <CreativeSpecsCard
                key={`live_specs_${act.label ?? ''}_${rIdx}`}
                action={act}
                isLastMessage
                isRunBusy={false}
                readOnly={readOnly}
                nextMessageContent={steerReplyText}
                onSendPrompt={onSendPrompt ?? (() => {})}
              />
            ) : act.action === 'compare_candidates' ? (
              <CandidateComparisonCard
                key={`live_cmp_${act.label ?? ''}_${rIdx}`}
                action={act}
                nodesById={fallbackNodesById}
                isRunBusy={false}
                readOnly={readOnly}
                nextMessageContent={steerReplyText}
                onFocusNode={onFocusNode}
                onPreviewNode={onPreviewNode ?? onFocusNode}
                onSendPrompt={onSendPrompt ?? (() => {})}
              />
            ) : (
              <DeliverablesShowcaseCard
                key={`live_deliv_${act.label ?? ''}_${rIdx}`}
                action={act}
                nodesById={fallbackNodesById}
                onFocusNode={onFocusNode}
                onPreviewNode={onPreviewNode ?? onFocusNode}
              />
            ),
          )}
        </div>
      )}

      {/* Live Client Actions */}
      {activeStream?.clientActions &&
        activeStream.clientActions.length > 0 &&
        renderLiveClientActions()}

      {/* Live Follow-Up Suggestion Chips during waiting_approval / waiting_generation */}
      {!readOnly &&
        onSendPrompt &&
        (threadRunStatus === 'waiting_approval' ||
          threadRunStatus === 'waiting_generation' ||
          Boolean(activeStream?.waitingGeneration)) &&
        !activeStream?.clientActions?.some(
          (a) => a.action === 'ask_specs' || a.action === 'compare_candidates',
        ) &&
        activeStream?.suggestions &&
        activeStream.suggestions.length > 0 && (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {activeStream.suggestions.map((sug, sIdx) => (
              <button
                key={`live_sug_${sIdx}`}
                type="button"
                onClick={() => onSendPrompt(sug)}
                className="rounded-[6px] border border-line bg-control px-2.5 py-1 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
              >
                {sug}
              </button>
            ))}
          </div>
        )}

      {/* Queued Mid-Run Steer Badges */}
      {visibleQueuedSteers.length > 0 && (
        <div className="space-y-1.5">
          {visibleQueuedSteers.map((steer) => {
            const isSteerBusy = busySteerId === steer.id;
            return (
              <div
                key={steer.id}
                className="group/steer flex items-center justify-between gap-2 rounded-[8px] border border-line bg-control px-3 py-1.5 text-[12px] text-fg-muted"
              >
                <div className="flex min-w-0 flex-1 items-center gap-2">
                  <Clock className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
                  <span className="shrink-0 font-medium text-fg-muted">已排队</span>
                  <span className="truncate text-fg">{formatQueuedSteerLabel(steer)}</span>
                </div>

                {!readOnly && (onRecallSteer || onRemoveSteer) && (
                  <div className="flex shrink-0 items-center gap-1 opacity-85 transition-opacity group-hover/steer:opacity-100">
                    {isSteerBusy ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-fg-muted" />
                    ) : (
                      <>
                        {onRecallSteer && (
                          <button
                            type="button"
                            title="撤回编辑"
                            aria-label="撤回编辑"
                            onClick={() => onRecallSteer(steer)}
                            className="inline-flex h-6 items-center gap-1 rounded-[6px] px-1.5 text-[11px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                          >
                            <CornerUpLeft className="h-3 w-3" strokeWidth={1.75} />
                            <span>撤回编辑</span>
                          </button>
                        )}
                        {onRemoveSteer && (
                          <button
                            type="button"
                            title="移除插话"
                            aria-label="移除插话"
                            onClick={() => onRemoveSteer(steer)}
                            className="flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-muted transition-colors hover:bg-danger/12 hover:text-danger cursor-pointer"
                          >
                            <Trash2 className="h-3 w-3" strokeWidth={1.75} />
                          </button>
                        )}
                      </>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// Subscribe to just the availability of this card. Results can be opened
// while the Agent is still checking the media or streaming its final reply.
function TaskResultPreview({ nodeId, title }: { nodeId: string; title: string }) {
  const canPreview = useCanvasStore((s) => {
    const node = s.nodes.find((n) => n.id === nodeId);
    return node?.type === 'mediaNode' &&
      (node.data.modality === 'image' || node.data.modality === 'video') &&
      Boolean(node.data.output?.url);
  });
  if (!canPreview) return null;
  return (
    <button
      type="button"
      aria-label={`预览「${title}」当前主版本`}
      title="预览当前主版本，可下载或对比已有版本"
      className="rounded px-1 py-0.5 text-[11px] font-medium text-accent hover:bg-control cursor-pointer"
      onClick={(e) => {
        e.stopPropagation();
        useRuntimeStore.getState().openFullscreenNode(nodeId, false);
      }}
    >
      预览
    </button>
  );
}

export const TaskBoardPanel = memo(function TaskBoardPanel({
  title,
  tasks,
  backgroundLandingTasks,
  canvasId,
  isRunBusy,
  threadRunStatus,
  threadRunId,
  approvingRunId,
  rejectingRunId,
  onStopRun,
  onSelectTask,
  onSwitchEngineRetry,
  onApproveRun,
  onRejectRun,
  readOnly = false,
}: {
  title: string;
  tasks: TaskBoardItem[];
  backgroundLandingTasks?: TaskBoardItem[];
  canvasId?: string | null;
  isRunBusy: boolean;
  threadRunStatus: string | null;
  threadRunId: string | null;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onStopRun: () => void;
  onSelectTask: (task: TaskBoardItem) => void;
  onSwitchEngineRetry?: (task: TaskBoardItem) => void;
  onApproveRun: (runId: string, opts?: SelectiveApproveOptions) => void;
  onRejectRun: (runId: string, taskIds: string[]) => void;
  readOnly?: boolean;
}) {
  const nodeRuntime = useRuntimeStore((s) => s.nodeRuntime);
  const storeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const effectiveCanvasId = canvasId ?? storeCanvasId;

  const { activeTasks, bgLandingTasks } = useMemo(() => {
    if (backgroundLandingTasks !== undefined) {
      return {
        activeTasks: tasks,
        bgLandingTasks: backgroundLandingTasks,
      };
    }
    const active: TaskBoardItem[] = [];
    const bgLanding: TaskBoardItem[] = [];
    for (const tk of tasks) {
      const isLiveLanding =
        Boolean(tk.gracefulLanding) && (tk.status === 'running' || tk.status === 'ready');
      const isFromOlderRun = Boolean(
        tk.runId && (!isRunBusy || (threadRunId && tk.runId !== threadRunId)),
      );
      if (isLiveLanding && isFromOlderRun) {
        bgLanding.push(tk);
      } else {
        active.push(tk);
      }
    }
    return { activeTasks: active, bgLandingTasks: bgLanding };
  }, [backgroundLandingTasks, isRunBusy, tasks, threadRunId]);

  const isWaitingApproval = Boolean(threadRunStatus === 'waiting_approval' && threadRunId);
  const progressListTasks = useMemo(
    () =>
      isWaitingApproval
        ? activeTasks.filter(
            (t) =>
              !(
                (t.awaitingApproval || t.status === 'pending') &&
                (!t.runId || t.runId === threadRunId)
              ),
          )
        : activeTasks,
    [activeTasks, isWaitingApproval, threadRunId],
  );

  // Group active run tasks by batchId so multi-batch approvals never regress 5/5 -> 2/5
  const taskBatches = useMemo(() => {
    const map = new Map<number, TaskBoardItem[]>();
    for (const tk of progressListTasks) {
      const bId = tk.batchId ?? 1;
      const list = map.get(bId);
      if (list) list.push(tk);
      else map.set(bId, [tk]);
    }
    return Array.from(map.entries())
      .sort((a, b) => a[0] - b[0])
      .map(([batchId, items]) => {
        const completed = items.filter((t) => t.status === 'completed').length;
        const nonCancelled = items.filter((t) => t.status !== 'cancelled').length;
        const denom = nonCancelled > 0 ? nonCancelled : items.length;
        return { batchId, items, completed, denom };
      });
  }, [progressListTasks]);

  const hasMultiBatches = taskBatches.length > 1;
  const headerProgressStats = useMemo(() => {
    if (hasMultiBatches) {
      const latest = taskBatches[taskBatches.length - 1];
      return {
        label: `批次 ${latest.batchId}`,
        completed: latest.completed,
        denom: latest.denom,
      };
    }
    const completed = activeTasks.filter((t) => t.status === 'completed').length;
    const nonCancelled = activeTasks.filter((t) => t.status !== 'cancelled').length;
    return {
      label: '',
      completed,
      denom: nonCancelled > 0 ? nonCancelled : activeTasks.length,
    };
  }, [activeTasks, hasMultiBatches, taskBatches]);

  const hasAnyLiveTimerTask = useMemo(
    () =>
      progressListTasks.some((t) => t.status === 'running' || t.status === 'ready') ||
      bgLandingTasks.some((t) => t.status === 'running' || t.status === 'ready'),
    [bgLandingTasks, progressListTasks],
  );

  const nowMs = useGenerationNow(hasAnyLiveTimerTask);

  const [cancellingIds, setCancellingIds] = useState<Record<string, boolean>>({});
  const [forceStoppingBg, setForceStoppingBg] = useState(false);
  const [expandedPastBatches, setExpandedPastBatches] = useState<Record<number, boolean>>({});
  const [bgLandingOpen, setBgLandingOpen] = useState<boolean>(
    () => progressListTasks.length === 0 && !isWaitingApproval,
  );

  // Auto-open background landing section when it is the only thing shown
  useEffect(() => {
    if (progressListTasks.length === 0 && !isWaitingApproval && bgLandingTasks.length > 0) {
      setBgLandingOpen(true);
    }
  }, [bgLandingTasks.length, isWaitingApproval, progressListTasks.length]);

  const bgLandingRunIds = useMemo(
    () =>
      Array.from(
        new Set(
          bgLandingTasks
            .map((t) => t.runId)
            .filter((rid): rid is string => typeof rid === 'string' && rid.length > 0),
        ),
      ),
    [bgLandingTasks],
  );

  const handleForceAbandonAllBg = useCallback(async () => {
    if (readOnly || !effectiveCanvasId || forceStoppingBg || bgLandingRunIds.length === 0) {
      return;
    }
    setForceStoppingBg(true);
    const rt = useRuntimeStore.getState();
    const tasksSnapshot = bgLandingTasks;
    const runIdsSnapshot = bgLandingRunIds;
    try {
      const results = await Promise.allSettled(
        runIdsSnapshot.map((rid) => forceStopRunApi(effectiveCanvasId, rid)),
      );
      if (useCanvasStore.getState().activeCanvasId !== effectiveCanvasId) return;
      const succeededRunIds = new Set<string>();
      let firstError: string | null = null;
      let abandonedCount = 0;

      results.forEach((res, idx) => {
        const rid = runIdsSnapshot[idx];
        if (res.status === 'fulfilled') {
          succeededRunIds.add(rid);
          if (typeof res.value.abandoned_count === 'number' && res.value.abandoned_count > 0) {
            abandonedCount += res.value.abandoned_count;
          }
        } else if (!firstError) {
          firstError =
            res.reason instanceof Error ? res.reason.message : '强制放弃后台收尾任务失败';
        }
      });

      if (succeededRunIds.size > 0) {
        let localResetCount = 0;
        for (const tk of tasksSnapshot) {
          if (!tk.runId || !succeededRunIds.has(tk.runId)) continue;
          const currentTask = useRuntimeStore.getState().taskBoard.find((t) => t.id === tk.id);
          if (currentTask?.status === 'completed' || currentTask?.status === 'failed') continue;
          localResetCount += 1;
          rt.updateTaskBoardItem(tk.id, {
            status: 'cancelled',
            gracefulLanding: false,
            stage: '',
            statusMessage: '',
          });
          const live = useRuntimeStore.getState();
          if (tk.targetNodeId && !hasOtherLiveTask(live.taskBoard, tk.targetNodeId, tk.id)) {
            const curNodeRt = live.nodeRuntime[tk.targetNodeId];
            if (
              curNodeRt &&
              (curNodeRt.gracefulLanding ||
                curNodeRt.status === 'generating' ||
                curNodeRt.status === 'queued')
            ) {
              const nextStatus = inferResetNodeStatusFromCanvas(tk.targetNodeId);
              rt.setNodeRuntime(tk.targetNodeId, {
                status: nextStatus,
                progress: nextStatus === 'done' ? 100 : 0,
                lockedByAgent: false,
                gracefulLanding: undefined,
                stage: undefined,
                startedAt: undefined,
                message: '',
                lastSkipReason: nextStatus === 'idle' ? 'cancelled' : undefined,
              });
            }
          }
        }
        const totalAbandoned = Math.max(abandonedCount, localResetCount);
        if (firstError) {
          rt.showToast(
            `已强制放弃 ${totalAbandoned} 项后台任务，部分任务处理失败：${firstError}`,
            'warning',
          );
        } else {
          rt.showToast(`已强制放弃全部 ${totalAbandoned} 项后台收尾任务`, 'info');
        }
      } else if (firstError) {
        rt.showToast(firstError, 'warning');
      }
    } catch (err) {
      rt.showToast(err instanceof Error ? err.message : '强制放弃后台收尾任务失败', 'warning');
    } finally {
      setForceStoppingBg(false);
    }
  }, [bgLandingRunIds, bgLandingTasks, effectiveCanvasId, forceStoppingBg, readOnly]);

  const handleAbandonTask = useCallback(
    async (task: TaskBoardItem) => {
      if (readOnly || !effectiveCanvasId || !task.runId || cancellingIds[task.id]) return;
      setCancellingIds((prev) => ({ ...prev, [task.id]: true }));
      const rt = useRuntimeStore.getState();
      try {
        const res = await cancelTaskItemApi(effectiveCanvasId, task.runId, task.id);
        if (useCanvasStore.getState().activeCanvasId !== effectiveCanvasId) return;
        const resolvedTaskStatus: TaskBoardItem['status'] =
          res.status === 'completed' || res.status === 'failed' || res.status === 'cancelled'
            ? res.status
            : 'cancelled';
        rt.updateTaskBoardItem(task.id, {
          status: resolvedTaskStatus,
          ...(resolvedTaskStatus === 'completed' ? { progress: 100 } : {}),
          gracefulLanding: false,
          stage: '',
          statusMessage: '',
        });
        const targetNodeId = task.targetNodeId || res.node_id || undefined;
        const live = useRuntimeStore.getState();
        if (targetNodeId && !hasOtherLiveTask(live.taskBoard, targetNodeId, task.id)) {
          const curNodeRt = live.nodeRuntime[targetNodeId];
          if (
            curNodeRt &&
            (curNodeRt.gracefulLanding ||
              curNodeRt.status === 'generating' ||
              curNodeRt.status === 'queued')
          ) {
            const rawNodeStatus =
              typeof res.node_status === 'string' ? (res.node_status as NodeStatus) : undefined;
            const nextStatus: NodeStatus =
              rawNodeStatus && VALID_TERMINAL_NODE_STATUSES.has(rawNodeStatus)
                ? rawNodeStatus
                : resolvedTaskStatus === 'completed'
                  ? 'done'
                  : resolvedTaskStatus === 'failed'
                    ? 'failed'
                    : inferResetNodeStatusFromCanvas(targetNodeId);
            rt.setNodeRuntime(targetNodeId, {
              status: nextStatus,
              progress: nextStatus === 'done' ? 100 : 0,
              lockedByAgent: false,
              gracefulLanding: undefined,
              stage: undefined,
              startedAt: undefined,
              message: '',
              lastSkipReason: nextStatus === 'idle' ? 'cancelled' : undefined,
            });
          }
        }
        const safeTaskTitle = normalizeEllipsis(task.title?.trim() || '生成任务');
        rt.showToast(
          res.already_terminal && resolvedTaskStatus === 'completed'
            ? `「${safeTaskTitle}」刚刚已完成生成`
            : `已放弃「${safeTaskTitle}」的生成任务`,
          res.already_terminal && resolvedTaskStatus === 'completed' ? 'success' : 'info',
        );
      } catch (err) {
        rt.showToast(err instanceof Error ? err.message : '放弃该生成任务失败', 'warning');
      } finally {
        setCancellingIds((prev) => {
          if (!prev[task.id]) return prev;
          const next = { ...prev };
          delete next[task.id];
          return next;
        });
      }
    },
    [cancellingIds, effectiveCanvasId, readOnly],
  );

  const renderTaskRow = (task: TaskBoardItem, isInBgSection = false) => {
    const isCompleted = task.status === 'completed';
    const isRunning = task.status === 'running';
    const isReady = task.status === 'ready';
    const isLive = isRunning || isReady;
    const isFailed = task.status === 'failed';
    const isGracefulLanding = isLive && Boolean(task.gracefulLanding);

    const nodeRt = task.targetNodeId ? nodeRuntime[task.targetNodeId] : undefined;
    const isNodeLive = nodeRt?.status === 'generating' || nodeRt?.status === 'queued';
    const effectiveProgress =
      isLive && isNodeLive && typeof nodeRt?.progress === 'number' && nodeRt.progress > task.progress
        ? nodeRt.progress
        : task.progress;
    const stageText = isLive ? resolveStageText(task, nodeRt, effectiveProgress) : '';
    const elapsedSec = isLive
      ? elapsedSeconds(nowMs, task.startedAt, isNodeLive ? nodeRt?.startedAt : undefined)
      : null;
    const elapsedLabel = elapsedSec !== null ? formatElapsedMmSs(elapsedSec) : null;

    const canAbandon =
      !readOnly &&
      Boolean(effectiveCanvasId && task.runId) &&
      (isRunning || isReady || isGracefulLanding);
    const isCancelling = Boolean(cancellingIds[task.id]);
    const isVideoTask = isVideoTaskItem(task);
    const isSlowTask = elapsedSec !== null && elapsedSec >= 90;
    const showSwitchEngine = !readOnly && isSlowTask;
    const heavyVideoDurationHint = isLive ? resolveHeavyVideoDurationHint(task) : null;
    const taskModelShortLabel = resolveTaskShortModelLabel(task);
    const displayTaskTitle = normalizeEllipsis(task.title?.trim() || '生成任务');

    return (
      <div
        key={task.id}
        role="button"
        tabIndex={0}
        onClick={() => onSelectTask(task)}
        onKeyDown={(e) => {
          if (e.defaultPrevented || e.target !== e.currentTarget) return;
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onSelectTask(task);
          }
        }}
        className="flex w-full flex-col gap-1 rounded-[8px] px-2 py-1.5 text-left text-[12px] transition-colors hover:bg-control cursor-pointer"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            {isCompleted ? (
              <Check className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={2} />
            ) : isLive ? (
              <Loader2
                className={`h-3.5 w-3.5 shrink-0 animate-spin ${
                  isGracefulLanding || isInBgSection ? 'text-warn' : 'text-accent'
                }`}
              />
            ) : isFailed ? (
              <AlertCircle className="h-3.5 w-3.5 shrink-0 text-danger" strokeWidth={1.75} />
            ) : (
              <span className="flex h-3.5 w-3.5 shrink-0 items-center justify-center">
                <span className="h-1.5 w-1.5 rounded-full bg-line-strong" />
              </span>
            )}
            <span
              title={
                taskModelShortLabel
                  ? `${displayTaskTitle} · ${taskModelShortLabel}`
                  : displayTaskTitle
              }
              className={`truncate ${
                isLive
                  ? 'font-medium text-fg'
                  : isCompleted
                    ? 'text-fg-muted'
                    : 'text-fg-faint'
              }`}
            >
              {displayTaskTitle}
            </span>
            {taskModelShortLabel && (
              <span className="hidden shrink-0 rounded-[4px] border border-line/80 bg-control/60 px-1 py-0.2 text-[9.5px] font-normal text-fg-faint sm:inline-block">
                {taskModelShortLabel}
              </span>
            )}
          </div>

          <div className="ml-1 flex shrink-0 items-center gap-1.5">
            {isCompleted && task.targetNodeId && nodeRt?.status === 'done' && (
              <TaskResultPreview nodeId={task.targetNodeId} title={displayTaskTitle} />
            )}
            {heavyVideoDurationHint && (
              <span
                title={heavyVideoDurationHint}
                className="inline-flex items-center gap-1 rounded-[5px] border border-line bg-control/80 px-1.5 py-0.5 text-[10px] text-fg-faint"
              >
                <Clock className="h-2.5 w-2.5 shrink-0" strokeWidth={1.75} />
                <span>预计 3~5 分钟</span>
              </span>
            )}
            {isLive && stageText && (
              <span
                className={`max-w-[96px] truncate rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium ${
                  isGracefulLanding || isInBgSection
                    ? 'border-warn/30 bg-warn/10 text-amber-800 dark:text-warn'
                    : 'border-line bg-control text-fg-muted'
                }`}
              >
                {stageText}
              </span>
            )}
            {elapsedLabel && (
              <span
                title="已等待/渲染耗时"
                className="font-mono text-[10.5px] text-fg-faint tabular-nums"
              >
                {elapsedLabel}
              </span>
            )}
            <span
              className={`font-mono text-[11px] tabular-nums ${
                isGracefulLanding || isInBgSection ? 'text-warn' : 'text-fg-faint'
              }`}
            >
              {isCompleted
                ? '完成'
                : isFailed
                  ? '失败'
                  : task.status === 'cancelled'
                    ? '已跳过'
                    : `${Math.round(effectiveProgress)}%`}
            </span>
          </div>
        </div>

        {(isGracefulLanding || canAbandon || showSwitchEngine || isSlowTask) && (
          <div className="flex flex-wrap items-center justify-end gap-1.5 pl-5.5">
            {isGracefulLanding && !isInBgSection ? (
              <span className="mr-auto rounded-[5px] border border-warn/30 bg-warn/12 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:text-warn">
                收尾落盘中
              </span>
            ) : isSlowTask ? (
              <span className="mr-auto truncate text-[10px] text-warn">
                {effectiveProgress <= 25
                  ? '排队较久 · 可切引擎或放弃重试'
                  : '耗时较长 · 可切引擎或放弃重试'}
              </span>
            ) : null}
            {showSwitchEngine && (
              <button
                type="button"
                title={
                  isVideoTask
                    ? '排队或渲染已超过 90 秒，可定位节点切换备用视频引擎重试'
                    : '排队或生成已超过 90 秒，可定位节点切换备用模型或放弃后重试'
                }
                onClick={(e) => {
                  e.stopPropagation();
                  if (isVideoTask && onSwitchEngineRetry) {
                    onSwitchEngineRetry(task);
                  } else {
                    onSelectTask(task);
                    if (task.targetNodeId) {
                      const rt = useRuntimeStore.getState();
                      rt.addComposerRefNodes([task.targetNodeId]);
                      rt.showToast(
                        '已定位到节点，可先点「放弃」并在画布节点上切换备用模型重试',
                        'info',
                      );
                    }
                  }
                }}
                className="inline-flex h-5 shrink-0 items-center gap-1 rounded-[5px] border border-accent/35 bg-accent-soft px-1.5 text-[10.5px] font-medium whitespace-nowrap text-accent transition-colors hover:bg-accent/18 cursor-pointer"
              >
                <RefreshCw className="h-2.5 w-2.5 shrink-0" strokeWidth={2} />
                <span>切引擎重试</span>
              </button>
            )}
            {canAbandon && (
              <button
                type="button"
                disabled={isCancelling}
                title="立即强制放弃该生成轮询并释放并发槽位"
                onClick={(e) => {
                  e.stopPropagation();
                  void handleAbandonTask(task);
                }}
                className="inline-flex h-5 shrink-0 items-center gap-1 rounded-[5px] border border-danger/30 bg-danger/8 px-1.5 text-[10.5px] font-medium whitespace-nowrap text-danger transition-colors hover:bg-danger/16 disabled:opacity-50 cursor-pointer"
              >
                {isCancelling ? (
                  <Loader2 className="h-2.5 w-2.5 shrink-0 animate-spin" />
                ) : (
                  <X className="h-2.5 w-2.5 shrink-0" strokeWidth={2.2} />
                )}
                <span>放弃</span>
              </button>
            )}
          </div>
        )}
      </div>
    );
  };

  const handleFocusApprovalNode = useCallback(
    (nid: string) => {
      const matched = activeTasks.find((t) => t.targetNodeId === nid);
      if (matched) {
        onSelectTask(matched);
        return;
      }
      const rt = useRuntimeStore.getState();
      rt.pulseHighlightNode(nid);
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) =>
            n.selected === (n.id === nid) ? n : { ...n, selected: n.id === nid },
          ),
          graphMetaVersion: s.graphMetaVersion + 1,
        }));
      });
      rt.requestViewportFocus({ nodeIds: [nid], highlight: true, ts: Date.now(), agent: 'requested' });
    },
    [activeTasks, onSelectTask],
  );

  if (
    isWaitingApproval &&
    threadRunId &&
    progressListTasks.length === 0 &&
    bgLandingTasks.length === 0
  ) {
    return (
      <InlineWaitingApprovalBanner
        runId={threadRunId}
        tasks={activeTasks}
        approvingRunId={approvingRunId}
        rejectingRunId={rejectingRunId}
        onApprove={onApproveRun}
        onReject={onRejectRun}
        onFocusNode={handleFocusApprovalNode}
        readOnly={readOnly}
        className="lumen-anim-msg"
      />
    );
  }

  const hasActiveSection = progressListTasks.length > 0 || (isWaitingApproval && Boolean(threadRunId));
  const isPostGenSummarizing =
    isRunBusy &&
    !isWaitingApproval &&
    headerProgressStats.denom > 0 &&
    headerProgressStats.completed >= headerProgressStats.denom;

  return (
    <div className="lumen-anim-msg rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
      {hasActiveSection && (
        <div className="mb-2 flex items-center justify-between gap-2">
          {isPostGenSummarizing ? (
            <div className="flex min-w-0 items-center gap-1.5 text-[12px] font-semibold text-fg">
              <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
              <span className="truncate tabular-nums">
                生成完成 ({headerProgressStats.completed}/{headerProgressStats.denom}) · Agent 正在整理结果…
              </span>
            </div>
          ) : (
            <div className="flex min-w-0 items-center gap-1.5">
              <span className="text-[12px] font-semibold text-fg">{normalizeEllipsis(title)}</span>
              {headerProgressStats.label && (
                <span className="rounded-[5px] border border-line bg-control px-1.5 py-0.2 text-[10.5px] font-medium text-fg-muted">
                  {headerProgressStats.label}
                </span>
              )}
            </div>
          )}
          <div className="flex shrink-0 items-center gap-2">
            {!isPostGenSummarizing && headerProgressStats.denom > 0 && (
              <span className="font-mono text-[12px] text-fg-faint tabular-nums">
                {headerProgressStats.completed} / {headerProgressStats.denom}
              </span>
            )}
            {isRunBusy && !isPostGenSummarizing && !readOnly && (
              <button
                type="button"
                onClick={onStopRun}
                className="inline-flex h-6 shrink-0 items-center gap-1 rounded-[6px] border border-line bg-control px-2 text-[11px] font-medium whitespace-nowrap text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
              >
                <Square className="h-2.5 w-2.5 fill-current" />
                <span>停止</span>
              </button>
            )}
          </div>
        </div>
      )}

      {progressListTasks.length > 0 &&
        (hasMultiBatches ? (
          <div className="space-y-2">
            {taskBatches.map((batch, bIdx) => {
              const isLatestBatch = bIdx === taskBatches.length - 1;
              const isExpanded = isLatestBatch || Boolean(expandedPastBatches[batch.batchId]);
              const allBatchDone = batch.denom > 0 && batch.completed >= batch.denom;
              return (
                <div
                  key={`batch_${batch.batchId}`}
                  className={
                    isLatestBatch
                      ? 'space-y-1'
                      : 'rounded-[8px] border border-line/80 bg-control/45 px-2 py-1'
                  }
                >
                  {!isLatestBatch ? (
                    <button
                      type="button"
                      onClick={() =>
                        setExpandedPastBatches((prev) => ({
                          ...prev,
                          [batch.batchId]: !prev[batch.batchId],
                        }))
                      }
                      className="flex w-full items-center justify-between gap-2 py-0.5 text-left text-[11px] text-fg-muted hover:text-fg cursor-pointer"
                    >
                      <span className="inline-flex items-center gap-1.5">
                        {isExpanded ? (
                          <ChevronDown className="h-3 w-3 shrink-0" />
                        ) : (
                          <ChevronRight className="h-3 w-3 shrink-0" />
                        )}
                        {allBatchDone && (
                          <Check className="h-3 w-3 shrink-0 text-ok" strokeWidth={2.2} />
                        )}
                        <span className="font-medium">
                          批次 {batch.batchId}
                          {allBatchDone ? ' · 已完成' : ''}
                        </span>
                      </span>
                      <span className="font-mono text-[11px] text-fg-faint tabular-nums">
                        {batch.completed} / {batch.denom}
                      </span>
                    </button>
                  ) : (
                    <div className="flex items-center justify-between px-1 text-[10.5px] font-medium text-fg-faint">
                      <span>批次 {batch.batchId}（当前）</span>
                      <span className="font-mono tabular-nums">
                        {batch.completed} / {batch.denom}
                      </span>
                    </div>
                  )}
                  {isExpanded && (
                    <div className={isLatestBatch ? 'space-y-1' : 'mt-1 space-y-1'}>
                      {batch.items.map((task) => renderTaskRow(task, false))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        ) : (
          <div className="space-y-1">
            {progressListTasks.map((task) => renderTaskRow(task, false))}
          </div>
        ))}

      {isWaitingApproval && threadRunId && (
        <InlineWaitingApprovalBanner
          runId={threadRunId}
          tasks={activeTasks}
          approvingRunId={approvingRunId}
          rejectingRunId={rejectingRunId}
          onApprove={onApproveRun}
          onReject={onRejectRun}
          onFocusNode={handleFocusApprovalNode}
          readOnly={readOnly}
          className={progressListTasks.length > 0 ? 'mt-2.5' : ''}
        />
      )}

      {/* Isolated Secondary Section for Historical Graceful-Landing Tasks */}
      {bgLandingTasks.length > 0 && (
        <div
          className={
            hasActiveSection
              ? 'mt-2.5 rounded-[8px] border border-warn/30 bg-warn/6 p-2'
              : 'space-y-1.5'
          }
        >
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => setBgLandingOpen((v) => !v)}
              className="flex min-w-0 flex-1 items-center justify-between gap-2 text-left text-[11.5px] font-medium text-amber-800 dark:text-warn cursor-pointer"
            >
              <span className="inline-flex shrink-0 items-center gap-1.5">
                {bgLandingOpen ? (
                  <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                )}
                <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
                <span>后台收尾中 ({bgLandingTasks.length})</span>
              </span>
              <span className="truncate text-[10.5px] font-normal text-fg-faint">
                历史轮次任务 · 不计入本轮进度
              </span>
            </button>
            {!readOnly && effectiveCanvasId && bgLandingRunIds.length > 0 && (
              <button
                type="button"
                disabled={forceStoppingBg}
                title="强制放弃全部后台收尾中的历史生成任务并立即释放并发槽位"
                onClick={(e) => {
                  e.stopPropagation();
                  void handleForceAbandonAllBg();
                }}
                className="inline-flex h-5 shrink-0 items-center gap-1 rounded-[5px] border border-danger/35 bg-danger/10 px-1.5 text-[10.5px] font-medium whitespace-nowrap text-danger transition-colors hover:bg-danger/18 disabled:opacity-50 cursor-pointer"
              >
                {forceStoppingBg ? (
                  <Loader2 className="h-2.5 w-2.5 animate-spin" />
                ) : (
                  <X className="h-2.5 w-2.5 shrink-0" strokeWidth={2.2} />
                )}
                <span>强制放弃全部</span>
              </button>
            )}
          </div>

          {bgLandingOpen && (
            <div className="mt-1.5 space-y-1">
              {bgLandingTasks.map((task) => renderTaskRow(task, true))}
            </div>
          )}
        </div>
      )}
    </div>
  );
});

export const FloatingRunProgressPill = memo(function FloatingRunProgressPill({
  stepCount,
  liveProgressText,
  stoppingRun,
  onOpenDrawer,
  onStopRun,
  onDismiss,
  readOnly = false,
}: {
  stepCount: number;
  liveProgressText: string;
  stoppingRun: boolean;
  onOpenDrawer: () => void;
  onStopRun: () => void;
  onDismiss: () => void;
  readOnly?: boolean;
}) {
  return (
    <div
      onClick={(e) => e.stopPropagation()}
      className="lumen-anim-pill-float pointer-events-auto relative flex w-full max-w-[540px] items-center justify-between gap-2.5 overflow-hidden rounded-[12px] border border-line-strong bg-elevated py-2 pr-2 pl-3 text-[12px] text-fg shadow-lm-md"
    >
      <div className="lumen-run-sweep pointer-events-none absolute inset-x-0 top-0 h-[2px]" />
      <button
        type="button"
        onClick={onOpenDrawer}
        className="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
      >
        <Brain className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
        {stepCount > 0 && (
          <span className="shrink-0 rounded-[6px] bg-accent-soft px-1.5 py-0.5 font-mono text-[11px] leading-none font-medium text-accent tabular-nums">
            步骤 {stepCount}
          </span>
        )}
        <span className="min-w-0 flex-1 truncate font-medium text-fg">
          {normalizeEllipsis(liveProgressText)}
        </span>
      </button>

      <div className="flex shrink-0 items-center gap-1">
        <button
          type="button"
          onClick={onOpenDrawer}
          title={shortcut('展开完整对话 (Ctrl+J)')}
          className="rounded-[6px] px-2 py-1 text-[11px] font-medium text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
        >
          详情 ↗
        </button>
        {!readOnly && (
          <button
            type="button"
            disabled={stoppingRun}
            onClick={onStopRun}
            className="inline-flex h-7 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[11px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
          >
            <Square className="h-2.5 w-2.5 fill-current" />
            <span>停止</span>
          </button>
        )}
        <button
          type="button"
          title="收起进度提示"
          onClick={onDismiss}
          className="flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>
      </div>
    </div>
  );
});

export const FloatingAgentReplyCard = memo(function FloatingAgentReplyCard({
  card,
  revertingRunId,
  downloadingActionKey,
  nodesById,
  nodesByTitle,
  isRunBusy = false,
  readOnly = false,
  nextMessageContent,
  onFocusNode,
  onPreviewNode,
  onSendPrompt,
  onRevertRun,
  onOpenDrawer,
  onDismiss,
  onClientAction,
  onSelectSuggestion,
}: {
  card: FloatingAgentReplyState;
  revertingRunId: string | null;
  downloadingActionKey: string | null;
  nodesById: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  isRunBusy?: boolean;
  readOnly?: boolean;
  nextMessageContent?: string | null;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode: (nodeId: string) => void;
  onSendPrompt: (
    text: string,
    explicitNodeIds?: string[],
    opts?: SendPromptOptions,
  ) => Promise<boolean | void> | boolean | void;
  onRevertRun: (runId: string) => void;
  onOpenDrawer: () => void;
  onDismiss: () => void;
  onClientAction: (act: AgentClientAction, key: string) => void;
  onSelectSuggestion: (suggestion: string) => void;
}) {
  const storeNextUser = useRuntimeStore((s) => {
    const tid = card.threadId;
    if (!tid) return null;
    const list = s.messagesByThread[tid];
    if (list && list.length > 0) {
      let assistantIdx = -1;
      for (let i = list.length - 1; i >= 0; i -= 1) {
        const m = list[i];
        if (m.role === 'assistant' && (!card.runId || !m.runId || m.runId === card.runId)) {
          assistantIdx = i;
          break;
        }
      }
      if (assistantIdx >= 0) {
        for (let j = assistantIdx + 1; j < list.length; j += 1) {
          const cand = list[j];
          if (cand.role === 'system_compacted' || cand.role === 'system_stopped') continue;
          if (cand.role === 'user') {
            return cand;
          }
          break;
        }
      }
    }
    const steer = s.queuedSteers.find((q) => !q.threadId || q.threadId === tid);
    return steer ?? null;
  });
  const storeNextUserContent = storeNextUser ? storeNextUser.content.trim() || formatQueuedSteerLabel(storeNextUser) : null;

  const resolvedNextMessageContent =
    nextMessageContent !== undefined ? nextMessageContent : storeNextUserContent;

  const resolvedEntityLinks = useRuntimeStore((s): EntityLinkItem[] | undefined => {
    const cardLinks = (card as FloatingAgentReplyState & { entityLinks?: EntityLinkItem[] })
      .entityLinks;
    if (cardLinks && cardLinks.length > 0) return cardLinks;
    const tid = card.threadId;
    if (!tid) return undefined;
    const list = s.messagesByThread[tid];
    if (!list || list.length === 0) return undefined;
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const m = list[i];
      if (m.role === 'assistant' && (!card.runId || !m.runId || m.runId === card.runId)) {
        return m.entityLinks;
      }
    }
    return undefined;
  });

  const richActions = (card.clientActions ?? []).filter(
    (a) =>
      a.action === 'ask_specs' ||
      a.action === 'present_deliverables' ||
      a.action === 'compare_candidates',
  );

  const summary = card.changesetSummary;
  const hasNonGenChanges = Boolean(
    summary &&
      (summary.created > 0 ||
        summary.updated > 0 ||
        Boolean(summary.moved) ||
        summary.deleted > 0 ||
        summary.connected > 0 ||
        summary.grouped > 0 ||
        summary.layout > 0),
  );
  const hasChangesetTotal = Boolean(summary && summary.total > 0);
  const isPureGenerationRun = Boolean(summary && summary.generated > 0 && !hasNonGenChanges);
  const outcomes = generationOutcomeParts(card.generationOutcomes);
  const activity = activityParts(summary, card.involved);
  const headerTitle = outcomes.length || activity.length ? [...activity, ...outcomes].join(' · ') :
    (card.completedCount ?? 0) > 0
      ? isPureGenerationRun
        ? `提交 ${card.completedCount} 项生成请求`
        : `已完成 ${card.completedCount} 项变更`
      : hasChangesetTotal
        ? `已完成 ${summary!.total} 项变更`
        : 'Agent 回复';
  const showCheckIcon = (card.completedCount ?? 0) > 0 || hasChangesetTotal;
  const hasScrollableBody = Boolean(
    card.content.trim() ||
      richActions.length > 0 ||
      (card.clientActions && card.clientActions.length > 0),
  );

  return (
    <div
      onClick={(e) => e.stopPropagation()}
      className={`lumen-anim-pill-float pointer-events-auto flex min-h-0 w-full flex-col overflow-hidden rounded-[12px] border border-line-strong bg-elevated px-3.5 py-2.5 shadow-lm-md @container/copilot ${
        richActions.length > 0 ? 'max-h-[min(320px,40dvh)]' : 'max-h-[min(230px,30dvh)]'
      }`}
    >
      {/* Header Bar */}
      <div
        className={`flex shrink-0 items-center justify-between gap-2 ${
          hasScrollableBody || (!readOnly && card.suggestions && card.suggestions.length > 0)
            ? 'mb-1.5'
            : ''
        }`}
      >
        <div className="flex min-w-0 items-center gap-2">
          {card.generationOutcomes?.failed ? (
            <AlertCircle className="h-4 w-4 shrink-0 text-warn" strokeWidth={1.75} />
          ) : showCheckIcon ? (
            <CheckCircle2 className="h-4 w-4 shrink-0 text-ok" strokeWidth={1.75} />
          ) : (
            <Sparkles className="h-4 w-4 shrink-0 text-accent" strokeWidth={1.75} />
          )}
          <span title={headerTitle} className="truncate text-[13px] font-semibold text-fg tabular-nums">
            {headerTitle}
          </span>
          {card.lastNodeId && nodesById.has(card.lastNodeId) && (
            <button
              type="button"
              onClick={() => onFocusNode(card.lastNodeId!)}
              className="shrink-0 rounded-[6px] border border-ok/25 bg-ok/12 px-2 py-0.5 text-[11px] font-medium text-ok hover:bg-ok/18 cursor-pointer"
            >
              定位节点 →
            </button>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {card.canRevert &&
            card.runId &&
            (card.reverted ? (
              <span className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] text-fg-faint">
                {revertLabel(card.revertSummary)}
              </span>
            ) : !readOnly ? (
              <button
                type="button"
                disabled={revertingRunId === card.runId || isRunBusy}
                title={
                  isRunBusy
                    ? '运行中无法撤销，请先停止'
                    : '撤销本次任务的所有更改（含画布、素材库、角色卡与模板）'
                }
                onClick={() => onRevertRun(card.runId!)}
                className="inline-flex h-7 items-center gap-1 rounded-[8px] border border-line bg-control px-2 text-[11px] font-medium text-fg-muted hover:border-line-strong hover:text-fg disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer"
              >
                {revertingRunId === card.runId ? (
                  <Loader2 className="h-3 w-3 animate-spin" />
                ) : (
                  <Undo2 className="h-3 w-3" strokeWidth={1.75} />
                )}
                <span>撤销本轮</span>
              </button>
            ) : null)}

          <button
            type="button"
            onClick={onOpenDrawer}
            className="inline-flex h-7 items-center gap-0.5 rounded-[8px] px-2 text-[12px] font-medium text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
          >
            <span>展开完整对话</span>
            <ArrowUpRight className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>

          <button
            type="button"
            title="关闭浮层"
            onClick={onDismiss}
            className="flex h-7 w-7 items-center justify-center rounded-[8px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
          >
            <X className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>
        </div>
      </div>

      {/* Scrollable Body + Interactive Rich Cards + Client Actions */}
      {hasScrollableBody && (
      <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1">
        {card.content.trim() && (
          <AssistantReplyBody
            text={card.content}
            nodesByTitle={nodesByTitle}
            nodesById={nodesById}
            onFocusNode={onFocusNode}
            {...(resolvedEntityLinks ? { entityLinks: resolvedEntityLinks } : {})}
            compact
          />
        )}

        {richActions.length > 0 && (
          <div className="space-y-2.5">
            {richActions.map((act, rIdx) =>
              act.action === 'ask_specs' ? (
                <CreativeSpecsCard
                  key={`float_specs_${act.label ?? ''}_${rIdx}`}
                  action={act}
                  isLastMessage={resolvedNextMessageContent === null}
                  isRunBusy={isRunBusy}
                  readOnly={readOnly}
                  nextMessageContent={resolvedNextMessageContent}
                  onSendPrompt={onSendPrompt}
                />
              ) : act.action === 'compare_candidates' ? (
                <CandidateComparisonCard
                  key={`float_cmp_${act.label ?? ''}_${rIdx}`}
                  action={act}
                  nodesById={nodesById}
                  isRunBusy={isRunBusy}
                  readOnly={readOnly}
                  nextMessageContent={resolvedNextMessageContent}
                  nextChoice={resolvedNextMessageContent === storeNextUserContent && storeNextUser && 'turnBinding' in storeNextUser
                    ? storeNextUser.turnBinding?.candidate : undefined}
                  onFocusNode={onFocusNode}
                  onPreviewNode={onPreviewNode}
                  onSendPrompt={onSendPrompt}
                />
              ) : (
                <DeliverablesShowcaseCard
                  key={`float_deliv_${act.label ?? ''}_${rIdx}`}
                  action={act}
                  nodesById={nodesById}
                  onFocusNode={onFocusNode}
                  onPreviewNode={onPreviewNode}
                />
              ),
            )}
          </div>
        )}

        {card.clientActions && card.clientActions.length > 0 && (
          <ClientActionButtons
            actions={card.clientActions}
            keyPrefix="float_act"
            downloadingActionKey={downloadingActionKey}
            onClientAction={onClientAction}
            variant="floating"
            readOnly={readOnly}
          />
        )}
      </div>
      )}

      {/* Quick-Reply Suggestion Chips */}
      {!readOnly &&
        !richActions.some(
          (a) => a.action === 'ask_specs' || a.action === 'compare_candidates',
        ) &&
        card.suggestions &&
        card.suggestions.length > 0 && (
        <div className="mt-2 flex shrink-0 flex-wrap gap-1.5 border-t border-line pt-2">
          {card.suggestions.map((sug, sIdx) => (
            <button
              key={`float_sug_${sIdx}`}
              type="button"
              onClick={() => onSelectSuggestion(sug)}
              className="rounded-[6px] border border-line bg-control px-2.5 py-1 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
            >
              {sug}
            </button>
          ))}
        </div>
      )}
    </div>
  );
});
