import { memo, useMemo, type ReactNode } from 'react';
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
  Settings,
  Sparkles,
  Square,
  Trash2,
  Undo2,
  X,
} from 'lucide-react';
import {
  InlineWaitingApprovalBanner,
  type SelectiveApproveOptions,
} from '@/components/chat/ApprovalCards';
import { formatCostCny } from '@/components/chat/chatHelpers';
import { CandidateComparisonCard } from '@/components/chat/CandidateComparisonCard';
import { CreativeSpecsCard } from '@/components/chat/CreativeSpecsCard';
import { DeliverablesShowcaseCard } from '@/components/chat/DeliverablesShowcaseCard';
import { AssistantReplyBody } from '@/components/common/AssistantReplyBody';
import type { StreamingThreadState } from '@/store/useChatStreamStore';
import {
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
  TaskBoardItem,
} from '@/types/canvas';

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
  onRejectRun: (runId: string) => void;
  nodesById?: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode?: (nodeId: string) => void;
  onSendPrompt?: (
    text: string,
    explicitNodeIds?: string[],
  ) => Promise<boolean | void> | boolean | void;
  onOpenSettings: (section: SettingsSection) => void;
  visibleQueuedSteers: QueuedSteerItem[];
  busySteerId?: string | null;
  onRecallSteer?: (steer: QueuedSteerItem) => void;
  onRemoveSteer?: (steer: QueuedSteerItem) => void;
  renderLiveClientActions: () => ReactNode;
  readOnly?: boolean;
}) {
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

  const steerReplyText =
    visibleQueuedSteers.length > 0
      ? visibleQueuedSteers[visibleQueuedSteers.length - 1].content
      : null;
  const activeRunningStep = activeStream?.steps.length
    ? [...activeStream.steps].reverse().find((s) => s.status === 'running')
    : undefined;
  return (
    <div className="lumen-anim-msg space-y-3">
      {/* Status + Live Cost Badge Row */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-[13px] text-fg-muted">
          {threadRunStatus === 'waiting_approval' ? (
            <Clock className="h-4 w-4 shrink-0 text-warn" strokeWidth={1.75} />
          ) : (
            <Loader2 className="h-4 w-4 shrink-0 animate-spin text-accent" strokeWidth={1.75} />
          )}
          <span className="font-medium text-fg">
            {threadRunStatus === 'waiting_approval'
              ? '等待确认生成参数'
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

        {activeRunCost && activeRunCost.spentCny > 0 && (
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
              约 ¥{formatCostCny(activeRunCost.spentCny)}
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
      {activeStream && activeStream.steps.length > 0 && (
        <div className="space-y-1.5 rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
          {activeStream.steps.map((st, sIdx) => {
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
                key={`live_st_${st.step}_${sIdx}`}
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
                    {st.summary}
                  </span>
                </div>
                {st.nodeIds.length > 0 && (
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
              进行中：{activeStream.waitingGeneration.titles.join('、')}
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
                  <span className="truncate text-fg">「{steer.content}」</span>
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

export const TaskBoardPanel = memo(function TaskBoardPanel({
  title,
  tasks,
  isRunBusy,
  threadRunStatus,
  threadRunId,
  approvingRunId,
  rejectingRunId,
  onStopRun,
  onSelectTask,
  onApproveRun,
  onRejectRun,
  readOnly = false,
}: {
  title: string;
  tasks: TaskBoardItem[];
  isRunBusy: boolean;
  threadRunStatus: string | null;
  threadRunId: string | null;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onStopRun: () => void;
  onSelectTask: (task: TaskBoardItem) => void;
  onApproveRun: (runId: string, opts?: SelectiveApproveOptions) => void;
  onRejectRun: (runId: string) => void;
  readOnly?: boolean;
}) {
  const completedCount = tasks.filter((t) => t.status === 'completed').length;
  const nonCancelledCount = tasks.filter((t) => t.status !== 'cancelled').length;
  const displayDenominator = nonCancelledCount > 0 ? nonCancelledCount : tasks.length;
  const isWaitingApproval = Boolean(threadRunStatus === 'waiting_approval' && threadRunId);
  const progressListTasks = isWaitingApproval
    ? tasks.filter(
        (t) =>
          !(
            (t.awaitingApproval || t.status === 'pending') &&
            (!t.runId || t.runId === threadRunId)
          ),
      )
    : tasks;

  if (isWaitingApproval && threadRunId && progressListTasks.length === 0) {
    return (
      <InlineWaitingApprovalBanner
        runId={threadRunId}
        tasks={tasks}
        approvingRunId={approvingRunId}
        rejectingRunId={rejectingRunId}
        onApprove={onApproveRun}
        onReject={onRejectRun}
        onFocusNode={(nid) => {
          const matched = tasks.find((t) => t.targetNodeId === nid);
          if (matched) onSelectTask(matched);
        }}
        readOnly={readOnly}
        className="lumen-anim-msg"
      />
    );
  }

  return (
    <div className="lumen-anim-msg rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className="text-[12px] font-semibold text-fg">{title}</span>
        <div className="flex items-center gap-2">
          <span className="font-mono text-[12px] text-fg-faint tabular-nums">
            {completedCount} / {displayDenominator}
          </span>
          {isRunBusy && !readOnly && (
            <button
              type="button"
              onClick={onStopRun}
              className="inline-flex h-6 items-center gap-1 rounded-[6px] border border-line bg-control px-2 text-[11px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
            >
              <Square className="h-2.5 w-2.5 fill-current" />
              <span>停止</span>
            </button>
          )}
        </div>
      </div>

      {progressListTasks.length > 0 && (
        <div className="space-y-1">
          {progressListTasks.map((task) => {
            const isCompleted = task.status === 'completed';
            const isRunning = task.status === 'running';
            const isFailed = task.status === 'failed';
            const isGracefulLanding = isRunning && Boolean(task.gracefulLanding);
            return (
              <button
                key={task.id}
                type="button"
                onClick={() => onSelectTask(task)}
                className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2 py-1.5 text-left text-[12px] transition-colors hover:bg-control cursor-pointer"
              >
                <div className="flex min-w-0 items-center gap-2">
                  {isCompleted ? (
                    <Check className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={2} />
                  ) : isRunning ? (
                    <Loader2
                      className={`h-3.5 w-3.5 shrink-0 animate-spin ${
                        isGracefulLanding ? 'text-warn' : 'text-accent'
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
                    className={`truncate ${
                      isRunning
                        ? 'font-medium text-fg'
                        : isCompleted
                          ? 'text-fg-muted'
                          : 'text-fg-faint'
                    }`}
                  >
                    {task.title}
                  </span>
                </div>
                <div className="ml-2 flex shrink-0 items-center gap-1.5">
                  {isGracefulLanding && (
                    <span className="rounded-[5px] border border-warn/30 bg-warn/12 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:text-warn">
                      收尾落盘中
                    </span>
                  )}
                  <span
                    className={`font-mono text-[11px] tabular-nums ${
                      isGracefulLanding ? 'text-warn' : 'text-fg-faint'
                    }`}
                  >
                    {isCompleted
                      ? '完成'
                      : isFailed
                        ? '失败'
                        : task.status === 'cancelled'
                          ? '已跳过'
                          : `${task.progress}%`}
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {isWaitingApproval && threadRunId && (
        <InlineWaitingApprovalBanner
          runId={threadRunId}
          tasks={tasks}
          approvingRunId={approvingRunId}
          rejectingRunId={rejectingRunId}
          onApprove={onApproveRun}
          onReject={onRejectRun}
          onFocusNode={(nid) => {
            const matched = tasks.find((t) => t.targetNodeId === nid);
            if (matched) onSelectTask(matched);
          }}
          readOnly={readOnly}
          className={progressListTasks.length > 0 ? 'mt-2.5' : ''}
        />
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
          {liveProgressText}
        </span>
      </button>

      <div className="flex shrink-0 items-center gap-1">
        <button
          type="button"
          onClick={onOpenDrawer}
          title="展开完整对话 (Ctrl+J)"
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
  ) => Promise<boolean | void> | boolean | void;
  onRevertRun: (runId: string) => void;
  onOpenDrawer: () => void;
  onDismiss: () => void;
  onClientAction: (act: AgentClientAction, key: string) => void;
  onSelectSuggestion: (suggestion: string) => void;
}) {
  const storeNextUserContent = useRuntimeStore((s) => {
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
          if (cand.role === 'user') return cand.content;
          break;
        }
      }
    }
    const steer = s.queuedSteers.find((q) => !q.threadId || q.threadId === tid);
    return steer ? steer.content : null;
  });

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
        summary.deleted > 0 ||
        summary.connected > 0 ||
        summary.grouped > 0 ||
        summary.layout > 0),
  );
  const hasChangesetTotal = Boolean(summary && summary.total > 0);
  const isPureGenerationRun = Boolean(summary && summary.generated > 0 && !hasNonGenChanges);
  const headerTitle =
    (card.completedCount ?? 0) > 0
      ? isPureGenerationRun
        ? `已完成 ${card.completedCount} 项生成`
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
          {showCheckIcon ? (
            <CheckCircle2 className="h-4 w-4 shrink-0 text-ok" strokeWidth={1.75} />
          ) : (
            <Sparkles className="h-4 w-4 shrink-0 text-accent" strokeWidth={1.75} />
          )}
          <span className="truncate text-[13px] font-semibold text-fg tabular-nums">
            {headerTitle}
          </span>
          {card.lastNodeId && (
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
                已撤销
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
